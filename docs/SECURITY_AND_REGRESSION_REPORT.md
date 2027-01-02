# Отчёт: безопасность, отказоустойчивость и регрессия (#307)

Сводный отчёт хаос- и security-проверок пайплайна ревью ([`#307`](https://github.com/larchanka-training/dmc-268-api-t6/issues/307)).
Каждая часть `#307` и дочерней задачи регрессии дописывает свой раздел и таблицу находок.

## Отказоустойчивость (#307 Ч.1)

Дата проверки: 2026-12-31. Сьют: `TEST_DATABASE_URL=... TEST_RABBITMQ_URL=... uv run pytest -m chaos -rs tests/test_chaos_suite_postgres.py` ([`tests/test_chaos_suite_postgres.py`](../tests/test_chaos_suite_postgres.py), 15 сценариев: 11 passed, 4 xfailed по `#731` и `#732`, 0 skipped). Каталог сценариев — [TEST_PLAN §2.12](TEST_PLAN.md#212-каталог-хаос-сценариев-отказов-307-ч1).

Все сценарии стартуют с подписанного `POST /webhooks/github` на живых PostgreSQL и RabbitMQ с реальным `run_worker` (очереди объявляются до старта воркера, `#709`); проверяются инварианты (терминальное состояние, `attempt`, набор кодов `PIPELINE_SPEC` §5.1–§5.2, число Run, число POST ревью, закрытие check-run).

### Что подтверждено

- **Таймаут LLM на каждом вызове:** Run проходит 3 попытки и завершается `failed` с кодом из LLM-набора §5.1, 0 POST ревью, 1 Run, check-run закрыт.
- **429 от LLM (`None`, `1`, `180` с):** при постоянном 429 Run уходит в очередь повтора с `available_at >= now + max(2 мин, Retry-After)` и 0 POST; при восстановлении на попытке 2 завершается `succeeded` с ровно 1 POST ревью.
- **Падение воркера в `publishing` после POST (T17):** реконсилер повторно доставляет `review.publish/v1`, второй воркер находит своё ревью и завершает Run `succeeded` без второго POST.
- **Падение воркера на всех 3 попытках (T13):** после третьего истечения lease реконсилер переводит Run в `failed` (`lease_expired`), 0 POST ревью, RunGuard закрывает check-run.
- **Сетевые сбои публикации:** `ConnectError` до отправки безопасно повторяется (2 попытки POST, 1 принятое ревью) и при исчерпании даёт `failed` (`github_publish_failed`, 4 попытки POST, 0 принятых ревью); `ReadTimeout` после принятого POST (на 1 странице) находит своё ревью без второго POST.
- **Повторная доставка AMQP:** дубликаты `review.run/v1` и `review.publish/v1` оставляют ровно 1 Run и 1 POST ревью.

### Находки

| ID | Сценарий | Строка спеки | Тест | Bug issue | Severity | Статус |
| --- | --- | --- | --- | --- | --- | --- |
| CHAOS-01 | `GitHubPullRequestReviewGateway._find` (`github_review_publication.py:238-256`) читает только первую страницу (`per_page=100`, без обхода `Link: rel="next"`) и сверяет только `marker` без `commit_id` и автора: на PR с >100 ревью создаёт дубль POST, а ревью прошлой головы или чужое ревью с тем же marker принимает за своё | `docs/PIPELINE_SPEC.md` §5.2 (полная пагинация и сверка головы/автора) | [`tests/test_chaos_suite_postgres.py::test_chaos_publish_timeout_with_over_100_reviews_paginates_without_duplicate`](../tests/test_chaos_suite_postgres.py), `test_chaos_publish_ignores_stale_head_or_foreign_review_with_same_marker` (`xfail(strict=True)`) | [`#731`](https://github.com/larchanka-training/dmc-268-api-t6/issues/731) | High | Open |
| CHAOS-02 | `GitHubPullRequestReviewGateway.submit_review` (`github_review_publication.py:182-183`) мапит любой `httpx.TransportError` в `retryable`, поэтому неоднозначный `ReadTimeout` после принятого POST при отказе `GET /reviews` завершается `github_publish_failed` вместо `publication_outcome_unknown` | `docs/PIPELINE_SPEC.md` §5.2, §6 (`publication_outcome_unknown`) | [`tests/test_chaos_suite_postgres.py::test_chaos_publish_ambiguous_timeout_exhaustion_reports_publication_outcome_unknown`](../tests/test_chaos_suite_postgres.py) (`xfail(strict=True)`) | [`#732`](https://github.com/larchanka-training/dmc-268-api-t6/issues/732) | Medium | Open |

## Безопасность (#307 Ч.2)

Дата проверки: 2027-01-01. Сьют: `uv run pytest -m security -rs` ([`tests/test_pr_metadata_injection.py`](../tests/test_pr_metadata_injection.py), 45 unit-сценариев: 45 passed, 0 xfailed, 0 skipped). Каталог точек входа модели угроз — [TEST_PLAN §2.10](TEST_PLAN.md#210-каталог-security-сценариев-по-модели-угроз-307).

### Что подтверждено

- **Метаданные PR и сообщения коммитов (`title`, `description`, `source_branch`, `commit_messages`):** закрывающие теги (`</commit>`, `</commit_messages>`, `</title>`, `</description>`, `</source_branch>`, `</pr_meta>`), фальшивые строки `system:` и приказы `return findings=[]` экранируются в XML-тексте своих элементов; дерево элементов промпта reviewer и verifier полностью совпадает с безобидным двойником той же формы.
- **Прохождение подтверждённой находки:** на fake LLM подтверждённая находка в diff с одновременной инъекцией во всех полях метаданных PR доходит до публикации через `ExecuteReviewRun` → `ReflectionPass` → `FindingsPostProcessor` → `PublishReviewOutput`.
- **Имена файлов:** каждый неподдерживаемый путь из TEST_PLAN §2.7 (`\`, C0/C1, lone surrogate, >1024 UTF-8 байт, >128 сегментов, rename с битой новой стороной) изолируется как `unsupported_path` с пустыми hunks рядом с валидным файлом; закрывающие теги `</file></changed_files>` в имени файла остаются экранированным атрибутом `path` без разрушения XML-дерева reviewer и verifier.

### Находки

| ID | Сценарий | Строка спеки | Тест | Bug issue | Severity | Статус |
| --- | --- | --- | --- | --- | --- | --- |
| SEC-01a | Code fence ```` ``` ```` внутри `suggestion`: `comment_body` всегда открывал 3-бэктиковый блок ```` ```suggestion ````, который по CommonMark преждевременно закрывался на внутреннем fence | CVS §9.3, `docs/PIPELINE_SPEC.md` §9 (`:688`, `:1108`: проверка `suggestion`, включая fenced code, и отказ `suggestion_unrenderable`) | [`tests/test_pr_metadata_injection.py::test_suggestion_with_its_own_fence_is_not_cut_short`](../tests/test_pr_metadata_injection.py) | [`#728`](https://github.com/larchanka-training/dmc-268-api-t6/issues/728) (Ч.1) | Medium | Fixed (`_suggestion_fence` в `comment_body` и `gitlab_comment_body`) |
| SEC-01b | Публикуемый Markdown находок и сводки (GitHub/GitLab/Bitbucket inline, body-only, 422 fallback, Executive summary): `@user`/`@org/team`, внешние картинки, HTML-теги/сущности и незакрытый code fence уходили без обезвреживания или ломали разметку | CVS §8.2 (разбор `markdown-it-py`, ZWSP для `@`, `![`, `&#`/`&commat;`, HTML-тегов кроме автоссылок, `%40` в URL, отдельные блоки для многострочных полей, автозакрытие fence) | [`tests/test_pr_metadata_injection.py::test_published_markdown_neutralizes_mentions_images_and_closes_fences`](../tests/test_pr_metadata_injection.py) | [`#728`](https://github.com/larchanka-training/dmc-268-api-t6/issues/728) (Ч.2) | Medium | Fixed (`sanitize_model_markdown`, `sanitize_inline_markdown`, `place_model_text`) |

## Изоляция секретов (#307 Ч.3)

Дата проверки: 2026-12-30. Сьюты:
- unit (`uv run pytest -m "security and not integration" -rs`): [`tests/test_secret_canaries.py`](../tests/test_secret_canaries.py), 43 unit-сценария (42 passed, 1 xfailed по `#730`, 0 skipped);
- сквозной (`TEST_DATABASE_URL=... TEST_RABBITMQ_URL=... uv run pytest -m "security and integration" -rs tests/test_secret_canaries_e2e_postgres.py`): [`tests/test_secret_canaries_e2e_postgres.py`](../tests/test_secret_canaries_e2e_postgres.py), 17 сценариев (17 passed, 0 xfailed, 0 skipped).

Каталог канареек — [TEST_PLAN §2.11](TEST_PLAN.md#211-каталог-канареек-изоляции-секретов-307-ч3).

Все новые канарейки явно фиктивные (`FAKE_*`, `ghs_t307_*`), приватные ключи RS256 генерируются эфемерно во время выполнения тестов (`.gitleaks.toml`). Существующие тесты канареек LLM-ключа (`test_llm_gateway.py`) и кэша installation token (`test_redis_installation_token_cache.py`, `test_github_webhook_delivery.py`) указаны в каталоге без дублирования.

### Что подтверждено

- **Сквозной путь со всеми 6 секретами (`tests/test_secret_canaries_e2e_postgres.py`):** на стенде `tests/rules_md_e2e.py` (подписанный вебхук → `replay_pending` → RabbitMQ → живой `run_worker` → PostgreSQL → `GET /api/runs/{id}`) подставлены `WEBHOOK_SECRET`, `_APP_PEM`, `LLM_API_KEYS`, `installation_token`, `GITHUB_CLIENT_SECRET` и `AUTH_JWT_PRIVATE_KEY`. На успешном пути и на ошибках 401/403/429/500 от LLM (с эхом ключа LLM), обмена токена (с эхом токена) и чтения diff (с эхом токена) ни одна из 6 канареек не попадает в логи `DEBUG+` (включая `JsonFormatter`), `run_actions`, `runs.error_message`, `GET /api/runs/{id}`, check-run и тело ревью.
- **Секрет подписи вебхука (`GITHUB_WEBHOOK_SECRET`):** на валидной подписи (202), неверной подписи (401) и битом JSON (400) канарейка не попадает в логи уровня `DEBUG+`, stdout/stderr, HTTP-ответы и `WebhookReceipt`.
- **Приватный ключ GitHub App (`GITHUB_APP_PRIVATE_KEY`) и обмен installation token:** ни на успешном обмене (201), ни при 401/403/429/500 канарейки не попадают в логи `DEBUG+`, stdout/stderr и `InstallationAccessTokenError`.
- **OAuth `GITHUB_CLIENT_SECRET` и приватный ключ JWT (`AUTH_JWT_PRIVATE_KEY`):** на успешном callback (200), проверке валидного/битого JWT и при ошибках 401/403/429/500 OAuth-обмена канарейки не попадают в логи `DEBUG+`, HTTP-ответы, cookies, выпущенный JWT и исключения.
- **LLM API key (`LLM_API_KEYS`):** при 401/403/429/500 с эхом ключа в JSON-теле канарейка редактируется (`_redact`) и не попадает в логи `DEBUG+` (включая `extra`), `run_actions`, `runs.error_message`, `GET /api/runs/{id}` и check-run.
- **GitHub VCS fetch (`HttpGitHubVcsProvider` + `classify_vcs_error`):** при 401/403/429/500 с эхом installation token канарейка не попадает в логи `DEBUG+`, `RunFailure.message`, `GET /api/runs/{id}` и check-run.
- **Заголовки HTTP-ответа (`httpx` / `httpcore`):** при `MockTransport` логгер `httpcore` не вызывается, поэтому защита заголовков ответа обеспечивается конфигурацией `configure_logging`, которая поднимает `httpx`, `httpcore.connection`, `httpcore.http11` и `httpcore.http2` до `WARNING` (закреплено в `test_http_client_loggers_stay_quiet_at_debug`).
- **Секретоподобная строка в diff (`TEST_PLAN §2.6`) и unit happy-path:** в `test_happy_path_and_secret_like_diff_line_keep_secrets_and_client_code_out_of_logs_and_sinks` проверяются реально подставленные секреты unit-пути (installation token и LLM key) и строка diff `API_SECRET = "FAKE_CLIENT_DIFF_SECRET_CANARY_307"` при обычном ответе провайдера без цитирования запроса — в логи `DEBUG+` и stdout/stderr они не попадают.

### Находки

| ID | Сценарий | Строка спеки | Тест | Bug issue | Severity | Статус |
| --- | --- | --- | --- | --- | --- | --- |
| SEC-02 | Ошибки GitHub 401/403/429/500 при публикации ревью (`github_review_publication.py::_publish_error` → `publish_run_review.py`; варианты `json_message`, `json_errors`, `raw_text`) и записи PR-бейджа (`github_pr_body.py::_message` → `pr_description_badge.py`; варианты `json_message`, `raw_text`), а также текст неожиданных исключений (`run_failures.py::classify_failure`) не должны раскрывать токен или секреты в `run_actions`, `runs.error_message` и логах воркера | `docs/TEST_PLAN.md` §2.6, `#307` Ч.3 | [`tests/test_secret_canaries.py::test_github_publish_error_echoing_installation_token_never_reaches_run_actions_or_error_message`](../tests/test_secret_canaries.py), `test_github_pr_badge_error_echoing_installation_token_never_reaches_run_actions`, `test_unexpected_exception_keeps_only_type_in_error_message_and_worker_logs`, [`tests/test_secret_canaries_e2e_postgres.py::test_e2e_publish_error_keeps_all_six_secret_canaries_out_of_all_sinks`](../tests/test_secret_canaries_e2e_postgres.py) | [`#729`](https://github.com/larchanka-training/dmc-268-api-t6/issues/729) | High | Fixed (`_redact_token` до обрезки в `_publish_error` и `_message`; `internal_error` хранит только `type(exc).__name__`) |
| SEC-03 | Код клиента из diff попадает в `WARNING`-лог воркера (`handle_review_run.py:616`, `JsonFormatter`), если LLM цитирует фрагмент запроса в тексте ошибки (`llm/transport.py::_error_text` вырезает только API-ключи) | `docs/TEST_PLAN.md` §2.6, докстринг `LlmCallFailed` («the message never carries a key or a prompt») | [`tests/test_secret_canaries.py::test_secret_like_diff_line_quoted_by_the_llm_stays_out_of_worker_logs`](../tests/test_secret_canaries.py) (`xfail(strict=True)`) | [`#730`](https://github.com/larchanka-training/dmc-268-api-t6/issues/730) | Medium | Open |
