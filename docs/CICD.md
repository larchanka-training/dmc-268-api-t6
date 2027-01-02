# CI/CD — API (команда 6)

| | |
|---|---|
| Статус | рабочий каркас пайплайна |
| Владелец | инфраструктура (роль 3) |
| Связанные документы | [INFRASTRUCTURE.md](INFRASTRUCTURE.md), [SECRETS.md](SECRETS.md) |

Пайплайн собирает FastAPI-бэкенд в OCI-образ, проверяет инфраструктурный код и выкатывает образ на staging — курсовой VPS (§8; Terraform-хост в Hetzner — задокументированная альтернатива). Вместе с `api` на staging работают воркеры `worker` и `webhook-worker` из того же образа, PostgreSQL 17, RabbitMQ (брокер очереди) и Redis (только кэш) — §3. Реестр — **GitHub Container Registry**.

---

## 1. Конвейер

```mermaid
flowchart TD
  pr["PR / push"] --> secrets["gitleaks"]
  pr --> tf["terraform fmt / validate\n(api + ui stacks)"]
  pr --> caddy["caddy validate\n(deploy/edge/Caddyfile)\n(required check)"]
  pr --> mon["promtool / amtool / blackbox / compose config\n(deploy/monitoring)"]
  pr --> rbc["review-bot-checks\n(review_bot)"]
  pr --> lint["tflint + checkov"]
  pr --> unit["ruff check / format, mypy, replay,\npytest без integration, xdist"]
  pr --> integ["pytest -m integration:\n4 шарда pytest-split, свои PG и RabbitMQ"]
  unit --> py["каждый integration-тест ровно один раз,\n0 skipped\n(required check)"]
  pr --> skylos["skylos: новые находки\nв изменённых строках и функциях\n(required check)"]
  integ --> py
  pr --> oas["redocly lint openapi.yaml\n(required check)"]
  pr --> build["docker build"]
  build --> scan["trivy: vuln / secret / misconfig"]
  build --> smoke["webhook smoke: миграции, 202 / 401, p95,\nисход labeled в логе webhook-worker\n(required check)"]
  secrets --> gate{"main?"}
  py --> gate
  tf --> gate
  caddy --> gate
  mon --> gate
  lint --> gate
  scan --> gate
  oas --> gate
  smoke --> gate
  gate -->|нет| stop["CI зелёный, без выката"]
  gate -->|да| push["push только :sha в GHCR"]
  push --> admission["bundle + GitLab target-image preflight\nдо первого SCP/SSH"]
  admission --> deploy["compose up по admitted image ID на staging"]
  deploy --> health["GET /healthcheck"]
  health -->|ok| promote["promote digest → :staging"]
  promote --> done["staging обновлён"]
  health -->|ok| monitoring["deploy-monitoring: Prometheus, Grafana,\nAlertmanager (docs/MONITORING.md)"]
  health -->|ok| review_bot["deploy-review-bot: review_bot (§9)"]
  health -->|fail| rb["rollback: previous или bootstrap\n(§5: Действия при отказе)"]
  deploy -->|fail| switched{"релиз переключён?\n(§5: Действия при отказе)"}
  switched -->|да| rb
  switched -->|нет| unchanged["release unchanged"]
  unchanged --> unchanged_fail["job красный; релиз не менялся"]
  rb --> fail["job красный; ошибка rollback видна отдельно"]
```

| Job | Когда | Permissions | Что делает |
|---|---|---|---|
| `Secret scan` | PR и `main` | `contents: read` | Gitleaks с `.gitleaks.toml` и `--redact` (сканирует docs и examples) |
| `PR size label` | только PR | `contents: read`, `pull-requests: write` | Размер PR — добавленные плюс удалённые строки merge-коммита PR относительно `HEAD^1` (`fetch-depth: 2`, переименования распознаются, бинарный файл — 0) без путей из `PR_SIZE_EXCLUDE` (lock- и сгенерированные файлы, один git glob pathspec на строку: `**/uv.lock`, `terraform/**/.terraform.lock.hcl`, `.test_durations`, `docs/erd/erd.svg`). Ставит ровно одну метку `size/S` (< 300), `size/M` (< 1000), `size/L` (< 3000) или `size/XL` (≥ 3000) и снимает прочие `size/*`, другие метки не трогает (без PUT); пересчёт на каждый push. От 1000 строк — annotation `warning` и блок job summary со ссылками на правило нарезки (`.agents/skills/create-issue/references/slicing.md`) и [«Размер PR»](CONTRIBUTING.md#размер-pr). Только информирует: в required checks правил `main` не входит, в `needs` других job нет; ошибка API меток (read-only токен PR из форка) — `warning`, шаг `continue-on-error`. Метки `size/*` созданы в репо заранее (#378) |
| `Terraform fmt / validate` | PR и `main` | `contents: read` | `fmt -check`, `validate` для `api-staging` и `ui-staging` |
| `Edge Caddyfile validate` | PR и `main` | `contents: read` | `caddy validate` для `deploy/edge/Caddyfile` с `APP_DOMAIN=example.test` — та же команда, что вручную (§8.2); образ caddy читается из `deploy/edge/compose.yml`, второго тега в workflow нет. Имя — required check в правилах `main`, менять только вместе с ними. Входит в `needs` у `Push Docker image`: Caddyfile с ошибкой не доходит до `caddy reload` при выкате |
| `Monitoring config validate` | PR и `main` | `contents: read` | `scripts/validate_monitoring.sh`: `promtool check config` и `promtool test rules` (`tests/monitoring/alerts.test.yml`), `amtool check-config` обоих вариантов Alertmanager (Telegram и без получателя) и шаблона сообщения, `--config.check` blackbox exporter, `docker compose config` в режимах edge и ports (и с `compose.prod.yml`), `nginx -t` конфига ретранслятора prod, JSON дашбордов. Образы — из `deploy/monitoring/compose.yml` ([MONITORING.md](MONITORING.md)) |
| `Review bot lint / type / test` | PR и `main` | `contents: read` | `review-bot-checks`: в `review_bot/` (свой `pyproject.toml`, исключён из корневого `mypy`) запускает `uv sync --locked`, `ruff check .`, `ruff format --check .`, `mypy` и `pytest` (§9); в required checks правил `main` не входит |
| `Terraform lint / security` | PR и `main` | `contents: read` | TFLint + Checkov (встроенные и custom policies `.checkov/policies`); отдельный шаг проверяет, что каждая custom policy падает на `.checkov/fixtures/bad` |
| `Python lint / type / unit` | PR и `main` | `contents: read` | uv 0.12.11, Python 3.13, без service containers, до 20 мин: первый шаг после checkout падает, если в git есть файлы каталога `docs/plans` (`git ls-files docs/plans` не пуст: планы — локальные рабочие файлы и не коммитятся, #265), затем `uv sync --locked --all-groups`, `ruff check`, `ruff format --check` (Markdown исключён в `pyproject.toml`), `mypy`. Шаг «Unit tests (zero skips)» — `pytest -m "not integration" -n auto --strict-markers` (pytest-xdist) с гейтом покрытия 100% на `review_output` и `answers`; падает, если хоть один тест skipped (xfail не считается). Затем список `pytest --collect-only -q --strict-markers -m integration` выгружается для `Python lint / type / test` (artifact `collected-integration-tests`). Последний шаг «Gold corpus and recorded replay» запускает `validate_dataset.py --final` и `eval_replay.py` по закоммиченному baseline; без response manifest job падает |
| `Python integration (k/4)` | PR и `main` | `contents: read` | matrix из четырёх шардов, `fail-fast: false`, до 20 мин. У каждого шарда свои service-контейнеры PostgreSQL 17 и RabbitMQ 4 (`TEST_DATABASE_URL`, `RABBITMQ_URL`): integration-тесты делят advisory-lock с фиксированными ключами, каналы NOTIFY и имена очередей, поэтому параллелятся раннерами, не xdist. `pytest -m integration --strict-markers --splits 4 --group k` (pytest-split) делит набор по закоммиченному `.test_durations`, без него — поровну по числу тестов, и перезаписывает файл длительностями выполненных в шарде тестов (`--store-durations --clean-durations`); junit шарда и эти длительности — artifact `integration-k`. Файл читается по пути pytest-split по умолчанию, внутри checkout: rootdir и конфиг `pyproject.toml` pytest выбирает до того, как плагины добавят `--durations-path`, поэтому существующий файл вне checkout сдвигает rootdir, и шард идёт без конфига; `--strict-markers` в этом случае валит сбор (маркер `integration` не зарегистрирован) |
| `Python lint / type / test` | PR и `main` | `contents: read` | собирающий job: `needs` — оба job выше, `if: always()`. Красный, если хоть один из них завершился не `success` (упал, отменён, пропущен): пропущенный required check иначе считается пройденным. Сверяет шарды со списком из `Python lint / type / unit`: каждый собранный integration-тест выполнен ровно в одном шарде, без потерянных и лишних, число тестов в junit шарда равно числу его длительностей, упавших и skipped нет (xfail не считается); числа — в job summary. Объединённые длительности шардов — artifact `test-durations` (обновление `.test_durations` — ниже). Имя — required check в правилах `main`, менять только вместе с ними. Входит в `needs` у `Push Docker image` вместе с `Python lint / type / unit` и `Python integration (k/4)`: с красными тестами образ не пушится и staging не выкатывается |
| `Skylos quality` | PR и push в `main` | `contents: read` | `scripts/skylos_quality.sh` по диффу против базы: новые находки в изменённых строках и изменённые функции сверх порога (ниже «Skylos quality»). Имя — required check в правилах `main` (#263: в ruleset его добавляет техлид), менять только вместе с ними; в `needs` других job нет |
| `OpenAPI lint` | PR и `main` | `contents: read` | Redocly CLI 2.57.0: `npx --yes @redocly/cli@2.57.0 lint contracts/openapi.yaml` — та же команда, что локально (PIPELINE_SPEC §16); `redocly.yaml` расширяет `recommended-strict`, поэтому любое предупреждение — ошибка, осознанные исключения — `.redocly.lint-ignore.yaml`. Имя — required check в правилах `main` (с 04.10.2026), менять только вместе с ними. Входит в `needs` у `Push Docker image` |
| `Docker image build` | PR и `main` | `contents: read` | образ `python:3.13-slim` |
| `Docker image security scan` | после сборки | `contents: read` | Trivy `CRITICAL`/`HIGH` |
| `Webhook container smoke` | PR и `main` | `contents: read` | после `Docker image build`: собранный образ применяет миграции (`alembic upgrade head`) к service-контейнеру PostgreSQL 17 и стартует API с одноразовым `GITHUB_WEBHOOK_SECRET` (`openssl rand`, маскируется, не секрет репозитория); после `GET /healthcheck` — `scripts/webhook_smoke.py --count 50`: подписанная доставка → 202 `pending`, повтор → 202 `duplicate`, испорченная подпись → 401, 50 новых доставок → 202 и p50/p95/max. Затем стартуют заглушка GitHub `scripts/github_stub.py` (порт 9999) и `webhook-worker` из того же образа (`python -m app.webhook_worker`, одноразовый ключ App из `openssl genrsa`, `GITHUB_API_URL` на заглушку); job до 90 с ждёт в его логе строку исхода доставки `labeled` — `status=ignored_unknown_repository detail=action=labeled unknown_repository` (репозиторий 101 не заведён, Run не создаётся, RabbitMQ не нужен); при падении печатает логи воркера и заглушки. Имя — required check в правилах `main` (с 04.10.2026), менять только вместе с ними. Входит в `needs` у `Push Docker image` |
| `Push Docker image` | только `main` | `contents: read`, `packages: write`, `actions: read` | push `:sha`, resolve digest (тот же artifact, что прошёл Trivy) |
| `Deploy staging` | только `main` | `contents: read`, `packages: read` | выбор цели (курсовой VPS или Terraform-хост, §8), bundle и networkless GitLab preflight в immutable target image до SCP/SSH, подготовка хоста (Docker, на VPS — edge-прокси), Compose по digest, health check, авто-rollback после переключения релиза (на первом выкате без previous — bootstrap); до переключения релиз сохраняется (§5, «Действия при отказе») |
| `Deploy monitoring` | только `main`, после успешного `Deploy staging` | `contents: read` | загружает `deploy/monitoring` в `/opt/dmc-268-monitoring` и запускает его `deploy.sh` ([MONITORING.md](MONITORING.md) §6), в том числе Tempo — приёмник трейсов приложения (§11); новых jobs и secrets трейсинг не добавляет. Отдельный job и своя группа concurrency `staging-monitoring`: его сбой не откатывает приложение, а в `staging-deploy` он держал бы lock VPS на время своего выката и задерживал `Promote staging tag` и всех ждущих за ним |
| `Deploy review bot` | только `main`, после успешного `Deploy staging` (при изменении `review_bot/` или ручном запуске) | `contents: read` | собирает бандл секретов из Environment `staging` ([SECRETS.md](SECRETS.md#бот-ревью-review_bot-cicd)) и деплоит `review_bot/` в `/opt/dmc-268-review-bot` через `review_bot/deploy.sh` в своей concurrency-группе `review-bot-deploy` (§9.1); при нехватке секретов пропускается с notice |
| `Promote staging tag` | после успешного health check | `contents: read`, `packages: write` | под lock `staging-deploy` читает `.deploy-state` на VM; если там всё ещё этот digest — `:staging-previous` ← `:staging`, `:staging` ← проверенный digest, иначе warning и пропуск |

**Обновление `.test_durations`.** По этому файлу в корне репозитория pytest-split балансирует integration-шарды; в нём только integration-тесты. Создать или обновить: скачать artifact `test-durations` зелёного прогона `main` (Actions → прогон CI/CD → Artifacts), распаковать в корень репозитория (внутри один файл `.test_durations`) и закоммитить отдельным PR. Другое место для файла не задавать: `--durations-path` вне checkout сдвигает rootdir pytest (см. `Python integration (k/4)` выше). Устаревший файл корректности не нарушает: тест без записи получает среднюю длительность, страдает только баланс шардов.

**Skylos quality** (#263). Job `skylos-quality` запускает `scripts/skylos_quality.sh` — единственное место пина Skylos (`SKYLOS_VERSION`, запуск через `uvx`); его зависимости резолвятся по состоянию PyPI на `SKYLOS_RESOLVED_BEFORE` (`uvx --exclude-newer`, день после релиза пина), поэтому новый релиз зависимости гейт не меняет, а при подъёме пина обе строки меняются вместе. База диффа на PR — первый родитель merge-коммита PR (`HEAD^1`, как у `PR size label`): `pull_request.base.sha` может указывать на более старую вершину базы, и в дифф попали бы чужие изменения `main`; на push в `main` — `github.event.before` (только диапазон push); при `workflow_dispatch` job пропускается: диапазона нет. Checkout с `fetch-depth: 0`. Проходы `--gate` выполняются все, job красный, если упал любой: (1) `--quality --danger --secrets --diff-base BASE --diff BASE` — новые находки в изменённых строках, легаси в них не попадает; (2) `--quality --diff-base BASE --select SKY-Q301,SKY-C303,SKY-C304` — функции изменённых файлов, которые превысили порог сложности, числа аргументов или длины либо ухудшили эту метрику относительно merge-base: так ловится функция, выросшая без правки строки `def`, а легаси без ухудшения не считается. Вердикт прохода 2 выносит `scripts/skylos_changed_functions.py` по его JSON-отчёту (Skylos идёт с `--force`): красят только `introduced` и `worsened`, а `unverified` — нет: так Skylos помечает файл, которого нет под тем же путём в merge-base, то есть новый (его целиком проверяет проход 1) или перенесённый; (3) Python-файлы, перенесённые с правками (`git diff -M`, похожесть меньше 100 %), — тот же проход 2 во временном git-репозитории, где в базе лежит версия файла из merge-base под новым путём: функция, которую перенос ухудшил, красит job, как при правке на месте, а чистый перенос легаси — нет. Метрики не-Python файлов Skylos с базой не сравнивает вовсе, ни на месте, ни при переносе (`unverified`): их проверяет только проход 1. Пороги (`complexity`, `max_args`, `max_lines`), лимиты гейта (`max_quality`, `max_high`, `max_dead_code` равны 0, `rules`) и исключения — в `[tool.skylos]` `pyproject.toml`; critical-находка и секрет валят гейт при любых лимитах. JSON проходов — artifact `skylos-report` (`moved-functions.json` — только при переносах с правками), итог — в job summary. Код выхода: 0 — все гейты прошли, 1 — гейт упал, 2 — нет базы диффа (или её merge-base с `HEAD`) или анализ не завершён.

Локально — та же команда и тот же пин (нужен uv): `git fetch origin && scripts/skylos_quality.sh origin/main [каталог отчётов]`; дифф включает и незакоммиченные правки отслеживаемых файлов, а перенос проход 3 видит только после `git mv` (или `git add`): неотслеживаемый файл git переносом не считает.

Исключения. Skylos читает `[tool.skylos]` из merge-base диффа, а не из ветки PR: PR не может ослабить собственный гейт, правка конфига действует на PR после её мержа. Ложное срабатывание в своём PR глушится на строке находки комментарием `# skylos: ignore` (вся строка) или `# skylos: ignore[SKY-…]` (одно правило; у находок мёртвого кода ID правила нет), причина — в том же комментарии. В `Dockerfile` такой комментарий ставят отдельной строкой над находкой, а в shell-скриптах Skylos 5.4.0 его не читает: там остаётся поправить код. Каталог целиком — строка в `exclude` с комментарием-причиной над ней, отдельным PR, который мёржится раньше нуждающегося в нём. Имя, которое вызывает только стандартная библиотека (`do_PUT` у `http.server`), — строка с причиной в `[tool.skylos.whitelist.documented]`. Правило целиком — строка в `ignore` с причиной, и только если в полном скане `main` ложны все его находки: так выключены `SKY-D211`, `SKY-D217` (SQLAlchemy Core читается как сырой SQL; собранные из строк `SELECT`, `INSERT`, `UPDATE` и `DELETE` ловит ruff `S608`, а DDL, `SET` и `LISTEN` не ловит ничто — их смотрит ревьюер), `SKY-D260` (русский текст и цитаты атак в спеках) и `SKY-L014` (имена вида `*_TOKEN` в фейках; секреты ищет gitleaks). Фейковым секретам тестов (`.gitleaks.toml`) запись не нужна, а allowlist секретов в конфиге у Skylos нет: сканер секретов пропускает тестовые пути (`tests/`, `test_*.py`). Фейковый секрет вне них (например, в `.env.example`) — значение с маркером `FAKE_…_DO_NOT_USE` по конвенции `.gitleaks.toml` или `# skylos: ignore[SKY-S101]` с причиной на той же строке; комментарий на строке выше не действует.

**Skylos full scan** — отдельный workflow `skylos-full-scan.yml` (#263), не job `ci-cd.yml`: только отчёт по всему дереву вместе с легаси. Срабатывает на push в `main`, вручную и на PR, который меняет сам workflow, `scripts/skylos_quality.sh` или `pyproject.toml`; права `contents: read`, более новый push той же ветки отменяет идущий скан, до 45 мин. Запускает `scripts/skylos_quality.sh --full` — тот же пин, один проход `--quality --danger --secrets --force` без `--gate`, конфиг берётся из самого дерева. Находки job не красят (`--force`), сбой скана красит, `continue-on-error` нет. Зелёный скан может быть неполным: кандидаты в мёртвый код, до которых проверка не дошла за `SKYLOS_GREP_BUDGET` (600 с), и файлы, которые не разобрались, в находки не попадают, они видны в полях отчёта `dead_code_abstentions` и `analysis_errors`. Отчёт — artifact `skylos-full-scan` (`full-scan.json`). В required checks правил `main` не входит. Старый код сверх порогов размера и сложности — принятый долг (#263): гейт не даёт ему расти, полный скан показывает остаток.

Корневые permissions workflow: `contents: read`. Остальное — только у job, которому это нужно.

**Docs size budget** — отдельный workflow `docs-size-budget.yml` (#380), не job `ci-cd.yml`: срабатывает на PR, если изменились `docs/*.md` верхнего уровня или сам workflow, права `contents: read`. На merge-коммите PR (`fetch-depth: 2`) сравнивает размер каждого добавленного, изменённого или переименованного `docs/*.md` до (`HEAD^1`) и после (`HEAD`); переименованный файл сравнивается с размером под старым путём, подкаталоги `docs/` не проверяются, удалённые файлы и имена с управляющими символами пропускаются. Файл, который вырос и стал больше бюджета `DOCS_SIZE_BUDGET_BYTES` (81920 байт = 80 KiB), даёт annotation `warning` и строку job summary (файл, размер до и после, прирост, бюджет). Job не краснеет из-за размера и в required checks правил `main` не входит.

**SYNC drift** — отдельный workflow `sync-drift.yml` (#270), не job `ci-cd.yml`: paths-фильтр нужен только ему. Срабатывает на PR, если изменились `.agents/**`, `.github/**` (весь каталог, который сканирует скрипт, сам workflow тоже) или `scripts/check_sync_drift.py`, и на каждый push в `main`; расписания нет; права `contents: read`. Ставит uv 0.12.11 и Python 3.13, как остальные джобы, и запускает скрипт через `uv run --no-project`: скрипт только на stdlib, окружение проекта не синхронизируется. Забирает `main` ui (`larchanka-training/dmc-268-ui-t6`, публичный, без токена) в `ui-main/` и сравнивает двумя шагами: `check_sync_drift.py markers` — побайтно все файлы под `.agents/` и `.github/` обоих репо со строкой `SYNC: mirrored in dmc-268-{ui,api}-t6/<путь>`, где `<путь>` — путь самого файла (цитата маркера в `.agents/README.md` и маркер внутри JSON не считаются); `check_sync_drift.py json-dirs` — `diff -r` JSON-путей без маркера из фразы «JSON files under … carry no marker» в sync map `.agents/README.md` обоих репо (каталоги целиком, включая `.jsonl` и `.diff`; `create-issue/examples/*/batch.json` — по файлам). Второй шаг идёт и после красного первого. Расхождение, файл только с одной стороны, каталог из sync map, которого нет ни в одном репо, — красный check `SYNC drift vs ui main` со списком файлов; sync map без этой фразы — тоже красный (exit 2). Источник — ui: между мержем PR в ui и копией в api check красный намеренно, это сигнал доделать копию, поэтому в required checks правил `main` он не входит. Порядок копирования — `.agents/README.md` § Sync map.

**Markdown links** — отдельный workflow `md-links.yml` (#270, Ч.2), не job `ci-cd.yml`. Срабатывает на каждый PR — без paths-фильтра: перенос или удаление любого файла ломает ссылки на него, даже если PR не трогает `.md`, — и на каждый push в `main`; права `contents: read`. Ставит uv 0.12.11 и Python 3.13, как остальные джобы, и запускает `.github/scripts/check_md_links.py` через `uv run --no-project` (только stdlib). Скрипт — SYNC-копия из ui (`.agents/README.md` § Sync map): побайтное совпадение проверяет SYNC drift. Он читает отслеживаемые `*.md` в `docs/`, `.agents/`, `AGENTS.md` и `test-prs-dataset/README.md`: относительная ссылка вне кода должна вести на отслеживаемый файл или каталог, якорь на `.md` — на id заголовка, как его строит GitHub, или на `<a id>` / `<a name>`. Внешние URL не проверяются. Битая ссылка — красный check `Markdown links` со строками `путь:строка: цель: причина`; в required checks правил `main` он не входит.

**PR hygiene** — отдельный workflow `pr-hygiene.yml` (ui#336), не job `ci-cd.yml`: срабатывает на PR (`types: [opened, edited, synchronize, reopened, ready_for_review, converted_to_draft]`), права `contents: read`. Забирает историю (`fetch-depth: 0`), ставит uv и запускает `.github/scripts/check_pr_hygiene.py` через `uv run --no-project`. Проверяет формат заголовка PR по Conventional Commits и лимит 72 символа для заголовка PR и тем коммитов (кроме merge/revert), обязательные разделы описания по порядку (`What`, `Why`, `How to verify`, `Refs`), непустые разделы и наличие ссылки `Refs #N` / `Refs owner/repo#N` у готового (не draft) PR, а также отсутствие closing keywords (`Closes`/`Fixes`/`Resolves`) в заголовке, теле PR (вне комментариев и блоков кода) и сообщениях коммитов. Job не входит в required checks правил `main`.

**Deploy prod** — workflow `deploy-prod.yml` (#308): ручной запуск с `main`, обязательный однострочный `reason`, права `contents: read`, `packages: read`. Job `deploy-prod` идёт в Environment `production`: нужен approve его ревьюера (порядок approve и lock `staging-deploy` — §5, п. 6). Выкатывает digest, который был под `:staging` при запуске; если тег сдвинулся до того, как job получил lock `staging-deploy`, — отказ (`Refused: …`), запустить заново. Свой project (§8.1); откат и итог — §5, п. 6.

**Prod webhook outcome** — ручной workflow `prod-webhook-outcome.yml` (#308, staging — #574), только чтение: `workflow_dispatch` с `main`, обязательный `delivery_id` (GUID `X-GitHub-Delivery` из Recent Deliveries prod или staging App), `stack` — `prod` (по умолчанию) или `staging`, права `contents: read`, без Environment и без lock `staging-deploy`. Нужен, пока у команды нет SSH на курсовой VPS: по SSH (цель — тот же шаг **Resolve prod target**: staging работает на том же VPS, пока не задан `STAGING_HOST`) читает логи контейнеров `webhook-worker` проекта `dmc-268-api-prod` или `dmc-268-api-staging` за 168 часов и показывает в job summary только строки `GitHub webhook delivery <id> event=… status=…` этой доставки ([WEBHOOK_WORKER.md](WEBHOOK_WORKER.md)); пустой результат — доставка ещё не обработана, отложена, id неизвестен, либо контейнер пересоздан более поздним выкатом (его лог пропал). Ничего на хосте не меняет.

**Staging run logs** — ручной workflow `staging-run-logs.yml` (#395, AC4), только чтение: `workflow_dispatch` с `main`, обязательный `run_id` (UUID прогона), права `contents: read`, без Environment и без lock `staging-deploy`. Нужен, пока у команды нет SSH на курсовой VPS: по SSH (цель — копия шага **Resolve prod target**, как у **Prod webhook outcome**) читает логи контейнеров `api`, `worker` и `webhook-worker` проекта `dmc-268-api-staging` за 168 часов и показывает в job summary по каждому сервису число JSON-строк и не-JSON строк в окне, число строк с этим `run_id` (в том числе `0`) и первые 5 таких строк (длинная строка сокращается через `[...]` внутри длинных значений, поле `run_id` остаётся целым). Строка считается найденной, только если это JSON-запись с полем `"run_id": "<id>"` ([MONITORING.md](MONITORING.md#json-логи)); любая другая строка, например access-лог `api` с query-строкой, не печатается, а только считается. У `api` на обычном прогоне строк с `run_id` может не быть: поле есть лишь у записей внутри публикации в очередь. Сервис без контейнера отмечен в summary, а проект без всех трёх даёт ошибку, как и сбой `docker logs`. Пустой результат — у прогона не было таких записей, либо контейнер пересоздан более поздним выкатом (его лог пропал). Ничего на хосте не меняет.

**Live corpus evaluation** — ручной платный workflow `eval-live.yml` (`workflow_dispatch`, `contents: read`), не job `ci-cd.yml` и не required check: ключ — organization secret `AI_DMC268_T6` ([SECRETS.md](SECRETS.md)), группа concurrency `eval-live-eurouter` без отмены идущего прогона. Входы: `model`, `export_raw_responses`, `corpus` (`main`, `rules`, `rag`), `rag_arm` (`none` по умолчанию, `graph`), `policy_arm`, `review_prompt`. Для `corpus=rag` ([TEST_PLAN §3.5.1](TEST_PLAN.md#351-запись-replay-и-гейт-146)) шаг `Validate corpus` требует `policy_arm=none`, `review_prompt` с секцией retrieved (`v5`, `v7`, `v8` или `v10`; #498, #318) и `rag_arm` `none` или `graph` и до платных шагов запускает `validate_dataset.py --final --profile rag`; `rag_arm=graph` при `main` и `rules` отказывает. Артефакты: `eval-live-<corpus>-<arm>-<run id>-<attempt>` и при `export_raw_responses` `eval-live-raw-…`; `<arm>` — `policy_arm`, для `rag` — `<policy_arm>-<rag_arm>` (`none-none` — плечо A, `none-graph` — B).

---

## 2. Инструкция по deployment

Стенд должен уже существовать ([INFRASTRUCTURE.md](INFRASTRUCTURE.md)). Secrets и variables — [SECRETS.md](SECRETS.md).

1. Settings → Environments → `staging`: Deployment branches → только `main`; для Terraform-хоста заполнить secrets/variables environment (доступ к курсовому VPS — organization secrets и repository variables, §8). Для ссылки на конкретный Run задать публичную Environment variable `PORTAL_URL` адресом UI (§2.1). Required reviewers по умолчанию не включать — см. [SECRETS.md](SECRETS.md) §2.
2. Push (или merge) в `main`.
3. Дождаться зелёных проверок и job **Push Docker image** (immutable `:sha` + digest в логах).
4. Job **Deploy staging** выбирает цель (§8), собирает bundle и проверяет GitLab config в точном target digest до первого upload/SSH; только после успеха копирует `deploy/` в `APP_DIR` (`/opt/dmc-268-api` на Terraform-хосте, `/opt/dmc-268-api-staging` на курсовом VPS), готовит хост и выкатывает образ по digest; на хосте candidate env-файлы и тот же local image ID проходят admission до замены live config/state; bootstrap снимается после допуска и перед `compose up --pull missing`.
5. Runner проверяет `GET /healthcheck` снаружи, 12 × 5 с: Terraform-хост — `STAGING_HEALTH_URL` или `http://$STAGING_HOST/healthcheck`; курсовой VPS — `https://staging-api.<APP_DOMAIN>/healthcheck` через edge-прокси.
6. Успех: job **Promote staging tag** продвигает проверенный digest в `:staging`, прежний `:staging` сохраняется как `:staging-previous`. Неуспех deploy или health: авто-rollback (первый выкат без previous → bootstrap), но deploy, остановленный до переключения релиза, оставляет релиз как есть (§5, «Действия при отказе»); отдельное сообщение при ошибке rollback, job красный.

Повторный ручной запуск того же workflow: **Actions → CI/CD → Run workflow** (ветка `main`).

Локально образ без выката:

```bash
docker build -t dmc-268-api:local .
docker run --rm -p 8000:8000 dmc-268-api:local
curl -fsS http://127.0.0.1:8000/healthcheck
```

### 2.1. Проверка ссылки на Run (#111)

До штатного выката настройте публичную variable (для текущего staging задана
и прочитана обратно 10.10.2026):

```bash
gh variable set PORTAL_URL --env staging -R larchanka-training/dmc-268-api-t6 \
  --body 'https://staging-ui.dmc268-t6.axyi.ru'
gh variable list --env staging -R larchanka-training/dmc-268-api-t6 \
  --json name,value --jq '.[] | select(.name == "PORTAL_URL")'
```

Workflow читает `vars.PORTAL_URL` в «Bundle application secrets», включает ключ
в `names` → `APP_SECRETS_B64` → `env-file.sh` (`WORKER_ENV_KEYS`) → `worker.env`
→ только review-worker (`worker`). Незаданное/пустое итоговое значение не создаёт
ключ: worker стартует без ссылки. Environment перекрывает одноимённую repository
variable. URL не выводится из `STAGING_HEALTH_URL` или API-домена; для отдельного
UI на Terraform-хосте задайте его origin явно. Rollback сохраняет текущий
`worker.env`, включая URL, записанный перед неуспешным выкатом.

Непустой `PORTAL_URL` проверяется до запуска ресурсов worker; допустимые базы,
синтаксические ограничения и ошибка без значения URL описаны в
[SECRETS.md — PORTAL_URL](SECRETS.md#portal_url). Незаданное или ровно пустое
значение по-прежнему позволяет стартовать без ссылки.

При ошибке worker не стартует, `up --wait` не проходит, CI запускает авто-rollback
с текущим `worker.env`. Если предыдущий релиз уже содержит валидатор, откат
падает так же (`rollback failed`, review-worker нездоров). Если релиз старше
#214, откат может пройти, но старый worker снова строит некорректные ссылки.
В обоих случаях исправьте `vars.PORTAL_URL` (Environment `staging` перекрывает
repository variable) и повторите штатный выкат. CI пересобирает bundle и
перезаписывает `worker.env`, поэтому правка файла на хосте не является устойчивым
исправлением. Только ручной `deploy.sh` без bundle сохраняет текущий env-файл;
подробности восстановления — в том же разделе SECRETS.

После reviewed merge в `main` и зелёного **Deploy staging** проверьте на хосте
только публичный ключ, не печатая остальные переменные. Для курсового VPS:

```bash
cd /opt/dmc-268-api-staging
docker compose -p dmc-268-api-staging -f compose.yml -f compose.edge.yml --env-file .env \
  exec -T worker python -c 'import os; print(os.environ.get("PORTAL_URL"))'
```

Ожидается `https://staging-ui.dmc268-t6.axyi.ru`. На Terraform-хосте используйте
`/opt/dmc-268-api`, проект `dmc-268-api` и `compose.ports.yml` (§8).
В подключённом `axyi/dmc268-t6-sandbox` запустите новый обычный review с настоящим
GitHub App/LLM: открытый PR, новый head с зелёным CI и активным `ai-review`.
Дождитесь завершения и запишите UUID этого Run из портала. Старый check-run
не подтверждает доставку новой настройки; PR CI не выкатывает staging.

С рабочей машины получите check-runs нового head, выберите `id`, чей
`external_id` совпадает с UUID нового Run, и проверьте его summary и
`details_url`:

```bash
head_sha='<полный SHA нового sandbox head>'
run_id='<UUID нового Run из портала>'
gh api "repos/axyi/dmc268-t6-sandbox/commits/${head_sha}/check-runs?check_name=AI%20Review&filter=all&per_page=100" \
  --paginate --jq '.check_runs[] | {id, external_id, html_url, status}'
check_run_id='<id выбранного check-run>'
gh api "repos/axyi/dmc268-t6-sandbox/check-runs/${check_run_id}" > /tmp/check-run-111.json
jq -e --arg run_id "${run_id}" --arg head_sha "${head_sha}" \
  --arg url "https://staging-ui.dmc268-t6.axyi.ru/runs/${run_id}" \
  '.name == "AI Review" and .status == "completed" and .head_sha == $head_sha
   and .external_id == $run_id and (.output.summary | contains($url))
   and .details_url == $url' /tmp/check-run-111.json
jq -r '.html_url, .external_id, .head_sha, .details_url, .output.summary' /tmp/check-run-111.json
```

Откройте URL `/runs/{run_id}` из summary в авторизованном портале и подтвердите
тот же Run UUID. Кнопка «View more details» (`details_url`) check-run должна
открывать тот же Run. Корень портала в `details_url` при ссылке в summary
значит, что выкачен образ без #172; без ссылки и в summary — что `PORTAL_URL`
не дошёл до worker. К PR/приёмке приложите свежий `html_url`
check-run, UUID, SHA/digest staging и результат открытия страницы. Пока нет
штатного deployment или нужного доступа, live AC остаётся **pending**; зелёные
локальные тесты его не подтверждают.

### 2.2. Нагрузка на ACK вебхука staging (#163)

Ручной workflow **Webhook ACK load (staging)** (`.github/workflows/webhook-ack-load.yml`) меряет
ACK `POST /webhooks/github` на staging против [SD §13](SYSTEM_DESIGN.md#13-нефункциональные-требования):
p95 < 500 мс, внутренняя цель 200 мс. Запускается только через `workflow_dispatch`; job идёт
лишь для `main`, в `environment: staging`. Настоящая защита — branch policy environment
`staging` (Deployment branches → только `main`, [SECRETS.md §2](SECRETS.md#2-хранение-в-cicd) п. 4):
с другой ветки secrets environment недоступны.

Что отправляется. `scripts/webhook_ack_load.py` шлёт подписанные `GH_WEBHOOK_SECRET` доставки
`ping` без `installation`, с id `loadtest-<uuid4>`; тело добивается до `body_bytes` массивом
мелких объектов. API сохраняет каждую как квитанцию, `webhook-worker` завершает её как
`ignored_irrelevant_event`: ни Run, ни запросов к GitHub или LLM. Квитанции удаляются через
30 дней. Сначала идёт разогрев: по одной доставке на соединение, в счёт статусов входит, в
задержку нет.

Входы и лимиты (их же проверяет скрипт):

| Вход | По умолчанию | Предел |
| --- | --- | --- |
| `window` | — (обязателен) | одна непустая строка до 300 символов без управляющих символов: согласованное окно, кто согласовал, ссылка на issue/комментарий |
| `count` | 200 | 1000 доставок (плюс разогрев) |
| `concurrency` | 5 | 10 одновременно |
| `body_bytes` | 16384 | от 64 (размер `ping` без добивки — 63 байта) до 65536 байт |

Скрипт останавливается сам (fail-fast), если доставка разогрева не получила 202, после 5
неудачных замеряемых доставок подряд, когда среди 20 и более замеряемых доставок неудач
больше 10 %, или через 600 с (`--max-seconds`; job ограничен 15 минутами); отчёт пишется и
тогда, job падает. Превышение p95 — результат отчёта, не ошибка.

Цель скрипт тоже проверяет сам: доставки уходят только на локальный стенд (`localhost`,
127.0.0.0/8, `::1`) или на staging — первая DNS-метка хоста начинается со `staging` (курсовой VPS,
`staging-api.<APP_DOMAIN>`) или хост ровно равен `STAGING_HOST` (Terraform-хост; workflow передаёт
переменную в шаг нагрузки), а на любой другой хост, например `api.<домен>` или IP без
`STAGING_HOST`, скрипт ничего не шлёт и выходит с кодом 2. Это защита от случайного ручного
запуска, а не от намеренного: `STAGING_HOST` задаёт сам оператор, а правило префикса пропустит
любой хост, чья первая метка начинается со `staging`.

Окно. Staging делит VPS с prod, поэтому нагрузку заранее согласуют в issue или канале
команды. Время, длительность, имя согласовавшего и ссылку на согласование вписывают в
`window`. Запускает
участник с правом write на репозиторий (условие GitHub для `workflow_dispatch`). На время окна
не запускают deploy, promotion, Rollback и Deploy prod. Workflow в группу `staging-deploy` не
входит и lock выкатов не берёт. Workflow проверяет только форму `window` и записывает его;
соблюдение окна остаётся на людях.

Результат. Step summary и артефакт `webhook-ack-load-<run_id>-<attempt>` (JSON, хранится 90
дней): окружение, commit, `window`, хост, число доставок, фактический размер тела, статусы,
первая причина каждого вида транспортной ошибки (класс и сообщение, адрес цели вырезан),
p50/p95/p99/max (nearest rank, обрезка до 0,01 мс) и вердикт; при неудачной доставке или
досрочной остановке вердикт начинается с `INVALID`.
Клиент — GitHub-hosted runner, поэтому в цифрах есть WAN и TLS новых соединений, а не только
ACK сервера.

### 2.3. Приёмка мониторинга staging (#186)

Ручной workflow **Monitoring acceptance** (`.github/workflows/monitoring-acceptance.yml`)
собирает доказательства по AC #186 с хоста staging: стек и цели Prometheus, данные дашборда,
`permission denied` ролей мониторинга, возраст дампа и копии в R2, прогон восстановления во
временную БД и тестовый алерт в Telegram. Запускается только через `workflow_dispatch`; job
идёт лишь для `main`, в `environment: staging`, с правами `contents: read` и своей группой
concurrency `staging-monitoring-acceptance`. Рассчитан на курсовой VPS (режим `edge`,
SSH-пользователь root). Состав проверок — «Приёмка на staging» в
[test-plan/monitoring-checks.md](test-plan/monitoring-checks.md#приёмка-на-staging).

---

### 2.4. GitLab staging и trusted operator (#335)

Полный setup create → bind-project → inspect → authorized activate → process admission →
project webhook → real MR / replay → revoke и удаление test hook находится
в [SECRETS.md, Installed GitLab](SECRETS.md#installed-gitlab--защищённая-конфигурация-и-управление-169).
Keyring — protected Environment secret `GITLAB_CREDENTIAL_KEYS`; variables —
`GITLAB_ACTIVE_KEY_ID`, `GITLAB_ALLOWED_ORIGINS`, optional `GITLAB_PRIVATE_ORIGINS` и
`GITLAB_WEBHOOK_INTAKE_ENABLED`. JSON в GitHub UI вводится raw, без shell quote wrappers.

`gitlab.env` (0600) получает core/private config и подключается к `api` (для
self-service подключения из портала, #375 — как `bitbucket.env`), обоим workers
и `gitlab-admin` под profile `gitlab-operator`. Admission flag идёт отдельно в
`api.env`. В обычном `compose up` operator не стартует; его entrypoint
`python -m app.gitlab_admin` принимает subcommand, DB и `gitlab.env`, без ports,
GitHub/LLM credentials и broker/cache. Он не создаёт подключения при deploy.
Compose run команды используют текущие project, `.env`, `compose.yml` и edge/ports
override, `run --rm --no-deps -T`; secret JSON идёт в `--secrets-fd 0` через stdin.
Operator использует `pull_policy: missing`, поэтому cached reviewed image после deploy
не требует нового login. При отсутствии cache нужен отдельный authorized GHCR pull/login
через protected stdin; deployment удаляет временный pull token. В установленном
Compose 2.19 у `run` нет `--pull`; policy live API/workers/bootstrap остаётся `always`.

Без GitLab settings всё остаётся default-off. Начальная подготовка допускает полный
runtime с API flag `false`; активировать конкретную разрешённую installation нужно
отдельно, затем включить process admission. Частичный/nonempty invalid runtime,
недопустимый boolean или nonempty malformed private origins отклоняется. Пустой или
unset GitHub source пропускается; private project на gitlab.com не требует private
network opt-in. Custom CA mounts этим изменением не добавлены.

CI в шаге **Validate application bundle and GitLab configuration** проверяет format
всего application bundle, затем до **первого** SCP/SSH запускает target-image validator
с `--network none` и protected temporary env input из generated role files, без secret
argv. Unknown name, одинарная кавычка или trailing backslash в значении отклоняются
здесь: Deploy ещё не запускался, automatic rollback пропускается; исправьте source
config и повторите reviewed workflow. Registry token передаётся stdin,
`DOCKER_CONFIG` и input удаляются на всех путях. Manual deploy сначала stage-ит role
files: отсутствие `APP_SECRETS_B64` сохраняет текущие значения; CI explicit empty
bundle удаляет их. Admission предшествует изменениям role files, `.env`, state,
switch marker и сервисов. Запрошенный tag разрешается один раз в immutable registry
release ref; GitLab probe и startup используют один local image ID, `up --pull missing`
не даёт service `pull_policy: always` повторно подтянуть изменившийся tag.

<a id="gitlab-orphan-stage"></a>

**Orphan stage после аварии.** Host deploy создаёт owner-only staging-каталог
`${APP_DIR}/.stage.*` на том же filesystem, что live role files. Обычный exit trap
убирает его, но SIGKILL и падение хоста не выполняют trap. Копии secrets могут
остаться на постоянном диске и пережить последующую rotation; следующий
deploy/rollback их не читает и автоматически не удаляет.

Для разрешённого operator recovery:

1. Выберите согласованный staging `APP_DIR` (§8.1) и сериализуйте работы: дождитесь
   завершения/согласованной остановки CI deploy/rollback, запретите новые workflow
   и ручные deploy/rollback на время проверки. Одна CI concurrency group не
   исключает ручные процессы. Не удаляйте каталог во время активной операции.
2. Смотрите только names/owner/mode/mtime и состояние процессов, не содержимое
   role files. Примеры read-only проверки приведены ниже. Для **одного явно
   выбранного** `.stage.*` внутри этого `APP_DIR`
   установите, какой завершённой операции он принадлежал; проверьте отсутствие
   deploy/rollback и дочерних процессов, открытых файлов и cwd в нём. Старый mtime
   сам по себе не доказывает abandonment. Если ownership/activity неясны,
   остановитесь и согласуйте проверку с оператором этой операции.
3. После подтверждения abandonment удалите только согласованный точный путь,
   повторно проверив его parent, owner и отсутствие symlink; не используйте
   wildcard/global `.stage.*` cleanup. Не удаляйте live role files, активный stage,
   `.deploy-state`, switch markers или рабочие поколения релиза. Затем возобновите
   согласованные deploy/rollback и проверьте их обычный status.
4. При rotation учитывайте все копии secrets: live role files, abandoned stage,
   operator input, временные registry credentials, snapshots и protected backups.
   Ограничьте доступ и примените согласованную retention/backup процедуру; удаление
   файла не обещает secure erasure с диска/snapshots. При подозрении на раскрытие
   отзовите/замените затронутый credential поддерживаемым способом. Старые key ID
   сохраняйте до поддерживаемой перезаписи всех нужных ciphertext; автоматического
   удаления ключей или stage sweep эта процедура не добавляет.

Пример для Linux-хоста с GNU `stat`/`find`/`ps` и `lsof`: сначала получите у оператора
точный stage и PID исходной операции из защищённой записи. Нужны права видеть
**все** процессы и открытые файлы этой операции, включая других пользователей;
запускайте блоки от root (`EUID=0`). Root сам по себе не гарантирует полную
видимость (например, в ограниченном namespace); неполная видимость, отсутствующая
команда, permission error или иной сбой — stop, согласуйте доступ. Этот блок ничего
не удаляет и не читает credential contents:

```bash
# Задайте точные согласованные APP_DIR, stage_path, operation_pid; без glob.
if (( EUID == 0 )) && [[ -n "${APP_DIR:-}" && -d "$APP_DIR" && ! -L "$APP_DIR" &&
      -n "${stage_path:-}" && "$stage_path" == "$APP_DIR"/.stage.* &&
      "${stage_path%/*}" == "$APP_DIR" && -d "$stage_path" && ! -L "$stage_path" &&
      "${operation_pid:-}" =~ ^[1-9][0-9]*$ ]] &&
  command -v stat >/dev/null && command -v find >/dev/null &&
  command -v ps >/dev/null && command -v lsof >/dev/null; then
  stage_inspection_incomplete=0
  stage_check() {
    local check="$1" rc
    shift
    if "$@"; then rc=0; else rc=$?; stage_inspection_incomplete=1; fi
    printf '%s rc=%s\n' "$check" "$rc"
  }
  stage_check stat stat -c 'path=%n owner=%U:%G mode=%a mtime=%y' -- "$APP_DIR" "$stage_path"
  stage_check find find "$stage_path" -xdev -maxdepth 1 -printf '%y %u:%g %m %TY-%Tm-%TdT%TH:%TM %f\n'
  stage_check parent-ps ps -p "$operation_pid" -o pid=,ppid=,pgid=,comm=
  stage_check children-ps ps --ppid "$operation_pid" -o pid=,ppid=,pgid=,comm=
  stage_check stage-lsof lsof -nP +D "$stage_path"
  if (( stage_inspection_incomplete != 0 )); then
    printf '%s\n' 'Inspection needs operator review; cleanup is not established.' >&2
    false
  fi
else
  printf '%s\n' 'Stage inspection prerequisites failed; recovery stopped.' >&2
  false
fi
```

`ps` выводит только PID/PPID/PGID/comm, без полного argv с возможными secrets.
Повторите `ps --ppid <PID> -o pid=,ppid=,pgid=,comm=` для каждого найденного потомка,
пока не проверено всё дерево (включая сменивших process group детей). Если родитель
завершился, учтите известных из записи операции детей, в том числе reparented;
неполное дерево требует остановки. Сверяйте PID
с записью операции, чтобы не принять повторно использованный PID за прежний.
Для каждого ещё существующего PID проверьте cwd, подставив его в точный список
`operation_pids` (через запятую, без пробелов):

```bash
# operation_pids: set the reviewed operation PID list, comma-separated, no spaces.
if (( EUID == 0 )) && [[ "${operation_pids:-}" =~ ^[1-9][0-9]*(,[1-9][0-9]*)*$ ]] &&
  command -v lsof >/dev/null; then
  if lsof -nP -a -p "$operation_pids" -d cwd; then rc=0; else rc=$?; fi
  printf 'cwd-lsof rc=%s\n' "$rc"
  if (( rc != 0 )); then
    printf '%s\n' 'Cwd inspection incomplete; recovery stopped.' >&2
    false
  fi
else
  printf '%s\n' 'Cwd inspection prerequisites failed; recovery stopped.' >&2
  false
fi
```

`lsof +D` показывает открытые файлы/cwd внутри выбранного stage; cwd процесса также
нужно проверить по второму примеру. Не скрывайте stderr и не используйте `|| true`:
каждая проверка выполняется независимо и печатает свой rc. `ps` exit 1 при
завершившемся родителе/отсутствии детей не пропускает последующие проверки `lsof`.
`lsof` exit 1 неоднозначен: это могут быть отсутствие совпадений или ошибка;
смотрите stderr, ошибки/неполная видимость запрещают решение об удалении.
Нет вывода/exit 1, старый mtime или отсутствие PID сами по себе **не доказывают**
abandonment. Ненулевой rc помечает проверку как требующую отдельного разбора после
выполнения всех команд. Оператор должен подтвердить завершение исходной операции и
всех детей с достаточной видимостью, при необходимости повторить проверку и только
затем отдельно согласовать ручное удаление точного пути по п. 3. Ошибку доступа
нельзя считать «нет активности».

Retained `api.env` и `gitlab.env` manual deploy/rollback читают строго как generator
data `NAME='value'`, с multiline values и обязательным завершающим newline каждой
записи; arbitrary shell syntax/unquoted values не поддерживаются. Оба файла
проверяются даже в GitHub-only среде, никогда не `source`. Safe diagnostics включают
только фиксированные basename/category, например
`GitLab configuration_invalid (gitlab.env: format_invalid)` или
`GitLab configuration_invalid (api.env: read_failed)`; другие ошибки дают общий отказ.
Восстанавливайте файлы через generator/защищённый configuration deploy, без печати
секретов или ручного sourcing/editing на хосте.

Повторный deploy/rollback не создаёт installation, не вращает PAT/keyring и не меняет
binding. Rollback сохраняет текущие secrets/config и DB identity, проверяет существующий
schema guard и GitLab settings того же target ID. Если новый helper отсутствует, но
есть #169 runtime/API parsers, они выполняют ту же проверку. Unknown target с GitLab
config отклоняется до live mutation; truly absent GitLab config допускает старый
GitHub-only image (schema guard для rollback всё равно обязателен).
Не удаляйте key ID, пока они нужны для сохранённого ciphertext; отключение одной
тестовой installation — её revoke, а не выключение других tenants общим API flag.

Новый project hook создаётся **после** успешного separately authorized activate и
process admission; activate не зависит от hook. Settings → Webhooks, URL
`https://<staging-api>/webhooks/gitlab/<installation_id>` с UUID из create/inspect,
тот же protected `webhook_secret` в **Secret token** (`X-Gitlab-Token`), только
**Merge request events**, SSL verification включена. Сохраните hook, проверьте enabled
state и лишь затем создавайте приёмочный MR; Test в обычном новом setup не нужен.
Receiver требует stable `webhook-id` или `Idempotency-Key`; старый webhook UUID
недостаточен. [История delivery headers](https://docs.gitlab.com/user/project/integrations/webhooks/#delivery-headers)
указывает введение `Idempotency-Key` в 17.4 и `webhook-id` в 19.0, стабильность обоих
ID при retry и равенство значений. Если приходят оба, receiver требует равенство.
Protected steps и проверка установленной версии/headers — [SECRETS.md](SECRETS.md#installed-gitlab--защищённая-конфигурация-и-управление-169).
Signing token, custom headers/payload и canonical-check bypass не заменяют contract.

Восстановление **существующего** disabled hook — отдельный путь после исправления
причины, activation и process admission: **Test → Merge request events**, затем
проверка **2xx** и enabled state ([GitLab re-enable](https://docs.gitlab.com/user/project/integrations/webhooks/#re-enable-disabled-webhooks)).
По upstream [ProjectTestData](https://gitlab.com/gitlab-org/gitlab/-/blob/d993f849b41862881e4c4b2445f991fef0c67822/app/services/concerns/integrations/project_test_data.rb#L37-43)
Test берёт самый новый MR, отправляет action `open`, а без MR завершается ошибкой;
[WebHookService](https://gitlab.com/gitlab-org/gitlab/-/blob/d993f849b41862881e4c4b2445f991fef0c67822/app/services/web_hook_service.rb#L227-242)
создаёт обычные token/delivery headers. Открытый eligible MR может получить **настоящий
Run, LLM-вызовы и публикацию**, заняв head (`HEAD_ALREADY_REVIEWED`, PIPELINE_SPEC T1).
Сделайте recovery Test на согласованном отдельном MR **до создания приёмочного MR**;
если приёмочный MR уже есть, после Test отправьте новый push и измеряйте все counts
для нового head. Нельзя просто исключить диагностический Run того же head из counts.
Test не заменяет Resend; установленная версия и её live результаты ещё требуют proof.

GitLab open/update/reopen для bound enabled/available project проходят provider
eligibility при active connection, process admission, open MR/current head и
`wait_for_ci=never`. GitHub-метка `ai-review` для GitLab не требуется. Общий enqueue
дополнительно требует **active rule version и разрешённого `review.system` prompt**
(repository override либо active global version), **отсутствия активного Run для
этого MR (Р-2)** и отсутствия webhook Run для того же `(MR, head)` (PIPELINE_SPEC T1).
При `ActiveRunBlocker` доставка получает
`DEFERRED` только для другого head с запрошенной отменой активного Run; иначе —
`DUPLICATE`. Это не обещание повтора каждого конфликта: GitLab dispatch откладывает
receipt как `DEFERRED_RUN_TRIGGER` только для `DEFERRED`. Уже обработанный head
может дать `HEAD_ALREADY_REVIEWED`; дедупликация исходной доставки по stable key —
отдельная проверка durable intake.

Настройте rules/prompt **до доставки события**. `lock_candidate` без них возвращает
`MISSING_RULES`/`MISSING_PROMPT`, общий enqueue — `UNCONFIGURED`, GitLab dispatch —
`PROJECTED_PR`: receipt помечается обработанным (`mark_projected`), без deferred retry
и без создания Run. Resend с тем же stable key даёт duplicate и не запускает enqueue
заново. Sweep «2 мин без CI» выбирает только GitHub с `wait_for_ci=auto` и не
восстанавливает GitLab `never`. После исправления конфигурации отправьте **новое
eligible open/update/reopen событие с новым delivery key**; для приёмки — новый
push/head. Отсутствие rules/prompt потребляет receipt, а не Run/head. Необязательные
`review.conventions`/`review.verifier` pins не являются этим enqueue guard.

Для выполнения и успешной приёмки отдельно нужны рабочие workers/LLM
(operational readiness).
Используйте изолированный разрешённый project и только согласованные тестовые MR:
любой eligible MR может запустить review и расход LLM.
Затем подтвердите реальную доставку
через Recent events HTTP 202 и matching installation receipt в логе webhook-worker;
это intake proof, не `succeeded` Run. Replay — **View details → Resend Request**
исходной доставки, затем сравнение фактических Run/discussion/summary counts.
[GitLab Resend contract](https://docs.gitlab.com/user/project/integrations/webhooks/#inspect-request-and-response-details)
сохраняет данные и `Idempotency-Key`; при изменённом URL Resend недоступен.
Кнопка Test не заменяет replay. Ссылки подтверждают документированный contract;
установленная версия, наблюдаемые headers и replay без дублей требуют отдельного
живого evidence и пока не подтверждены этим wiring/runbook.
Завершение — revoke только test installation, проверка отказа intake/отмены работы,
затем удаление её project hook; остальные подключения продолжают работать.

Это wiring/runbook, не доказательство живого MR. Staging acceptance требует protected
operator/PAT/webhook доступ, reviewed image, prompts/rules/workers/LLM и реальный
succeeded GitLab run с inline findings, одной summary, replay без дублей и revoke.
GitLab onboarding UI не добавлен: подключение из портала —
[#375](https://github.com/larchanka-training/dmc-268-api-t6/issues/375) и
[UI #212](https://github.com/larchanka-training/dmc-268-ui-t6/issues/212), пользовательская
документация — [UI #205](https://github.com/larchanka-training/dmc-268-ui-t6/issues/205);
GitLab checklist — [#169 comment](https://github.com/larchanka-training/dmc-268-api-t6/issues/169#issuecomment-6399969129).

## 3. Образ и health check

Образ слушает `:8000`, Uvicorn `app.main:app`, пользователь `app`.

```http
GET /healthcheck
200 {"status":"ok"}
```

Сервисы staging (`deploy/compose/staging.yml`), все из одного compose-проекта:

| Сервис | Образ | Данные | Сеть |
|---|---|---|---|
| `api` | образ этого репозитория по digest | — | проектная + `dmc268-edge` (alias `api-staging`) |
| `bootstrap` | тот же образ, разово: `alembic upgrade head`, сид промптов | — | проектная |
| `worker` | тот же образ, `python -m app.worker` (#34): очереди ревью, очередь `index.repo` индексатора графа (#142), leader-цикл | — | только проектная |
| `webhook-worker` | тот же образ, `python -m app.webhook_worker` (#11): разбор квитанций вебхуков | — | только проектная |
| `gitlab-admin` | тот же образ, `python -m app.gitlab_admin`, только profile `gitlab-operator`; вручную `run --rm --no-deps -T` | — | проектная DB, без published ports |
| `postgres` | `postgres:17.11-alpine`, по digest | том `postgres-data` | только проектная |
| `rabbitmq` | `rabbitmq:4.3.6-management-alpine`, по digest, `hostname: rabbitmq` | том `rabbitmq-data` | только проектная |
| `redis` | `redis:8.10.2-alpine`, по digest, пароль, без персистентности, `maxmemory 128mb` + `allkeys-lru` (кэш, SD §10) | — | только проектная |

У PostgreSQL, RabbitMQ и Redis нет `ports:`: `ports:` в compose публикует порт на все интерфейсы в обход файрвола хоста. Панель управления RabbitMQ — через SSH-туннель к IP контейнера. Тома `postgres-data` и `rabbitmq-data` переживают выкат и rollback образа. Фиксированный `hostname` RabbitMQ держит имя узла, а с ним каталог данных в томе: без него каждое пересоздание контейнера начинало бы новый узел, и durable-очереди пропадали бы.

Образы хранилищ запиннены по digest (`<имя>:<версия>@sha256:…`), как Caddy в `deploy/edge/compose.yml`. При наличии digest Docker игнорирует тег, поэтому перевыкат и rollback не сдвигают хранилище на другую сборку; тег оставлен как подпись версии. Обновление — отдельным PR: `docker buildx imagetools inspect postgres:<версия>-alpine`, строка `Digest:` (digest multi-arch индекса), тег и digest меняются вместе. Автооткат использует Compose-файлы, уже выложенные упавшим run N+1. Ручной rollback обновляет Compose из своего checkout только в режиме `edge`; в `ports` (Terraform-хост) workflow обновляет скрипты, сохраняя Compose на хосте. Пин хранилища вместе с образом приложения не откатывается: revert-коммит возвращает прежнюю ссылку на образ, но совместимость данных при возврате на старую версию не гарантирует — обновление хранилища проверять до мержа. Локальный `docker-compose.yml` и service-контейнеры CI остаются на плавающих тегах (`17-alpine`, `4-management-alpine`, `8-alpine`).

Миграции #132 идут после схемы policy/context #136: `20261012_0030` →
`20261010_0029` (App identity) → `20261010_0030` (origin Run). Первый выкат
миграции `20261010_0030` требует остановить все старые
процессы, создающие Run, **до мержа #132 в main**: `api`, `webhook-worker`,
`worker` (включая retry/rerun writers) и все независимые writers вне compose.
`Deploy staging` запускается автоматически после push в `main`
(`.github/workflows/ci-cd.yml`, job `deploy-staging`), поэтому момент мержа нужно
согласовать с техлидом @axyi заранее. Все старые writers должны оставаться
остановленными до завершения `bootstrap`; при успешном выкате затем запускаются
только сервисы нового образа. `depends_on: service_completed_successfully`
управляет запуском новых контейнеров и не останавливает старые writers. Использовать env/compose текущего релиза. Для курсового VPS из `/opt/dmc-268-api-staging` выполнить
`docker compose -p dmc-268-api-staging --env-file .env -f compose.yml -f compose.edge.yml stop api webhook-worker worker`
(для Terraform-хоста использовать его APP_DIR, имя compose-проекта и `compose.ports.yml`),
заглушить `WebhookWorkerDown`, `PublicEndpointDown` и `ReviewQueueWithoutConsumer` ([MONITORING.md §5](MONITORING.md#5-алерты)),
проверить отсутствие других старых writers, затем выполнить выкат с новым образом.
При успешном выкате после `bootstrap` возобновить только сервисы нового образа
обычным `up -d --wait`.

Пока `api` остановлен, `/webhooks/github` не принимает доставки. GitHub не
повторяет неуспешные доставки автоматически ([политика GitHub](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries)).
После успешного выката владелец или manager App должен открыть настройки App:
**GitHub Apps → Edit → Advanced → Recent Deliveries**, выбрать GUID неуспешной
доставки и нажать **Redeliver**. GitHub разрешает повторную доставку только за
последние три дня; более старые доставки этой кнопкой восстановить нельзя
([инструкция GitHub](https://docs.github.com/en/webhooks/testing-and-troubleshooting-webhooks/redelivering-webhooks)).

Если миграция уже завершилась и БД находится на `20261010_0030`, предыдущий образ без
этой ревизии не может восстановить сервисы: его `bootstrap` запускает
`alembic upgrade head` и завершается с unknown revision. `api`, `worker` и
`webhook-worker` зависят от `service_completed_successfully`, поэтому не стартуют.
До [PR #126](https://github.com/larchanka-training/dmc-268-api-t6/pull/126)
rollback мог пересоздать контейнеры этим образом и оставить staging без сервисов.
Теперь `rollback.sh` в ручном и автоматическом откате проверяет граф целевого образа и
ревизию БД до того, как сам меняет конфигурацию и application-контейнеры (§5); образ без
`20261010_0030` отклоняется. Гарантия начинается при входе в `rollback.sh`: ручной edge
workflow до него уже меняет Compose-файлы и edge-прокси. Guard не восстанавливает
сервисы, уже затронутые неуспешным deploy.
Для восстановления после `20261010_0030` нужен исправленный forward release, знающий эту
ревизию. Не обходить admission и не выполнять downgrade ради запуска старого образа.

Независимый старый writer вне этого Compose stack, если он не остановлен, может
после backfill вставить Run с NULL origin. Только новый origin-aware worker
отменяет подходящие нетерминальные Run как `cancelled/installation_unavailable`
при обработке или stale reconciliation без provider calls для этих Run.
Старый worker не имеет origin guard; завершённая история не переписывается.

Ревизия `20261020_0037` (#143) строит частичный индекс `ix_code_index_files_closed` без
`CONCURRENTLY`: `CREATE INDEX` на время миграции блокирует запись в `code_index_files`.
До #143 пробуждения индексатора никто не публиковал, поэтому таблица пуста на всех
окружениях и блокировка длится мгновение.

Откат образа сам по себе не выполняет downgrade схемы. Ручной downgrade до целевой
ревизии откатывает **все ревизии выше целевой** в цепочке Alembic, а не только
миграции последней задачи. Цепочка идёт не по датам в id ревизий (`20261010_0029`
стоит после `20261012_0030`), поэтому состав отката определять по `alembic history`,
а не по именам файлов. Таблица ниже перечисляет ревизии выше `20261007_0028` в порядке
`alembic history` (сверху head): при цели `X` откатываются все строки выше строки `X`.
Это единственный полный перечень потерь downgrade; новая миграция добавляет свою строку
в эту таблицу первой, над текущим head, в том же PR.

Потери при downgrade:

| Ревизия | Что удаляет downgrade | Что даёт повторный upgrade |
|---|---|---|
| `20270102_0083` (#371) | **отказывает**, если в `credit_ledger` есть строки новых видов (`subscription_grant`, `promo`, `run_settlement`, `expiry`, `refund`) или списания `usage_event_id`, разделённые между несколькими грантами; иначе удаляет таблицы `withdrawal_attempts`, `balance_hold_allocations`, `balance_holds`, колонки `run_id`, `grant_id`, `expires_at`, `idempotency_key` из `credit_ledger`, новые CHECK/индексы и пересоздаёт прежний enum `ledger_kind` (`top_up`, `usage_debit`, `adjustment`) | добавляет 5 значений enum `ledger_kind`, колонки и индексы `credit_ledger` и создаёт пустые таблицы `balance_holds`, `balance_hold_allocations`, `withdrawal_attempts` |
| `20261230_0082` (#433 Ч.1) | таблицу `run_linked_issues`: сохранённые снимки связанных GitHub issues для прогонов удаляются | создаёт пустую таблицу `run_linked_issues`; удалённые снимки не восстанавливаются |
| `20261227_0081` (#311) | колонку `rules_simulations.context` с CHECK `ck_rules_simulations_context` и поля `verification` и `requirement_refs` каждого замечания в `findings`: инспектор песочницы теряет вердикт, строки правил и сводку контекста завершённых симуляций, сами замечания остаются. Прежний код новые поля не читает: после отката образа **без** downgrade `GET` симуляции, завершённой новым worker с замечаниями, отвечает 500 | пустая колонка; потерянные поля отдаются как `null` |
| `20261226_0079` (#551) | удаляет `workspaces.data_purged_at`; метки завершённой очистки удалённых воркспейсов теряются | добавляет nullable `workspaces.data_purged_at` (`TIMESTAMPTZ`); ранее потерянные метки не восстанавливаются |
| `20261226_0080` (#311) | колонки `rules_simulations.findings` и `stop_reason` с CHECK `ck_rules_simulations_findings` и `ck_rules_simulations_stop_reason`: замечания завершённых симуляций песочницы теряются, строки со статусами и расход в `usage_events` остаются | пустые колонки; строки `succeeded`, чей результат потерян, становятся `failed` с кодом `internal_error` |
| `20261215_0078` (#311) | **отказывает**, пока в `usage_events` есть расход симуляций песочницы (`rules_simulation_id IS NOT NULL`): журнал расхода только пополняется; после архивации и явного удаления этих строк убирает колонку с FK, CHECK `ck_usage_events_one_source`, индекс `ix_usage_events_rules_simulation_id` и возвращает `usage_events.run_id` NOT NULL. Удалённый расход за текущие сутки перестаёт уменьшать дневной бюджет Workspace | колонка снова NULL у всех строк, расход прогонов цел; удалённый расход симуляций не восстанавливается. Проверка FK и CHECK и обычный `CREATE INDEX` читают всю таблицу и на это время блокируют запись в `usage_events` |
| `20261223_0077` (#375) | удаляет `gitlab_connections.webhook_hook_id` и CHECK `ck_gitlab_connections_webhook_hook_id_positive`; автоматически созданные hooks в GitLab остаются, их нужно удалять вручную | добавляет nullable `webhook_hook_id` (BIGINT > 0); ранее потерянные hook ID не восстанавливаются |
| `20261217_0076` (#463) | **отказывает**, если у какого-либо `Repository` выставлен `review_event = 'approve'` (`COMMENT` / `REQUEST_CHANGES` не затронуты); после сброса на `'comment'` / `'request_changes'` пересоздаёт enum `review_event ('comment', 'request_changes')` с прежним default `'comment'` | добавляет `'approve'` в PG enum `review_event`; данные не теряются |
| `20261215_0075` (#314) | частичный индекс `ix_runs_started_at_rate_limits` на `runs (started_at) WHERE trigger IN ('webhook', 'manual')`; строки `runs` не теряются | индекс создаётся заново обычным `CREATE INDEX`, на время построения блокирует запись в `runs` |
| `20261214_0074` (#627) | возвращает предикат `ix_context_payloads_summary_only_stop` к `NOT (summary ? 'reviewable_lines')`: ключ `summary_only_stop` в строках `context_payloads.summary` не удаляется, данные не теряются | дозаполняет `summary_only_stop: true` у исторических строк стопа без `reviewable_lines` и перестраивает `ix_context_payloads_summary_only_stop` по новому предикату; обычный `CREATE INDEX` на время построения блокирует запись в `context_payloads` |
| `20261213_0073` (#447) | колонку `repositories.skip_title_keywords`: списки слов пропуска теряются | колонка со значением `{}`; списки не восстанавливаются |
| `20261110_0072` (#311) | таблицу `rules_simulations` с индексами `uq_rules_simulations_one_active_per_user`, `ix_rules_simulations_repository_id` и типы `rules_simulation_mode`, `rules_simulation_status`; симуляции песочницы правил (вставленный код и правила, статусы) теряются | пустая таблица; прежние симуляции не восстанавливаются, `GET` по их `id` отвечает `404` |
| `20261128_0071` (#455) | колонку `repositories.pr_description_badge`: включённая вставка бейджа в описание PR снова выключена | колонка со значением `false`; включённый флаг не восстанавливается |
| `20261127_0070` (#614) | колонку `code_change_diffs.unknown_line_counts`: отметка collapsed GitLab-файлов с неизвестными счётчиками строк теряется | колонка появляется снова со значением `false`: прежние строки остаются с `false`, отметка collapsed-файлов прошлых run не восстанавливается |
| `20261117_0069` (#550) | колонки `workspaces.status`, `deleted_at`, `deleted_by` и тип `workspace_status`: удалённые workspace со статусом `deleted` снова станут активными (`status = 'active'`, `deleted_at = NULL`). Стёртые при удалении строки `github_user_workspace_access` и аннулированный баланс в `credit_ledger` не восстанавливаются | создаёт колонки `status` (default `active`), `deleted_at`, `deleted_by`; удалённые ранее workspace остаются активными, их tombstone-статус не восстанавливается |
| `20261114_0068` (#249) | таблицы `auth_agent_tokens` и `auth_agent_device_flows`: все выданные агентские токены и открытые device flow удаляются | создаёт пустые таблицы; прежние токены и открытые подтверждения не восстанавливаются |
| `20261113_0067` (#435) | возвращает предикат `ix_run_actions_postprocess_run_index` к `review.postprocess`: чтение итогов `review.finalize` больше не использует этот частичный индекс; данные не теряются | индекс снова охватывает `review.finalize` и `review.postprocess`; обычный `CREATE INDEX` на время построения блокирует запись в `run_actions` |
| `20261109_0066` (#435) | таблицу `final_review_results`: сохранённый итог анализа и неизменяемый план публикации каждого Run. Строки `runs`, `findings` и диагностические `run_actions` остаются | пустая таблица; утраченные итоги и планы не восстанавливаются |
| `20261109_0065` (#435) | таблицу `review_candidate_checkpoints`: полный принятый ответ модели, подогнанный контекст, кандидаты и сведения о пропусках для каждой попытки Run. В обычной работе cleanup удаляет checkpoints после `RUN_DATA_RETENTION_DAYS` с `finished_at` терминального Run, сохраняя `final_review_results`. Диагностические `run_actions` остаются | пустая таблица; утраченные checkpoints не восстанавливаются |
| `20261109_0064` (#456) | индексы чтения дашборда `ix_findings_published_run_id`, `ix_usage_events_run_totals`, `ix_run_actions_postprocess_run_index`, `ix_context_payloads_summary_only_stop`; данные не теряются | те же индексы строятся заново обычным `CREATE INDEX` и на время построения блокируют запись в эти таблицы |
| `20261106_0061` (#465) | колонку `findings.rule_link`; ссылки GitHub-комментариев на строки `.review/rules.md` теряются | колонка снова NULL, прежние ссылки не восстанавливаются; `review.publish/v1` прогона, ещё не опубликовавшего находки со ссылкой, игнорируется как устаревший: хеш находок теперь считается без ссылки |
| `20261106_0060` (#457) | колонку `runs.data_purged_at` и частичные индексы `ix_runs_data_retention_candidates`, `ix_cached_file_blobs_retention_candidates`; отметка об очистке теряется, а очищенные задачей текст диффов, контексты и тексты блобов downgrade не возвращает | колонка снова NULL: следующий проход заново отмечает уже очищенные прогоны, их данные пусты, ответы API не меняются |
| `20261106_0059` (#454) | колонки `repositories.private`, `private_observed_at`, `full_name_observed_at`, `private_read_failed_at` и индекс `ix_repositories_lower_full_name`; сохранённая видимость теряется | колонки снова NULL и заполняются событиями GitHub и фоновым перечитыванием; пока NULL, публичный бейдж нейтральный |
| `20261104_0058` (#360) | таблицу `bitbucket_raw_checkpoint_blobs`, счётчик `code_index_states.raw_checkpoint_bytes` и его CHECK; сохранённые raw blobs для retry теряются | пустая таблица, счётчик снова 0; удалённые blobs не восстанавливаются |
| `20261103_0057` (#360) | таблицу `bitbucket_published_manifests`: сохранённые полные manifest исходников для sparse push теряются | пустая таблица; прежние manifest не восстанавливаются |
| `20261103_0056` (#360) | **отказывает**, пока есть строки `bitbucket_push_retry_candidates`; после их удаления убирает эту таблицу и индексы retry/due для Bitbucket push | пустая таблица и индексы; удалённые retry candidates не восстанавливаются |
| `20261103_0055` (#360) | таблицу `bitbucket_tree_checkpoint_pages`: подтверждённые страницы pinned tree listing теряются | пустая таблица; страницы не восстанавливаются |
| `20261103_0054` (#360) | колонку `webhook_events.bitbucket_push_after_pr_number` и её CHECK: позиция обработанной страницы push теряется | nullable колонка и CHECK; прежние позиции не восстанавливаются |
| `20261103_0053` (#360) | колонку `repositories.workspace_id`, её FK и два индекса доступных Repository; сохранённая workspace-привязка теряется | колонка и индексы; backfill восстанавливает только привязки, остающиеся в `bitbucket_repository_identities` |
| `20261027_0052` (#333) | колонку `code_index_states.last_error_http_status`; HTTP-статус последней ошибки индекса теряется | колонка снова NULL, прежний статус не восстанавливается |
| `20261027_0051` (#333) | **отказывает**, пока есть status intent; после его явного удаления удаляет `bitbucket_status_publications`, порядок `bitbucket_run_origins.run_order` и UNIQUE для него | пустая таблица status intents и новый порядок run origins; удалённые намерения, применённые состояния и прежний порядок не восстанавливаются |
| `20261026_0050` (#333) | **отказывает**, пока есть publication claim; после его явного удаления удаляет `bitbucket_publication_claims` | пустая таблица; прежние claim/lease не восстанавливаются |
| `20261026_0049` (#333) | **отказывает**, пока есть Bitbucket run origin; после его явного удаления удаляет `bitbucket_run_origins` и составной UNIQUE на `bitbucket_repository_identities` | пустая таблица; закреплённые source/head и credential/binding generations прежних Run не восстанавливаются |
| `20261026_0048` (#333) | **отказывает**, пока есть Bitbucket webhook receipt; после его явного удаления убирает три Bitbucket-колонки и FK из `webhook_events`, возвращает CHECK только для GitHub/GitLab | nullable Bitbucket-колонки и CHECK появляются снова; удалённые receipts и их поколения не восстанавливаются |
| `20261026_0047` (#333) | **отказывает**, пока есть Bitbucket webhook secret; после его явного удаления удаляет `bitbucket_repository_webhook_secrets` | пустая таблица; прежние секреты, поколения и подтверждение webhook не восстанавливаются |
| `20261026_0046` (#333) | **отказывает**, пока есть Bitbucket connection, включая revoked; после её явного удаления удаляет `bitbucket_connections` | пустая таблица; credentials, их поколения и состояние intake не восстанавливаются |
| `20261026_0045` (#333) | **отказывает**, пока есть Bitbucket installation/repository identity или provider installation; после явного удаления зависимых данных удаляет обе identity-таблицы, guard и sequence суррогатных ID | пустые identity-таблицы и sequence с начального значения; прежние UUID-привязки и значения суррогатных ID не восстанавливаются |
| `20261028_0044` (#310) | удаляет `runs.triggered_by` и два индекса `webhook_events` для поиска head PR и after push | значения `triggered_by` и индексы не восстанавливаются до повторного upgrade |
| `20261026_0043` (#213) | переписывает `empty_file → missing_patch` в `code_change_diffs.omission_reason`; CHECK `ck_code_change_diffs_omission_reason` снова не допускает `empty_file`. Подтверждённый marker пустого файла для сохранённых run теряется | CHECK снова допускает `empty_file`, но переписанные строки остаются `missing_patch` и не повышаются заново; повторный upgrade не восстанавливает утраченный proof marker |
| `20261026_0042` (#169) | Сначала берёт `ACCESS EXCLUSIVE` lock на `gitlab_connections` и `webhook_events`; **отказывает** с `RuntimeError("remove GitLab configuration and receipts explicitly before downgrade")`, если есть любая строка `gitlab_connections`, включая revoked, или GitLab receipt в `webhook_events`; при пустой паре downgrade идёт дальше. Отказавшая транзакция откатывается: штамп остаётся на ревизии, с которой команда начиналась, и не оказывается ниже `20261026_0042`. После отдельно согласованного явного удаления connection и GitLab receipt удаляет таблицы `gitlab_connections` и `gitlab_project_bindings`, sequence `gitlab_installation_external_id_seq`, provider/origin колонки receipt и связанные FK/CHECK/guards. GitHub receipts сохраняются | пустые GitLab connection/binding structures; sequence инициализируется по существующим положительным GitLab installation external IDs. Удалённые credentials/config/bindings/receipts не восстанавливаются |
| `20261026_0041` (#169) | только composite UNIQUE `uq_provider_installations_owner` и `uq_repositories_owner`; строки installations/repositories остаются | оба ownership UNIQUE создаются заново; данные не пересоздаются |
| `20261025_0040` (#130 F1) | таблицу `context_manifests` с индексом `ix_context_manifests_run_attempt`: manifests фактически отправленного контекста каждого вызова модели snapshot-пути | пустая таблица; manifests прежних вызовов не восстанавливаются |
| `20261024_0039` (#130 D) | колонки `runs.conventions_prompt_version_id` и `runs.verifier_prompt_version_id` и их FK на `prompt_versions` (`runs_conventions_prompt_version_id_fkey`, `runs_verifier_prompt_version_id_fkey`): закреплённые версии conventions/verifier prompts. Готовые `run_policy_snapshots` и сохранённые в них bindings остаются | обе колонки Run NULL без backfill; удалённые Run prompt pins не восстанавливаются, исторические bindings без готового snapshot остаются неполными; существующие snapshot bindings сохраняются |
| `20261024_0038` (#212) | четыре колонки: `runs.severity_threshold`, `runs.max_comments`, `run_policy_snapshots.severity_threshold`, `run_policy_snapshots.max_comments`, и два CHECK `ck_runs_publication_settings`, `ck_run_policy_snapshots_publication_settings`; закреплённые настройки публикации теряются. Native ENUM `severity_threshold`, принадлежащий Repository, сохраняется | обе пары снова NULL без backfill; Run переходит на исторический live fallback к текущей паре Repository, включая retry. Удалённые pins не восстанавливаются; новые runs/rerun закрепляют текущие значения |
| `20261023_0038` (#144) | колонки `code_index_states.review_full_requested_at` и `review_full_requested_sha` с CHECK `ck_code_index_states_review_full_sha_at`: время и цель последней полной сборки индекса, запрошенной ревью (троттлинг) | обе колонки = NULL; троттлинг забывает последний запрос, и следующее ревью может сразу запросить полную сборку, не дожидаясь окончания 24 ч и даже для той же цели |
| `20261020_0037` (#143) | колонку `code_index_states.wake_requested_at` с CHECK `ck_code_index_states_wake_live` и частичным индексом `ix_code_index_states_wake_requested`, частичный индекс `ix_code_index_files_closed`: висящие запросы пробуждения индексатора | `wake_requested_at` = NULL; запрошенные, но не отправленные пробуждения теряются, пока следующая сверка с HEAD, переустановка или включение RAG не запросят сборку снова |
| `20261019_0036` (#174) | только CHECK `ck_runs_trigger` на `runs.trigger`; строки и значения `trigger` сохраняются | CHECK `ck_runs_trigger` снова ограничивает `runs.trigger` значениями `webhook`, `manual`, `rerun`, `dry_run`; если за время отката в `runs.trigger` попало значение вне этих четырёх, upgrade отклоняется с 23514 и откатывается целиком (`alembic/env.py` выполняет весь `upgrade` одной транзакцией), поэтому БД остаётся на ревизии, с которой upgrade начинался |
| `20261018_0035` (#150) | таблицу `repository_rules_status` с индексом `ix_repository_rules_status_refresh` и её CHECK `ck_repository_rules_status_*`: сохранённые результаты чтения `.review/rules.md` (текст, checksum, маски, диагностика) и висящие запросы перечитывания | пустая таблица; каждый репозиторий отвечает `pending`, пока первый GET статуса правил или `push` в default branch не запросит чтение |
| `20261017_0034` (#142) | колонки `code_index_states.indexed_default_branch`, `exclusions_digest`, `stored_bytes`, `pending_bytes`, четыре CHECK `ck_code_index_states_profile_complete`, `ck_code_index_states_bytes`, `ck_code_index_states_pending_leased`, `ck_code_index_states_failed_code` и индекс `ix_code_index_states_live_lease` | `indexed_default_branch` и `exclusions_digest` = NULL, `stored_bytes` и `pending_bytes` = 0; upgrade обнуляет версии профиля, поэтому следующая сборка каждого индекса полная; пока строки графа сохранились, `stored_bytes` остаётся 0 до следующей публикации, и квоты хранения недосчитывают индекс до пересборки |
| `20261016_0033` (#145) | колонку `repositories.rag_enabled` | колонка со значением `false`; включённый RAG (opt-in) не восстанавливается |
| `20261015_0032` (#141) | таблицы `code_index_imports`, `code_index_edges`, `code_index_symbols`, `code_index_files`, `code_index_states` и ENUM `code_index_status`, `code_index_purge_reason`, `code_index_symbol_kind`, `code_index_edge_kind`, `code_index_import_resolution` | пустые таблицы; индекс графа строится заново с нуля |
| `20261014_0031` (#149) | колонки `repositories.severity_threshold` и `repositories.branch_filter`, ENUM `severity_threshold` | `branch_filter = '{}'` (все ветки), `severity_threshold = 'all'`; пользовательские настройки не восстанавливаются |
| `20261010_0030` (#132) | FK `runs_origin_provider_installation_id_fkey` и колонку `runs.origin_provider_installation_id` (сохранённый origin Run) | backfill может заполнить origin Run (только с `code_change_id`) по текущему FK Repository, а не по историческому: прежние значения удалённой колонки не гарантируются |
| `20261010_0029` (#132) | `repositories.installation_available` (сворачивание в `enabled` — под таблицей), индекс `ix_provider_installations_provider_account`, CHECK `ck_provider_installations_account_positive`, колонки `provider_installations.deleted_at` и `account_external_id`; с потерей `account_external_id` будущая переустановка без account evidence получает чистую цель | `installation_available` создаётся заново как `true` и снова становится `false` только backfill по квитанциям отзыва; свёрнутое `enabled=false` сохраняется; исходное пользовательское предпочтение и удалённая числовая идентичность не восстанавливаются; backfill может снова заполнить `deleted_at` по сохранившейся квитанции полного отзыва, но прежние значения удалённых колонок не гарантируются |
| `20261012_0030` (#136) | conventions с `policy_key IS NOT NULL` (строки удаляются), колонку `repo_conventions.policy_key`; ограничение `uq_repo_conventions_snapshot` возвращается без `policy_key` | колонка `policy_key` и расширенный уникальный ключ создаются заново; удалённые conventions не восстанавливаются |
| `20261011_0029` (#136) | таблицы `run_policy_snapshots` и `run_policy_documents` (policy documents/snapshots) | пустые таблицы; policy documents/snapshots не восстанавливаются |

Откат `20261010_0029` сворачивает доступность в `enabled = enabled AND
installation_available`: `enabled=true` при `installation_available=false` становится
`enabled=false`, недоступный репозиторий после отката не оживает.

Например, ручной downgrade до `20261012_0030` откатывает все строки таблицы выше строки
`20261012_0030`, а не только `20261010_0030` и `20261010_0029`: сейчас это ещё
`20261014_0031`, `20261015_0032`, `20261016_0033`, `20261017_0034`, `20261018_0035`,
`20261019_0036`, `20261020_0037`, `20261023_0038`, `20261024_0038` и
`20261024_0039`, `20261025_0040`, `20261026_0041`, `20261026_0042` и
`20261026_0043`, `20261028_0044`, `20261026_0045`, `20261026_0046`, `20261026_0047`,
`20261026_0048`, `20261026_0049`, `20261026_0050`, `20261027_0051`,
`20261027_0052`, ревизии `20261103_0053`–`20261104_0058` (#477),
`20261106_0059` (#529), `20261106_0060` (#548), `20261106_0061` (#544),
`20261109_0064` (#456), `20261109_0065`–`20261109_0066` и `20261113_0067` (#435),
`20261114_0068` (#249), `20261117_0069` (#550), `20261127_0070` (#614), `20261128_0071` (#455), `20261110_0072` (#311), `20261213_0073` (#447), `20261214_0074` (#627), `20261215_0075` (#314), `20261217_0076` (#463), `20261223_0077` (#375),
`20261215_0078` (#311), `20261226_0080` (#311), `20261226_0079` (#551), `20261227_0081` (#311), `20261230_0082` (#433);
полный актуальный состав — таблица.

Более глубокий downgrade **до `20261007_0028`** дополнительно откатывает
policy/context #136: ревизии `20261012_0030` и `20261011_0029`, их потери перечислены в
двух нижних строках той же таблицы и добавляются к потерям всех строк выше `20261012_0030`.
Восстановление удалённых данных требует проверенного backup, согласованного плана и
образа под восстановленную схему (§5); повторный upgrade не заменяет восстановление БД.

`api` стартует после успешного `bootstrap` и здорового `postgres`. От RabbitMQ и Redis он не зависит: к брокеру API подключается при первой публикации (`LazyAmqpPublisher`), поэтому сбой брокера или кэша не мешает пересозданному `api` стартовать. `up --wait` всё равно ждёт healthcheck каждого сервиса, и падение любого запускает авто-rollback. Секреты приложения приходят в каждый контейнер только через env-файлы его роли: `api.env` → `api`, `app.env` (ключ App) → оба воркера, `worker.env` (LLM и `PORTAL_URL`) → `worker`, `webhook-worker.env` (логин бота) → `webhook-worker`, `gitlab.env` (keyring/origins) → оба workers и operator profile — [SECRETS.md](SECRETS.md) §1, §3.

Воркеры стартуют после успешного `bootstrap` и здоровых `postgres` и `rabbitmq`: `worker` без брокера не объявит топологию очередей, а `webhook-worker` при проекции квитанций создаёт прогоны и публикует их в очередь ревью (#52). От Redis воркеры не зависят: `depends_on: redis` у них нет, `REDIS_URL` приложение считает необязательным (без него токены App кэшируются в памяти процесса, этап контекста работает без кэша), пул подключается при первом обращении, и недоступный Redis читается как промах кэша; staging compose всё равно требует `REDIS_PASSWORD`, чтобы собрать `REDIS_URL`. HTTP-порта у воркеров нет, поэтому HTTP-healthcheck образа у них заменён: процесс раз в 10 с трогает heartbeat-файл (`WORKER_HEARTBEAT_FILE`, `app/common/infrastructure/heartbeat.py`) — `worker` только после подключения консьюмеров (двух ревью и `index.repo`; без GitHub App — только ревью), — а healthcheck считает контейнер больным, если файлу больше 30 с. Воркер, упавший на старте (например, без `GITHUB_APP_BOT_LOGIN` или `RABBITMQ_URL`), или процесс с замороженным циклом событий не становится healthy, `up --wait` падает, и `deploy.sh` откатывает выкат. Heartbeat — отдельная задача того же цикла событий, поэтому зависшую работу он не ловит: застрявшее на одном сообщении ревью или проход `webhook-worker`, который каждый раз падает (например, с битым PEM App: ошибка уходит в лог, проход возвращает 0), оставляют контейнер healthy. Это намеренно: временная недоступность GitHub или БД не должна валить выкат; зависшую работу видно по логам и метрикам очередей, не по healthcheck. Docker не перезапускает контейнер, ставший unhealthy уже после выката: `restart: unless-stopped` срабатывает только при выходе процесса.

**Число реплик `worker` и трейсинг (#308).**

- Как изменить. Реплик `worker` столько, сколько задаёт variable `WORKER_REPLICAS` Environment `staging` или `production`: целое 1..5; без значения — 1; другое значение останавливает выкат до изменений на хосте. Значение вступает в силу со следующего Deploy staging (push или dispatch на `main`) или Deploy prod (по отдельному «да» техлида). В логе выката строки `worker replicas: N` и `tracing: environment=…, export to <адрес>` (или `export off`); `up --wait` ждёт healthcheck каждой реплики. Лидер фонового цикла один (advisory lock PostgreSQL), задания ревью и индекса делят реплики.
- Rollback. Возвращает число предыдущего релиза. Если подъём до N упал (память, долгий старт), уменьшите variable и выкатите заново: автооткат вернёт предыдущее число, но следующий выкат снова возьмёт значение variable.
- Проверка консьюмеров. Панель Grafana «Review queues: in work and consumers» с переменной `environment` (`staging` или `prod`) или `rabbitmq_detailed_queue_consumers{environment=…}`: N на `review.run.fast` и `review.publish`; нуль консьюмеров на этих очередях поднимает алерт ([MONITORING.md](MONITORING.md) §5). У `index.repo` консьюмер есть только при заданных App или keyring.
- Трейсинг. Адрес экспорта и имя окружения (`deployment.environment.name`) тоже задаёт выкат, а не compose-файл: staging берёт `http://tempo:4318` и `staging` по умолчанию, Deploy prod передаёт `prod` и пустой endpoint (экспорт выключен), откат их не меняет ([MONITORING.md](MONITORING.md) §11).

Автооткат (`rollback.sh`) использует Compose-файлы, уже выложенные упавшим run N+1, с образом из `.deploy-state.previous`. Ручной workflow обновляет Compose из своего checkout только в режиме `edge`; в `ports` (Terraform-хост) обновляет только скрипты и сохраняет Compose на хосте. Целевой образ для ручного отката выбирается из `.deploy-state.previous` или задаётся явно. Образ, собранный до heartbeat (до #35, часть 2), файл не трогает, поэтому healthcheck сначала проверяет, есть ли в образе `/srv/app/common/infrastructure/heartbeat.py`: нет — живой процесс считается здоровым (упавший на старте воркер `up --wait` всё равно не пройдёт), есть — строгая проверка возраста файла. Так откат на последний образ до воркеров проходит.

---

## 4. Container Registry

| Параметр | Значение |
|---|---|
| Host | `ghcr.io` |
| Repository | `ghcr.io/<owner>/dmc-268-api-t6` |
| Auth CI | `GITHUB_TOKEN` |
| Auth staging | тот же token, только на время `docker pull`, затем `docker logout` |
| Теги | `:<git-sha>` + `@sha256:…` (deploy), `:staging`, `:staging-previous` |

---

## 5. Rollback

1. **Автоматический.** Deploy или health check не прошли → шаг rollback вызывает `rollback.sh` с `ROLLBACK_MODE=auto` и `DEPLOY_RUN` этого run. Откат выполняется, только если `deploy.sh` этого run дошёл до переключения релиза: тогда скрипт поднимает образ из `.deploy-state.previous` и не записывает упавший образ в previous — повторный откат не вернёт сломанный релиз; на первом выкате без previous release восстанавливается bootstrap nginx (prod — остановка, п. 6). При падении `compose up` rollback вызывается и из `deploy.sh`. Какие отказы запускают откат и какой релиз становится целью — таблица в начале подраздела «Действия при отказе». Данные PostgreSQL не сбрасываются. Тег `:staging` в GHCR не меняется до успешного health check.
2. **Ручной.** Actions → **Rollback staging** → Run workflow, ветка `main` (с другой ветки jobs пропускаются; Environment `staging` тоже ограничен веткой `main`, см. [SECRETS.md](SECRETS.md)).
   - `reason` — обязателен.
   - Пустой `image` выбирает образ из `.deploy-state.previous`; релиз, с которого откатились, становится новым previous (как `:staging` → `:staging-previous`). После завершённого автоотката на образ приложения этот файл уже указывает на работающий релиз: пустой `image` применяет его повторно и печатает `rolled back to …`. При успешном `docker pull :staging` promotion сдвигает `:staging-previous` на тот же релиз; проверки на совпадение digest нет. Для отката дальше назад задайте явный SHA или digest. Если previous отсутствует (в том числе после автоотката первого выката в bootstrap), пустой `image` снова восстанавливает bootstrap, печатает `restored bootstrap container`, а promotion пропускается.
   - Конкретная версия — полный 40-символьный git SHA (→ `ghcr.io/<owner>/dmc-268-api-t6:<sha>`) или полный `ghcr.io/...@sha256:...`. Тег разрешается в immutable digest этого репозитория до admission; `staging-previous` и другие alias могут пройти promotion по сохранённому digest. Образ из другого реестра или репозитория по-прежнему валит promotion allowlist. Для точного выбора релиза предпочтителен явно проверенный digest.
   - На курсовом VPS (режим `edge`) workflow выкладывает `deploy/edge/Caddyfile` из своего checkout и делает `caddy reload`, поэтому до первого обращения к хосту шаг `caddy validate` проверяет этот Caddyfile той же командой, что job `Edge Caddyfile validate`; при ошибке откат падает, не тронув VPS.
3. После отката проверка снаружи: для образа API — `/healthcheck`, для bootstrap — `GET /` с HTTP 200. Workflow синхронизирует `:staging` с фактически запущенным образом; bootstrap пропускает promotion, неожиданная ссылка на образ валит job.
4. Deploy staging, Promote staging tag, Rollback staging и Deploy prod делят группу `staging-deploy`, у каждого `queue: max`: lock держит один job, остальные ждут по очереди (FIFO), новый участник не отменяет ни выполняющийся, ни ожидающий. Если ручной rollback успел пройти между deploy и promotion, promotion видит на VM другой образ и не перезаписывает `:staging` (warning в job).
5. **Очередь push в `main`.** Группа самого run CI/CD (`cicd-CI/CD-refs/heads/main`) — с очередью по умолчанию: следующий push заменяет ещё не начатый run, выкатывается последний merge, а не каждый. Runbook на инцидент:
   1. Заморозить merge в `main` и дождаться конца (или отменить) уже идущих run CI/CD на `main`: deploy, вставший в очередь после rollback, выкатит новый образ поверх него.
   2. Запустить **Rollback staging** (вставшие раньше пройдут первыми).
   3. Снять заморозку после зелёного rollback и внешней проверки.
6. **Prod (§1).** Автооткат — тот же `rollback.sh` в `/opt/dmc-268-api-prod`, compose только `-p dmc-268-api-prod`: staging и edge-прокси не затрагиваются. Без previous release — `NO_PREVIOUS_RELEASE=stop`: project удаляется, затем проверяется, что `ps -aq` пуст, `.deploy-state*` удаляются, bootstrap nginx нет — `api.` снова отдаёт заглушку 503 (§8.2); `.env` и тома остаются.
   - Job Deploy prod ждёт approve ревьюера Environment `production`, и, возможно, уже держит lock `staging-deploy` (GitHub не документирует; не проверено): одобрить или отклонить без промедления, отклонение освобождает lock. Сдвинулся тег `:staging` за время ожидания — Deploy prod отказывает, запустить заново и одобрить снова.
   - Workflow ручного отката prod нет: заморозить merge и дождаться run CI/CD на `main` (п. 5), затем **Rollback staging** на нужный образ (откатит и staging) и **Deploy prod**. Ревизию БД prod при этом никто не сверяет: образ, который её не знает, упадёт на `alembic upgrade head` и откатится; саму БД — вручную («При отказе admission», п. 3).
   - Гонка первого старта RabbitMQ (#257) может уронить первый выкат в остановку (503): запустить **Deploy prod** ещё раз — `.env` и тома целы; лог брокера — в #257.
   - Итог — раздел `Result` job summary (нет его — «Prepare host» не прошёл); выкатываемый digest — в строках «`:staging` at dispatch», «`:staging` at job start» и «`:staging` unchanged since dispatch» над ним. `FAIL`, `check failed` и `CHANGED` откат не запускают: после `deployed` prod продолжает работать — проверить вручную. Отмена run (вручную или по timeout job) во время Deploy image или Health check тоже без отката, как у staging: `cancelled during the deploy…` — проверить релиз на хосте (`.env` мог уже указывать новый образ, `.deploy-state` — старый), затем повторить Deploy prod или откатить через Rollback staging → Deploy prod.

| `Result` | Значения | Красный / warning |
|---|---|---|
| `Outcome` | `deployed`, `rolled back…`, `stopped: …` (503), `deploy failed before the release switch…`, `cancelled during the deploy…`, `not deployed`, `rollback failed` | всё, кроме `deployed`; `cancelled…` — run отменён, warning |
| `Prod release now` | `<image>`, `none (the prod stack is down)` (остановка, 503), `unknown (the host could not be read)` | — |
| `Staging containers` | `unchanged: the same N container IDs…` (в конце «Prepare host», после `provision.sh`, и после выката/отката), `CHANGED (AC3)`, `not compared` | `CHANGED` / `not compared` |
| `Storage isolation` | `check-isolation.sh` (read-only, после успешного health check): `pass` + таблица, `FAIL`, `check failed (exit N)`, `not checked (exit 2)` — хранилище не запущено или docker-запрос упал, `not checked (no report)`, `not run` | `FAIL`, `check failed` / `not checked` |

### Допуск по ревизии БД

Ручной и оба автоматических пути используют один `rollback.sh`. После pull выбранного образа
скрипт разрешает локальный immutable image ID и release ref, затем передаёт хостовый
`check-rollback-revision.py` через stdin в Python **этого image ID**.
Временный `bootstrap` запускается с `run --rm --no-deps -T`: он только читает граф из
`/srv/alembic.ini` и текущую ревизию PostgreSQL, не запускает миграции, сид или зависимости.
Соединение read-only; connect, statement и lock ограничены пятью секундами, idle transaction —
десятью. Отдельный временный Compose-конфиг подключается к существующей сети проекта и не
требует создания отсутствующих env-файлов ролей. CI/CD доставляет checker вместе со скриптом;
ручной workflow обновляет их перед запуском и на `edge`, и на Terraform/`ports`.

После единственного pull строгий `.Id` фиксирует проверяемый артефакт. Для registry-тега
release ref выбирается только из валидных `.RepoDigests` того же полного repository (порт
registry сохраняется); отсутствующая, неоднозначная или не совпадающая по `.Id` запись означает
безопасный отказ. Явный `repo@sha256:...` сохраняется точно, включая допустимый tag@digest;
локальный `sha256:<image-id>` — только seam verifier после pull boundary: обычный Docker
не pull-ит такой ref, а wrapper проверяет уже собранный ID. Короткие Docker aliases
repository не нормализуются: без полного repository и подтверждённого digest допуска нет.
Schema probe, GitLab preflight и все четыре app roles (`api`, `worker`, `webhook-worker`, `bootstrap`) получают один
image ID через явный `IMAGE` override; deploy и rollback up используют `--pull missing`. Поэтому перемещение
remote/local тега между probe и up не меняет проверенный образ. `.env` и `current_image` содержат
immutable release ref, по которому ручной workflow делает promotion. Pinned store images могут
скачиваться, если отсутствуют локально. App ID уже есть после
проверенного pull и не переопределяется; pull policy обычного deploy не меняется.

Допуск требует ровно одну записанную ревизию БД и одну голову целевого графа. Ревизия должна
быть известна образу и совпадать с головой либо быть её предком. Известный предок после допуска
может быть продвинут обычным bootstrap целевого образа. Отсутствующая/пустая version table,
неизвестная или не связанная с головой ревизия, несколько голов, повреждённый граф и ошибки
чтения отклоняются. Отсутствующий checker, необходимые Python/Alembic/SQLAlchemy/psycopg в
историческом образе, ошибка pull, сети или БД тоже означают отказ; обхода проверки нет.

При отказе скрипт возвращает ненулевой код и контролируемую причину **до** перезаписи `.env`,
создания env-файлов ролей, пересоздания сервисов и записи текущего/предыдущего состояния.
Работающий стек и файлы сохраняются на момент входа в rollback. Не печатается `rolled back`,
ручные read-image/health/promotion не продолжаются. При автоматическом откате исходный deploy
остаётся красным, ошибка rollback видна отдельно, `:staging` не продвигается. Уже неудавшийся
forward deploy мог применить миграцию или заменить контейнеры **до** вызова rollback: отказ
не отменяет эти предыдущие изменения. Гарантия начинается при входе в `rollback.sh`: ручной
edge workflow до него уже мог выложить Compose-файлы и скрипты, подготовить host и изменить
edge-прокси; bundle секретов этот workflow не отправляет.
Отказ не восстанавливает эти workflow-изменения.

Граф — необходимое условие допуска, а не доказательство совместимости приложения, схемы,
данных или секретов. Автоматического downgrade нет. Lock `staging-deploy` сериализует обычные
workflow; оператор должен отдельно исключить параллельные ручные миграции между probe и up.
Checker печатает ровно один контролируемый verdict в stdout; stderr Compose и driver
отбрасывается. Нулевой код с точным compatible verdict допускает rollback; любой другой
вывод или код безопасно отклоняется без печати сырых сообщений.

Нижняя граница F1. Seed промптов любого образа оставляет активной старшую версию из БД,
поэтому откат после F2 не снимает активность `review.system:v4` (с #350 — v5, с #498 — v7, с #318 — v8, с #498 Ч.4 — v10). Образ
старше F1 (#328) не знает snapshot-пути и провёл бы runs с закреплённым v4 или v5 по
legacy-пути с валидатором v1. Допуск по ревизии отклоняет такой образ, пока БД на
`20261025_0040` или выше: эту ревизию образ не знает.

Нижняя граница #498 Ч.2. Образ старше неё не знает `review.system` v7 и так же провёл бы runs
с закреплённым v7 по legacy-пути с валидатором v1. Допуск по ревизии такой откат не
отклоняет: миграции у #498 Ч.2 нет.

Нижняя граница #318. Образ старше неё не знает `review.system` v8 и так же провёл бы runs
с закреплённым v8 по legacy-пути с валидатором v1. Допуск по ревизии такой откат не
отклоняет: миграции у #318 нет.

Нижняя граница #498 Ч.4. Образ старше неё не знает `review.system` v10 и провёл бы runs с
закреплённым v10 по legacy-пути с валидатором v1. Допуск по ревизии такой откат не
отклоняет: миграции у Ч.4 нет. Форма кэша фактов AST в Redis меняется с `f2` на `f3`: образ
Ч.4 не читает записи прежней формы, поэтому после выката кэш фактов (TTL 7 суток)
наполняется заново.

После успешного `up --wait` скрипт сразу сохраняет current/previous по manual/auto правилам,
затем получает только имена env из работающих `api`, `worker` и
`webhook-worker` в отсортированных JSON-списках ([SECRETS.md](SECRETS.md#5-логи-ci)). `rollback completion failed` означает
ошибку диагностики после healthy up: identity работающего релиза уже записана, job остаётся
красным и promotion не продолжается. Следующий deploy берёт truthful current release.
Проверьте фактические образы и здоровье сервисов, устраните причину exec/диагностики и выполните
отдельный [рецепт диагностики SECRETS §5](SECRETS.md#5-логи-ci) на том же host/project с его
Compose-файлами и env-file. Для этого восстановления **не перезапускайте `rollback.yml` или
`rollback.sh`**: manual rollback уже сохранил уходящий релиз в previous, и повтор без явной
цели переключит стек обратно. Отдельная диагностика не возобновляет workflow или promotion.
Это отличается от отказа preflight, который оставляет стек нетронутым.

На первом выкате без previous release остаётся отдельный путь восстановления bootstrap nginx:
у него нет целевого приложения, графа и воркеров, поэтому admission и env-диагностика не нужны.
Этот путь останавливает проект и удаляет release metadata по прежним правилам.

### Действия при отказе

Автоматический откат зависит от того, где остановился выкат. `deploy.sh` пишет в `APP_DIR`
маркер `.deploy-switch` (`run=<DEPLOY_RUN>`, `image=<образ>`) прямо перед перезаписью `.env`
под новый образ — это переключение релиза. Шаги Deploy и rollback получают один `DEPLOY_RUN`
(`<run_id>-<run_attempt>`); нет маркера или его `run=` другой (старый run, другая попытка) —
значит, этот run хост не переключал. Маркер не удаляется.

| Где остановился выкат | Шаг rollback в CI | Цель и состояние хоста |
|---|---|---|
| «Bundle application secrets» / «Validate application bundle and GitLab configuration», включая неизвестное имя, кавычку или trailing backslash в значении, до первого upload/SSH | Не запускается: Deploy ещё не выполнялся | Live хост не затронут; исправить source config и повторить reviewed workflow |
| Шаг workflow до Deploy: «Upload deploy files», «Upload edge proxy files», «Prepare host», «Wait for the edge certificate» | Не запускается: его `if:` смотрит только на Deploy и Health check | Отката нет, работает прежний релиз. Уже выложенные Compose-файлы и скрипты, изменения `provision.sh` и edge-прокси (`caddy reload`) не возвращаются |
| `deploy.sh` до переключения: аргументы, `DEPLOY_MODE`/`EDGE_ALIAS`, пароли хранилищ, candidate bundle, `docker login`, pull, identity/GitLab admission | Печатает `release unchanged: ...` и завершается с кодом 0 до чтения `.env`, проверки `DEPLOY_MODE` и вызовов docker | Отката нет: контейнеры, role-file bytes/permissions, `.env`, `.deploy-state`, `.previous` и switch marker остаются прежними; временные файлы/registry auth удалены |
| `deploy.sh` после переключения: запись `.env`, снятие bootstrap nginx | Откатывает | `.deploy-state.previous` — релиз, работавший до этого выката; `.env` переписывается под него |
| `deploy.sh`, `compose up` | `deploy.sh` откатывает сам, шаг CI повторяет откат идемпотентно | `.deploy-state.previous` |
| Health check | Откатывает | `.deploy-state.previous` |
| Первый выкат (нет `.deploy-state`): отказ после переключения или health check | Откатывает | bootstrap nginx; prod — остановка (§5, п. 6) |

Job остаётся красным, `:staging` не продвигается. Шаг rollback сохраняет свой вывод
(`capture_stdout`): если Deploy упал, откат завершился успешно и в выводе есть
`release unchanged: deploy run`, шаг «Fail the pipeline after rollback» печатает
`staging deploy failed before the release switch; the running release was left unchanged`; при
других отказах Deploy — `staging deploy failed; rollback was triggered`, при отказе Health check —
`staging health check failed; rollback was triggered`. Если упал сам откат, шаг ещё пишет
`rollback failed` в stderr. Ручной rollback (`ROLLBACK_MODE=manual`, значение по
умолчанию) маркер не проверяет; автоматический без `DEPLOY_RUN` (вызов `rollback.sh` на хосте,
`scripts/verify_rollback.py`) тоже работает как раньше: цель — `.deploy-state.previous` или
bootstrap nginx, где бы ни остановился выкат.

При отказе admission:

1. Сохранить контролируемую причину и остановить новые выкаты/ручные миграции на время разбора.
   Проверить фактические image refs, здоровье сервисов и текущую ревизию без вывода env/config.
2. При ошибке checker/pull/сети/доступа БД восстановить доставку или доступ и повторить проверку.
   При несовместимой ревизии выбрать проверенный образ, содержащий текущую ревизию и подходящий
   граф, либо выпустить корректирующий forward release под текущую схему. Не обходить guard.
3. Если нужен возврат самой БД, согласовать окно обслуживания и остановку пишущих процессов,
   сделать резервную копию текущей БД и проверить восстановление выбранного backup на отдельной
   БД. Согласовать допустимую потерю данных, образ под восстановленную схему и способ переключения;
   восстановить вручную по этому плану, затем проверить ревизию, данные, API и оба воркера.
   Не править `alembic_version` и не запускать downgrade вслепую ради прохождения admission.

На VM:

```bash
read -rs GHCR_TOKEN && export GHCR_TOKEN GHCR_USER=<github-user>   # PAT с read:packages, не попадает в history
/opt/dmc-268-api/rollback.sh
/opt/dmc-268-api/rollback.sh ghcr.io/<owner>/dmc-268-api-t6@sha256:<digest>
# курсовой VPS: APP_DIR обязателен, иначе скрипт возьмёт /opt/dmc-268-api
APP_DIR=/opt/dmc-268-api-staging /opt/dmc-268-api-staging/rollback.sh
```

Пакет в GHCR приватный: без `GHCR_TOKEN` `docker pull` на VM упадёт. Скрипт логинится только на время pull и делает `docker logout` при выходе.

### Изолированная проверка двумя образами

Opt-in verifier использует отдельные PostgreSQL/RabbitMQ volumes, уникальный Compose project,
внутреннюю сеть без исходящего доступа и без публикации портов. Он запускает реальные
`deploy.sh`/`rollback.sh` с синтетическими App credentials и PEM, не отправляет вебхуки и не
вызывает GitHub/LLM.

Compose `up` из `deploy.sh` verifier запускает с `--pull never` (см. ниже), поэтому закреплённые
по digest образы postgres, rabbitmq и redis из `deploy/compose/staging.yml` должны уже лежать в
локальном кеше Docker, иначе первый deploy A упадёт. `docker compose pull` здесь не подходит:
без `IMAGE`, паролей хранилищ и env-файлов ролей файл не рендерится, поэтому refs берутся из
файла напрямую. Затем соберите A из проверяемого checkout и зафиксируйте его immutable ID:

```bash
grep -oE '(postgres|rabbitmq|redis):[^ ]+@sha256:[0-9a-f]{64}' deploy/compose/staging.yml \
  | xargs -n1 docker pull
docker build -t dmc268-rollback110-prepared:a .
rollback_a_id="$(docker image inspect --format '{{.Id}}' dmc268-rollback110-prepared:a)"
uv run python scripts/verify_rollback.py \
  --image-a dmc268-rollback110-prepared:a --expect-image-a "$rollback_a_id" \
  --report "$(mktemp -d)/report.json"
```

Путь отчёта должен быть новым. Verifier создаёт B только с fixture-миграцией N, дочерней к
единственной валидной голове A=M, полученной из реального image graph; parent fixture
генерируется из M, revision N выбирается без коллизии. Production Alembic не меняется. Совместимый B-at-M — контролируемая подготовка,
в которой заменяются только app services и пропускается bootstrap B. Затем обычный deploy B
применяет N: ручной и auto rollback на A должны отказать с неизменными контейнерами, файлами,
ревизией и sentinel. Отдельная пустая сеть проверяет недоступную БД без остановки основного
PostgreSQL. Проверяются literal HTTP 200 `{"status":"ok"}`, heartbeat обоих воркеров и отсутствие
значений/строк PEM в выводе. Cleanup удаляет только ресурсы этого запуска и B; A сохраняется.
Auto rollback verifier вызывает без `DEPLOY_RUN`, то есть проверяет legacy-путь без маркера
`.deploy-switch` («Действия при отказе»).

Для локальных A/B wrapper заменяет только их pull после проверки ID и добавляет `--pull never`
к реальному Compose up, если флаг ещё не задан; rollback сохраняет production `--pull missing`.
Это verifier-only замена pull boundary: registry delivery и разрешение registry-тегов
не входят в live proof.
Регрессионная модель отдельно проверяет перемещение registry-тега и matching RepoDigest;
живой verifier использует настоящие local image IDs. На машине, где Compose plugin
установлен только в пользовательском Docker config, тот же plugin доступен через symlink в
приватном config, без копирования credentials. Реальные шесть acceptance cases, полные ID,
ревизии, снимки контейнеров, хеши файлов и cleanup от 2026-10-12:
[отчёт и ограничения](https://github.com/larchanka-training/dmc-268-api-t6/blob/f1c1b9587f4edaecf784eefd5a0aed79488ec7fa/docs/plans/110-verification.md), [redacted JSON](https://github.com/larchanka-training/dmc-268-api-t6/blob/f1c1b9587f4edaecf784eefd5a0aed79488ec7fa/docs/plans/110-verification.json).
Повторная проверка 2026-10-16 (PR #160: verifier ждёт `REDIS_URL` у worker):
[отчёт](https://github.com/larchanka-training/dmc-268-api-t6/blob/f1c1b9587f4edaecf784eefd5a0aed79488ec7fa/docs/plans/110-verifier-verification.md), [метаданные проверки](https://github.com/larchanka-training/dmc-268-api-t6/blob/f1c1b9587f4edaecf784eefd5a0aed79488ec7fa/docs/plans/110-verifier-verification.json).

---

## 6. Secrets и permissions

Перечень, хранение, доставка на VM и запрет утечек в git/логи — [SECRETS.md](SECRETS.md).

Кратко: курсовой VPS — organization variable `VPS_DMC268_IP_T6` и secrets `VPS_DMC268_U` / `VPS_DMC268_P`, плюс repository variables `STAGING_SSH_FINGERPRINT` и `APP_DOMAIN`. Terraform-хост — Environment `staging`: secret `STAGING_SSH_KEY`, variables хоста, SSH-порта и пользователя. `POSTGRES_PASSWORD` необязателен; пароли PostgreSQL, RabbitMQ и Redis генерируются на хосте. Секреты приложения (GitHub App, авторизация) — в Environment `staging`, в контейнеры их доставляет `deploy-staging` ([SECRETS.md](SECRETS.md) §1, §3). GitLab keyring — secret `GITLAB_CREDENTIAL_KEYS`; variables `GITLAB_ACTIVE_KEY_ID`, `GITLAB_ALLOWED_ORIGINS`, `GITLAB_PRIVATE_ORIGINS` и `GITLAB_WEBHOOK_INTAKE_ENABLED` идут тем же шагом «Bundle application secrets». Deploy prod — доступ к VPS, `APP_DOMAIN`, `GITHUB_TOKEN` и секреты приложения из Environment `production` (те же имена, что у staging; тот же шаг **Bundle application secrets** и предпроверка бандла до первого шага на хосте). До обращения к хосту шаг **Refuse missing production secrets** отказывает, если не задан любой из `GH_APP_ID`, `GH_APP_PRIVATE_KEY`, `GH_WEBHOOK_SECRET`, `GH_CLIENT_ID`, `GH_CLIENT_SECRET`, `AUTH_JWT_PRIVATE_KEY`, `AUTH_JWT_PUBLIC_KEY` или variable `GH_APP_BOT_LOGIN`; бандл уходит на хост только шагом Deploy image. `POSTGRES_*` в `production` не задаётся: пароли хранилищ prod генерирует хост ([SECRETS.md](SECRETS.md) §1). LLM-конфигурация `worker` — organization secret `AI_DMC268_T6` → `LLM_API_KEYS`, organization variable `AI_DMC268_URL` → `LLM_BASE_URL`, repository variables `LLM_MODEL`, `LLM_FALLBACK_MODEL` и необязательная пара верификатора `LLM_VERIFIER_MODEL`, `LLM_VERIFIER_FALLBACK_MODEL` (одноимённая variable Environment `staging` их перекрывает; незаданная в `worker.env` не попадает). `HCLOUD_TOKEN` в Actions нет.

SSH на Terraform-хосте: нестандартный порт (`ssh_port`, по умолчанию `22022`), только ключи, fail2ban. На курсовом VPS — порт 22 и пароль; sshd и firewall общего VPS не меняем. Порт открыт миру намеренно — у GitHub-hosted runners нет стабильных egress IP ([INFRASTRUCTURE.md](INFRASTRUCTURE.md#41-ssh-доступ)). Все шаги `appleboy/*` берут хост, порт и способ входа из шага **Resolve staging target** (Deploy prod — **Resolve prod target**): ключ уходит только на Terraform-хост, пароль — только на VPS. Deploy, promotion, rollback и Deploy prod падают на этом шаге, если цель задана не полностью или `STAGING_SSH_FINGERPRINT` не в формате `SHA256:…` (с пустым fingerprint appleboy принимает любой host key).

---

## 7. Локальные команды CI

```bash
docker run --rm -v "$PWD:/src:ro" ghcr.io/gitleaks/gitleaks:v8.28.0 \
  detect --source /src --config /src/.gitleaks.toml --no-banner --redact --exit-code 1

terraform fmt -check -diff -recursive terraform/
for stack in terraform/api-staging terraform/ui-staging; do
  terraform -chdir="${stack}" init -backend=false -input=false -lockfile=readonly
  terraform -chdir="${stack}" validate
done
tflint --init && tflint --recursive
checkov --config-file .checkov.yaml -d .

uv sync --locked --all-groups
uv run ruff check .
uv run ruff format --check .
uv run mypy .
uv run pytest
scripts/skylos_quality.sh origin/main
scripts/validate_monitoring.sh

docker build -t dmc-268-api:local .
trivy image --severity CRITICAL,HIGH --exit-code 1 dmc-268-api:local
```

Проверка Gitleaks на контролируемом секрете (вне git): временно добавьте строку `password = "gitleaks-test-secret-do-not-commit"` в любой файл, запустите команду выше — scan должен завершиться с exit code 1.

---

## 8. Курсовой VPS и edge-прокси

### 8.1. Две цели

Шаг **Resolve staging target** выбирает цель в `deploy-staging`, `promote-staging` и Rollback; prod (Deploy prod) — всегда курсовой VPS:

| | Курсовой VPS | Terraform / Hetzner | Prod |
|---|---|---|---|
| Когда | `STAGING_HOST` пуст | задан `STAGING_HOST` | вручную (Deploy prod); при `STAGING_HOST` на уровне репозитория/организации — отказ |
| SSH | `VPS_DMC268_IP_T6`:22, `VPS_DMC268_U` + пароль `VPS_DMC268_P` | `STAGING_HOST`:`STAGING_SSH_PORT` (22022), `STAGING_SSH_USER` + ключ `STAGING_SSH_KEY` | как у курсового VPS |
| Host key | repository variable `STAGING_SSH_FINGERPRINT` | тот же variable (значение на уровне environment перекрывает repository) | как у курсового VPS |
| `APP_DIR` / compose project | `/opt/dmc-268-api-staging` / `dmc-268-api-staging` | `/opt/dmc-268-api` / `dmc-268-api` | `/opt/dmc-268-api-prod` / `dmc-268-api-prod` |
| Публикация API | без host-порта: сеть `dmc268-edge`, alias `api-staging` (`compose.edge.yml`) | host-порт 80 (`compose.ports.yml`), без edge | alias `api-prod` в `dmc268-edge` |
| URL | `https://staging-api.<APP_DOMAIN>` (нужен `APP_DOMAIN`) | `http://<STAGING_HOST>` | `https://api.<APP_DOMAIN>` |
| Docker | ставит CI (`provision.sh`, пакеты Debian) | из cloud-init, `provision.sh` ничего не делает | как у курсового VPS |

Режим (`DEPLOY_MODE=edge|ports`), alias и `NO_PREVIOUS_RELEASE` (prod: `stop`, §5, п. 6) сохраняются в `<APP_DIR>/.env`; ручной `rollback.sh` на хосте читает их оттуда.

При переключении цели (задать или очистить `STAGING_HOST`) обновите `STAGING_SSH_FINGERPRINT` под новый хост: при несовпадении host key все SSH-шаги падают, выката на чужой хост не будет. Prod предполагает staging на курсовом VPS (прокси выкатывает staging). Deploy prod (Environment `production`) видит `STAGING_HOST` только на уровне Environment `production`, репозитория или организации, не Environment `staging`: перенос staging на Terraform-хост его не остановит, но цель prod — всегда `VPS_DMC268_IP_T6`.

### 8.2. Edge-прокси

Caddy (compose project `dmc-268-edge`, `/opt/dmc-268-edge`) принимает 80/443 на VPS, выпускает сертификаты Let's Encrypt и перенаправляет HTTP на HTTPS. Сертификаты лежат в томе `caddy_data` и переживают перевыкат.

- **Владелец — репозиторий API.** Каждый выкат staging API на VPS (и Rollback staging) обновляет прокси: `up -d --wait`, затем `caddy reload`; Deploy prod прокси не выкатывает (только создаёт сеть `dmc268-edge`, если её нет). Репозиторий UI и другие сервисы прокси **не выкатывают** и `deploy/edge/` не копируют.
- Изменение маршрутов — PR в `deploy/edge/Caddyfile` этого репозитория. Перед PR проверить конфигурацию тем же образом, что на VPS: `docker run --rm -e APP_DOMAIN=example.test -v "$PWD/deploy/edge:/etc/caddy:ro" <образ caddy из deploy/edge/compose.yml> caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile`. Ту же проверку на каждом PR и push в `main` выполняет job `Edge Caddyfile validate` (§1).
- Перед выкатом приложения (и перед Rollback) job до 180 с ждёт успешного TLS-рукопожатия с `https://staging-api.<APP_DOMAIN>/` (Deploy prod — `https://api.<APP_DOMAIN>/`; любой HTTP-статус, 502 тоже). Ожидание идёт после выкладки файлов, `provision.sh` и (кроме Deploy prod) `caddy reload`. Без сертификата job падает до изменений приложения (`deploy.sh`/`rollback.sh`), поэтому медленный первый выпуск в Let's Encrypt не запускает авто-rollback.

| Hostname (`APP_DOMAIN` = `dmc268-t6.axyi.ru`) | Upstream в `dmc268-edge` | Статус |
|---|---|---|
| `staging-api.<APP_DOMAIN>` | `api-staging:8000` | выкатывается этим репозиторием |
| `status.<APP_DOMAIN>`, `staging-status.<APP_DOMAIN>` | `status-staging:8080` | публичная страница статуса стека мониторинга (только `GET`/`HEAD` на `/`, остальное 404), выкатывает job `Deploy monitoring` ([MONITORING.md](MONITORING.md)); до него маршрут отвечает 502 |
| `grafana.<APP_DOMAIN>` | `grafana-staging:3000` | Grafana стека мониторинга, выкатывает job `Deploy monitoring` ([MONITORING.md](MONITORING.md)); `prometheus.*` и `victoria-metrics.*` — A-записи без сайта |
| `api.<APP_DOMAIN>` | `api-prod:8000` | выкатывает Deploy prod (§1); prod не запущен → заглушка 503 |
| `staging-ui.<APP_DOMAIN>` | `/api/*` → `api-staging:8000`, остальное → `ui-staging:8080` | UI выкатывает репозиторий UI; `/api/*` — этот |
| `ui.<APP_DOMAIN>` | `/api/*` → `api-prod:8000`, остальное → `ui-prod:8080` | UI — репозиторий UI, `/api/*` — Deploy prod; без upstream → заглушка 503 |
| `staging-webhook.<APP_DOMAIN>` | `webhook-staging:8000` | зарезервирован, сервиса нет → заглушка 503 |
| `webhook.<APP_DOMAIN>` | `webhook-prod:8000` | зарезервирован, сервиса нет → заглушка 503 |
| `staging.<APP_DOMAIN>`, `staging-www.<APP_DOMAIN>` | `/docs`, `/docs/*` → `docs-staging:8080`, остальное → `landing-staging:8080` | публичный лендинг (larchanka-training/dmc-268-ui-t6#91) и пользовательская документация (larchanka-training/dmc-268-ui-t6#173), обоих выкатывает репозиторий UI; до первого выката → заглушка 503 |
| `<APP_DOMAIN>`, `www.<APP_DOMAIN>` | `/docs`, `/docs/*` → `docs-staging:8080`, остальное → `landing-staging:8080` | пока prod-выката лендинга и документации нет — те же staging-лендинг и документация; с prod-выкатом переедут на `landing-prod:8080` и `docs-prod:8080` |

Один origin (решение по #20): на хосте UI — и `staging-ui`, и prod `ui` — `/api/*`, включая `/api/auth/*` и SSE `/api/stream`, идёт в `api`. UI и API живут на одном origin — CORS не нужен, cookie refresh с `Path=/api/auth` доходит до API. Caddy сразу отдаёт клиенту ответы `text/event-stream`. Хост `staging-api.<APP_DOMAIN>` остаётся для healthcheck и вебхуков GitHub.

Документация на хосте лендинга (larchanka-training/dmc-268-ui-t6#173). Сайт документации собран с `basePath: '/docs'`, поэтому путь уходит в `docs-staging` без изменений (`handle`, не `handle_path`). Матчер `path` в Caddy регистр не учитывает: `/docs` и `/docs/*` в любом регистре уходят в docs (`/DOCS/quickstart` получает там 404 от nginx), `/docsx` и прочие пути идут в лендинг. Маршрут можно выкатить раньше контейнера `docs-staging`: Caddy стартует и с несуществующим upstream (имя резолвится при запросе, а не при загрузке конфигурации), `/docs*` отвечает заглушкой 503 из `not_deployed`, лендинг работает. Порядок выката: сначала этот маршрут на staging, потом выкат документации из репозитория UI, иначе её healthcheck через edge падает и выкат откатывается.

Контракт для сервиса за прокси: подключиться к внешней docker-сети `dmc268-edge` с alias `<service>-<env>` и слушать порт из таблицы; host-порты на VPS не публиковать (80/443 заняты прокси). Пока upstream не запущен, `staging-api` и `staging-ui` отвечают 502, маршруты с заглушкой — 503, остальные работают. Webhook в MVP — отдельный сервис; роль API gateway выполняет этот прокси. При запущенном prod голое имя сервиса `api` в `dmc268-edge` резолвится в оба стека — обращаться только по `api-staging` / `api-prod`.

Заглушка (решение по larchanka-training/dmc-268-ui-t6#66). Хосты без выкаченного сервиса — prod (`api.` — пока prod API не запущен), отдельный webhook-сервис и хосты лендинга (маршруты заведены раньше первого выката лендинга из репозитория UI) — подключают сниппет `not_deployed`: когда Caddy не может достучаться до upstream (ошибка прокси 502), он отвечает `503` с коротким текстом. Ответ работающего upstream, включая его собственные 5xx, проходит без изменений. Маршруты уже финальные: первый prod-выкат подключает контейнеры к `dmc268-edge` с alias из таблицы, правка Caddyfile не нужна; исключение — `<APP_DOMAIN>` и `www`, которые с prod-выкатом лендинга и документации переводятся на `landing-prod` и `docs-prod`. Заглушка отвечает всякий раз, когда upstream недоступен, — и до выката, и после него при падении или рестарте сервиса, — поэтому текст нейтральный и на staging не ссылается. Редирект prod-хостов на staging отвергнут: клиент API или вебхук по prod-адресу молча работал бы с данными staging, а постоянный редирект браузеры кэшируют. Единственное исключение — `<APP_DOMAIN>` и `www`, которые проксируют на `landing-staging:8080` и (`/docs*`) на `docs-staging:8080`: оба сайта статические, без `/api/*`-бэкенда и без данных, поэтому довод про данные staging к ним не относится; кнопки лендинга (через `APP_URL`) и ссылки документации ведут на `staging-ui`. `/docs/api/search` — статический файл, который отдаёт nginx контейнера docs, а не API. Исключение временное, до `landing-prod` и `docs-prod`, и не распространяется на `api`, `ui` и `webhook`; в `tests/test_env_parity.py` оно записано явно (`UPSTREAMS`). Маршруты `staging-api` и `staging-ui` заглушку не подключают: 502 на них — сигнал о сломанном выкате. Хосты лендинга заглушку оставляют и после выката: падение лендинга ловит `landing-healthcheck.sh` из репозитория UI, он проверяет `/health` через edge, а падение документации — `docs-healthcheck.sh` оттуда же (larchanka-training/dmc-268-ui-t6#190), он проверяет `/docs/health` через edge; 503 валит оба.

Лог ошибок прокси. Как только у любого сайта есть `handle_errors`, Caddy пишет ошибки прокси на уровне debug для всех сайтов сервера, и причина 502 (`no such host`, `connection refused`) из лога пропадает. Глобальный лог `proxy_errors` в начале Caddyfile включает `http.log.error` на уровне DEBUG и возвращает эти строки в `docker logs` edge-прокси.

Метрики запросов. Глобальная опция `metrics { per_host }` считает запросы, коды и время ответа по каждому хосту; отдельный сайт `http://:9180` отдаёт их Prometheus стека мониторинга по пути `/metrics`. Порт 9180 открыт только в сети `dmc268-edge`: `ports:` в `deploy/edge/compose.yml` его не публикует, admin API Caddy остаётся на localhost ([MONITORING.md](MONITORING.md)).

`staging-webhook` (то же решение). Хост остаётся зарезервированным под отдельный сервис приёма вебхуков и до его появления отвечает заглушкой 503. GitHub App шлёт вебхуки на `https://staging-api.<APP_DOMAIN>/webhooks/github`, их принимает API. Маршрут с этого хоста на API не заведён намеренно: вторая публичная точка входа для того же эндпоинта не нужна, а 503 в журнале доставок GitHub сразу показывает ошибочно настроенный URL.

HSTS: `max-age=31536000` без `includeSubDomains` и `preload`. ACME email не задан.

## 9. Бот ревью (#601)

Сервис описан в [INFRASTRUCTURE.md](INFRASTRUCTURE.md#9-бот-ревью-601). Код в `review_bot/`, свой uv-проект: корневые гейты его не проверяют (`mypy .` исключает `review_bot/`), для него есть job **Review bot lint / type / test** (`review-bot-checks`, на каждом PR и push). Локально:

```bash
cd review_bot
uv sync --locked
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

### 9.1. Деплой

Job **Deploy review bot** (`deploy-review-bot`) в `.github/workflows/ci-cd.yml` устроен как деплой мониторинга: идёт после успешного `deploy-staging` на тот же хост и тем же входом (`appleboy/scp-action` и `appleboy/ssh-action`), в Environment `staging`, в своей concurrency-группе `review-bot-deploy` (lock `staging-deploy` он не берёт). Шаги:

1. **Decide whether to deploy**: на push в `main` деплой идёт, только если в push изменился `review_bot/`; ручной запуск (`workflow_dispatch` на `main`) деплоит всегда. Если в Environment нет хотя бы одного секрета из §9.3, job завершается зелёным с notice `deploy skipped, Environment staging lacks: ...` и имена недостающих секретов.
2. **Bundle review bot secrets**: секреты собираются в один base64-бандл формата `deploy/scripts/env-file.sh` (строки `NAME=<base64 значения>`), значение маскируется.
3. **Upload review bot files**: `Dockerfile`, `compose.yml`, `deploy.sh`, `pyproject.toml`, `uv.lock`, `src/` в `/opt/dmc-268-review-bot`.
4. **Deploy review bot**: `review_bot/deploy.sh` на хосте проверяет бандл (только имена из allowlist, все пять на месте), пишет `review-bot.env` (mode 600) и запускает `docker compose -p dmc-268-review-bot -f compose.yml up -d --build --wait`. Job красный, если контейнер не стал healthy за 4 минуты, например при ошибке конфигурации: в логе контейнера имя переменной, без значения.

Первый деплой после того, как секреты заведены: **Actions → CI/CD → Run workflow** на `main`. Остановить бота: `docker compose -p dmc-268-review-bot -f /opt/dmc-268-review-bot/compose.yml stop`; данные остаются в volume.

### 9.2. Состав команды и пороги

Состав команды в репозитории не хранится (он публичный): это secret `REVIEW_BOT_TEAM` в Environment `staging`, JSON-список `{"github": "<логин>", "telegram": "<ник без @>"}`. Пример с выдуманными именами: `review_bot/team.example.json`.

Добавить или убрать человека:

1. Взять текущий JSON у того, кто ведёт secret (GitHub не показывает значение secret), добавить или убрать запись.
2. **Settings → Environments → staging → Secrets → `REVIEW_BOT_TEAM` → Update**.
3. Запустить **CI/CD → Run workflow** на `main`: бот перезапустится с новым составом.

Новый участник должен быть collaborator в обоих репозиториях, иначе GitHub не даст запросить у него ревью (бот пропустит его и возьмёт следующего, в логе `GitHub refused reviewer`).

Пороги заданы в `environment:` сервиса `bot` в `review_bot/compose.yml`; меняются PR-ом в этот файл, после merge job деплоит бота сам:

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `REVIEW_BOT_BATCH_MIN_PRS` | `2` | столько PR в копилке нужно для отправки по тишине |
| `REVIEW_BOT_QUIET_MINUTES` | `30` | минут без новых PR в копилке |
| `REVIEW_BOT_MAX_WAIT_MINUTES` | `120` | самый старый PR в копилке ждёт не дольше |
| `REVIEW_BOT_DIGEST_TIME` | `18:00` | время вечернего дайджеста |
| `REVIEW_BOT_DIGEST_TIMEZONE` | `Europe/Berlin` | часовой пояс дайджеста |
| `REVIEW_BOT_AGE_HOURS` | `10` | возраст в дайджесте и `/mine` показывается, если PR ждёт дольше |
| `REVIEW_BOT_URGENT_LABEL` | `urgent` | метка срочного PR |
| `REVIEW_BOT_POLL_SECONDS` | `60` | интервал опроса GitHub |
| `REVIEW_BOT_REPOS` | оба репо команды | пары `owner/name=alias`, alias виден в сообщении (`api#562`) |

### 9.3. Secrets и как их получить

Все пять секретов задаются в Environment `staging` (Settings → Environments → staging); имена, назначение и куда они попадают сведены в [SECRETS.md](SECRETS.md#бот-ревью-review_bot-cicd). Доступ к хосту и fingerprint берутся те же, что у `deploy-staging` (§6).

GitHub App (отдельный от основного App сервиса). Сейчас это [`dmc-268-review-bot`](https://github.com/apps/dmc-268-review-bot), App ID `6396183`, владелец — личный аккаунт `axyi`: создать App в организации `larchanka-training` может только её owner. Если App нужно создать заново:

1. Личный аккаунт → **Settings → Developer settings → GitHub Apps → New GitHub App**. Имя, например `dmc-268-review-bot`; Homepage URL: ссылка на этот репозиторий; **Webhook: Active** снять (бот опрашивает API сам).
2. **Repository permissions**: Pull requests: **Read and write**, Metadata: **Read-only**. Остальное: No access. Where can this GitHub App be installed: **Any account**, иначе App с личного аккаунта не установить в организацию.
3. **Create GitHub App**, записать App ID → `REVIEW_BOT_APP_ID`. **Generate a private key**, содержимое скачанного `.pem` → `REVIEW_BOT_APP_PRIVATE_KEY`, сам файл удалить.
4. **Install App** → `larchanka-training` → Only select repositories: `dmc-268-api-t6` и `dmc-268-ui-t6`. Хватает роли admin в обоих репозиториях; если вместо **Install** кнопка **Request**, установку одобряет owner организации.

Telegram-бот:

1. В Telegram у @BotFather: `/newbot`, имя и username бота; токен → `REVIEW_BOT_TELEGRAM_BOT_TOKEN`. `/setcommands`: `mine - твои PR сейчас`. `/setprivacy` → **Disable**: с включённым privacy mode Telegram гарантирует боту в группе только команды с его именем (`/mine@<username бота>`), а простой `/mine` может не дойти.
2. Добавить бота в чат команды.
3. id чата: написать в чат любое сообщение, затем открыть `https://api.telegram.org/bot<токен>/getUpdates` и взять `message.chat.id` → `REVIEW_BOT_TELEGRAM_CHAT_ID`. Делать это до первого деплоя: работающий бот сам читает обновления, и в `getUpdates` их уже не будет.

## Bitbucket Cloud staging (#333)

Deployment передаёт keyring `BITBUCKET_CREDENTIAL_KEYS` (Environment secret) и `BITBUCKET_ACTIVE_KEY_ID` (Environment variable) в общий `bitbucket.env` для API, review worker и webhook worker. `BITBUCKET_WEBHOOK_BASE_URL` (Environment variable) попадает только в `api.env`. Для курсового VPS это публичный HTTPS origin `https://staging-api.<APP_DOMAIN>`; `staging-webhook` остаётся зарезервированной 503-заглушкой. Значения проходят CI bundle → `deploy/scripts/env-file.sh` → role-specific 0600 files; сам API token Bitbucket хранится на connection в БД и через CI не передаётся. Локальный Compose получает переменные из защищённого process env / локального `.env` по [SECRETS](SECRETS.md), без записи секретов в Git.

После выката того же SHA с миграциями проверить, что все три контейнера видят **имена** ключей, API отдаёт webhook URL с ожидаемым origin, подписанная доставка принимается на публичном API host, а review worker публикует Run. Не выводить значения keyring, token или webhook secret. Rollback должен сохранить доступ к старым key IDs, иначе сохранённые ciphertext станут нечитаемыми. Тесты `tests/test_deploy_staging_bundle.py` и `tests/test_deploy_staging_rollback.py` проверяют CI bundle, recipient allowlist, 0600 files, deploy и rollback без реального VPS. Browser contract — [`contracts/openapi.yaml`](../contracts/openapi.yaml); входящий [webhook contract](BITBUCKET_WEBHOOK.md) отдельно.
