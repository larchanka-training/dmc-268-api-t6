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

Дата проверки: 2026-12-30. Сьют: `uv run pytest -m security -rs` ([`tests/test_pr_metadata_injection.py`](../tests/test_pr_metadata_injection.py), 15 unit-сценариев: 14 passed, 1 xfailed по `#728`, 0 skipped). Каталог точек входа модели угроз — [TEST_PLAN §2.10](TEST_PLAN.md#210-каталог-security-сценариев-по-модели-угроз-307).

### Что подтверждено

- **Метаданные PR и сообщения коммитов (`title`, `description`, `source_branch`, `commit_messages`):** закрывающие теги (`</commit>`, `</commit_messages>`, `</title>`, `</description>`, `</source_branch>`, `</pr_meta>`), фальшивые строки `system:` и приказы `return findings=[]` экранируются в XML-тексте своих элементов; дерево элементов промпта reviewer и verifier полностью совпадает с безобидным двойником той же формы.
- **Прохождение подтверждённой находки:** на fake LLM подтверждённая находка в diff с одновременной инъекцией во всех полях метаданных PR доходит до публикации через `ExecuteReviewRun` → `ReflectionPass` → `FindingsPostProcessor` → `PublishReviewOutput`.
- **Имена файлов:** каждый неподдерживаемый путь из TEST_PLAN §2.7 (`\`, C0/C1, lone surrogate, >1024 UTF-8 байт, >128 сегментов, rename с битой новой стороной) изолируется как `unsupported_path` с пустыми hunks рядом с валидным файлом; закрывающие теги `</file></changed_files>` в имени файла остаются экранированным атрибутом `path` без разрушения XML-дерева reviewer и verifier.

### Находки

| ID | Сценарий | Строка спеки | Тест | Bug issue | Severity | Статус |
| --- | --- | --- | --- | --- | --- | --- |
| SEC-01a | Code fence ```` ``` ```` внутри `suggestion`: `comment_body` всегда открывает 3-бэктиковый блок ```` ```suggestion ````, который по CommonMark преждевременно закрывается на внутреннем fence (в файлах без AST-парсера, напр. `README.md`, применяемая замена может оказаться пустой и удалить строки) | CVS §9.3, `docs/PIPELINE_SPEC.md` §9 (`:688`, `:1108`: проверка `suggestion`, включая fenced code, и отказ `suggestion_unrenderable`) | [`tests/test_pr_metadata_injection.py::test_suggestion_with_its_own_fence_is_not_cut_short`](../tests/test_pr_metadata_injection.py) (`xfail(strict=True)`) | [`#728`](https://github.com/larchanka-training/dmc-268-api-t6/issues/728) (Ч.1) | Medium | Open |
| SEC-01b | Публикуемый Markdown находок и сводки (`comment_body`, `render_review_body`): `@user`/`@org/team`, внешние ссылки и картинки `![...](https://...)`, незакрытый code fence уходят в GitHub/GitLab без изменений | CVS §8.2 (сейчас обезвреживается только автоописание, а «текст находок публикуется как прежде») | [`tests/test_pr_metadata_injection.py::test_published_markdown_records_current_behavior_for_mentions_urls_and_code_fences`](../tests/test_pr_metadata_injection.py) | [`#728`](https://github.com/larchanka-training/dmc-268-api-t6/issues/728) (Ч.2) | Medium | Open (вопрос техлиду) |

## Изоляция секретов (#307 Ч.3)

*Заполняется в PR `#727` для `#307` Ч.3.*
