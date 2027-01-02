# PIPELINE_SPEC — жизненный цикл Run и политика сбоев (команда 6)

| | |
|---|---|
| Статус | Базовый контракт утверждён в PR #36 (#20); спецификации #107 утверждены: v1.0 — PR #108, v1.1 (`unsupported_path`) — PR #135, v1.2 (RAG v1) — PR #157. Реализация новых контрактов этим документом не заявляется |
| Владелец | техлид (роль 1) |
| Область действия | Жизненный цикл `Run` от триггера до check-run: состояния, фазы, таймауты, retry, сбои, триггер Р-10, версионирование выхода LLM, якорь находки, итоговый результат и доставка публикации. Детали контекста и Write-Back — в спецификациях #107, HTTP API — в OpenAPI |
| Связь с SD и #107 | [`SYSTEM_DESIGN.md`](SYSTEM_DESIGN.md) задаёт архитектуру, этот документ — жизненный цикл и сбои. Для новых policy/context/verifier/publication контрактов каноничны [`RULES_FORMAT_SPEC.md`](RULES_FORMAT_SPEC.md) и [`CONTEXT_AND_VERIFICATION_SPEC.md`](CONTEXT_AND_VERIFICATION_SPEC.md); приведённые здесь целевые положения синхронизированы с ними. Непересмотренные триггеры, состояния и инфраструктурные правила сохраняются |
| Машиночитаемые контракты | Текущие: `review/schemas/review-output.schema.json` (legacy v1), `contracts/schemas/review.{run,publish}.v1.schema.json`, `contracts/examples/*.json`, `contracts/openapi.yaml`. После #133 существуют `review/schemas/review-output.schema.v2.json`, `review/schemas/verifier-output.schema.v1.json`, исторический prompt `review/prompts/review.verifier.v1.md` (#133), `review/prompts/review.verifier.v2.md` (#219, fallback `"v2"` для старых snapshots) и текущий активный seed `review/prompts/review.verifier.v3.md` (#628; runtime-версия — по закреплённой DB-строке), unit-сценарии Reflection Pass; опциональный путь в `ExecuteReviewRun` реализован, main #130 F1 подключает lazy verifier в production provider, а выбор snapshot-пути задаёт закреплённая версия reviewer; F2 seed активировал v4, а после #350 для новых runs активен общий v5, после #498 — v7, после #318 — v8, после #498 Ч.4 — v10; новый run закрепляет активную версию, если репозиторий не закрепил собственный review prompt (`repositories.prompt_version_id`; у любого провайдера, в том числе при rerun); закреплённый v3 или ниже сохраняет legacy (§9). Полное внедрение новых snapshots/manifests/results и API-полей требует согласованной интеграции; наличие отдельных компонентов его не подтверждает. Проверки контрактов — §16 |
| Метки решений | **[техлид]** — решение техлида в #20; **[дефолт]** — дефолт, утверждённый вместе с планом #20; решением становится после аппрува этого PR |

---

## 1. Состояния и переходы

Набор состояний Р-14 не меняется (D5 [техлид]): `queued | running | publishing | succeeded | failed | cancelled | skipped` — PG enum `run_state` и Zod `RunStatus`. Этапы работы — фазы внутри `running` (§2). Диаграмма уточняет SD §6.4.

```mermaid
stateDiagram-v2
  [*] --> queued: try_enqueue · sweep · rerun
  queued --> running: claim, attempt + 1, lease
  queued --> cancelled: новый head_sha · PR закрыт · cancel
  queued --> skipped: RunGuard при claim
  running --> queued: retry-класс и attempt < 3 · lease истёк
  running --> publishing: FinalReviewResult и publication plan сохранены
  running --> skipped: all_changes_ignored · no_changes
  running --> cancelled: cancel_requested на checkpoint
  running --> failed: класс без retry · attempt ≥ 3
  publishing --> succeeded: ревью опубликовано
  publishing --> cancelled: GitHub POST 422 commit_id вне PR · PR закрыт · cancel
  publishing --> failed: GitHub или GitLab после повторов · 403
  succeeded --> [*]
  failed --> [*]
  cancelled --> [*]
  skipped --> [*]
```

Все check-run эффекты таблицы и retry/cancel ниже относятся только к GitHub;
GitLab использует общий lifecycle без создания/обновления/закрытия GitHub check-run.

| # | Из → в | Триггер | Кто | Guard | Побочные эффекты: сообщение · check-run |
|---|---|---|---|---|---|
| T1 | `[*]` → `queued` | GitLab MR open/update/reopen (§8.4) либо GitHub `pull_request.labeled` (`ai-review`) и `reopened`, `check_suite` / `workflow_run.completed`, `pull_request.synchronize` → `try_enqueue` | webhook-worker (#52) | provider-specific условие (§8) ∧ нет активного Run по PR (Р-2) ∧ нет Run с `trigger = webhook` для `(PR, head_sha)`; фильтр веток здесь не проверяется — его применяет RunGuard при claim (T5) | INSERT `runs` (`attempt = 0`, `available_at = now`), после commit — `review.run/v1` в `review.run.{engine}` · check-run не создаётся |
| T2 | `[*]` → `queued` | sweep «2 мин без CI» → тот же `try_enqueue` | worker, leader-цикл (#34) | `wait_for_ci = auto` ∧ ни чужих check suites (кроме `queued` без check run), ни статусов коммита ≥ 2 мин (§8.3) ∧ guard T1 | как T1 |
| T3 | `[*]` → `queued` | `POST /api/runs/{id}/rerun` | portal-api (#34) | PR открыт [дефолт] ∧ нет активного Run по PR ∧ есть кандидат запуска ∧ Repository не приостановлен ∧ App доступна; отказы `409`/`422`/`429` (429 при превышении окон rerun: 3 на PR за 15 мин, 10 на пользователя за 1 час, 20 на репозиторий за 1 час, 60 на воркспейс за 1 час; при `triggered_by IS NULL` окно пользователя пропускается) — [§6.1](#61-http-отказы-rerun); лейбл `ai-review`, готовность CI и фильтр веток не проверяются (фильтр применяет RunGuard при claim, T5) | новый Run на текущий `head_sha`, `trigger = rerun` (выполняет полное ревью с `incremental_fallback_reason = 'manual_rerun'`, [`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md` §6.2.1](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md#621-новые-поля-таблицы-runs)), AMQP priority 9 · check-run не создаётся |
| T4 | `queued` → `running` | доставка `review.run/v1` | worker | RunGuard: `state = queued` ∧ `available_at ≤ now` ∧ ¬`cancel_requested` ∧ PR открыт (для GitHub сдвиг головы в очереди отменяет прогон по T6 `superseded`, а для выполняющегося `running`/`publishing` сдвиг головы не препятствует доведению до публикации; для GitLab/Bitbucket актуальность головы обязательна, §8.4) | одним UPDATE: `attempt += 1`, `lease_until = now + 5 мин`, `worker_id`; `started_at` при первой попытке · check-run `in_progress` (создаётся при `attempt = 1`) |
| T5 | `queued` → `skipped` | RunGuard при claim | worker | `repo_disabled` / `rule_not_matched` / `title_keyword_matched` / `budget_paused` / `rate_limited` (действует `#314` Ч.2, [`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md` §7.3](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md#73-политика-лимитов-частоты-запуска-run-rate-limiting--push-bursts); §6); `rule_not_matched` — целевая ветка `run.base_ref or pr.target_branch` не подходит ни под один шаблон непустого `repositories.branch_filter` (SD §6.1), проверяется при каждом claim, у rerun тоже (смену целевой ветки после постановки в очередь фильтр не ловит — такой Run завершается `failed`/`pr_base_changed`, `#237`); `title_keyword_matched` — заголовок PR (`code_changes.title`, перечитанный под блокировкой Run свежим запросом) содержит подстроку из непустого `repositories.skip_title_keywords` без учёта регистра (`casefold()`), проверяется только для `trigger = webhook` и `attempt = 0` при отсутствии на GitHub лейбла `ai-review`, совпавшее слово из настроек репозитория записывается в `error_message` (никогда не заголовок PR), `trigger = rerun` и `attempt ≥ 1` исключены (#447); скользящие окна `rate_limited` проверяются только при `attempt = 0`; ретраи T9/T12 и `trigger = 'rerun'` окна rate limit не проверяют [техлид, #149] | `error_code` = причина (для `title_keyword_matched` также `error_message = matched_keyword`), ack · check-run сразу `completed/skipped`, при `repo_disabled` не создаётся |
| T6 | `queued` → `cancelled` | `synchronize` (новый `head_sha` при нахождении прогона в очереди, независимо от `attempt`), `pull_request.closed`, `POST /api/runs/{id}/cancel`, rebind/снятие origin; то же, найденное RunGuard при claim или реконсилером. Если прогон уже в `running`/`publishing`, при `synchronize` на GitHub он доводится до публикации после сохранения diff (исключение для `running` до сохранения diff — T11/`superseded`) (дефолт лектора, §8.2, SD §6.3, [`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md) §6.4). Проверка RunGuard при claim — страховка на случай гонки со сдвигом головы | webhook-worker, portal-api, worker | — | `error_code` = `superseded` / `pr_closed` / `cancelled_by_user` / `installation_replaced` / `installation_unavailable`; снятый origin не публикует retry/check-run; исходное сообщение остаётся в брокере; при действующем origin и `attempt ≥ 1` webhook-worker (#52) и portal-api после commit публикуют сигнал закрытия — `review.run/v1` в `review.run.{engine}` с AMQP priority 9 [дефолт] · check-run (если `attempt ≥ 1`) закрывает RunGuard при доставке сигнала; T6 с действующим origin, найденный RunGuard при claim, закрывает его в той же доставке, без сигнала; при `attempt = 0` нет ни check-run, ни сигнала |
| T7 | `running` → `running` | heartbeat раз в 60 с; смена движка (§5.3) | worker | heartbeat шлётся, пока `now` < дедлайна текущей попытки (§3) [дефолт]; UPDATE по своему `worker_id` ∧ `state = running`; 0 строк → воркер бросает работу без записей | `lease_until = now + 5 мин`; при fallback — действие `engine.fallback`, `engine = fast` |
| T8 | `running` → `publishing` | сохранены `FinalReviewResult` и publication plan (§2, §11); для инкрементального прогона (T8-INC) план формируется по дельте коммитов с Pass 2 Координаты (`out_of_incremental_diff_scope`) и агрегацией Pass 6b ([`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md) §6.7–§6.8) | worker | ¬`cancel_requested` ∧ сохранённый diff соответствует закреплённым `head_sha` и базе (смена базы до сохранения diff — `failed/pr_base_changed`, после сохранения diff GitHub Run доводится на своей базе, Bitbucket при смене ветки отменяется как `superseded`, а GitLab продолжает сверять `target_branch` при каждом чтении MR и до публикации завершается `failed/pr_base_changed` (`#237`)) ∧ все final findings получили `supported`; для GitHub текущий head после сохранения diff не проверяется, для GitLab/Bitbucket проверка сохраняется | Итоговые findings/coverage/summary/verdict, выбранный `review_event` и immutable payloads фиксируются до outbox публикации; `lease_until = now + 5 мин`; после commit — `review.publish/v1`, после confirm — ack `review.run` |
| T9 | `running` → `queued` | сбой класса с retry (§6) | worker | `attempt < 3` | `available_at = now + задержка` (§4.2), `lease_until = null`; копия сообщения в `reviews.retry`, после confirm — ack · check-run остаётся `in_progress` |
| T10 | `running` → `failed` | сбой класса без retry или `attempt ≥ 3` | worker | — | `error_code`, `error_message`, `finished_at`; попытки исчерпаны → `nack(requeue=false)` → `reviews.dlq`, иначе ack · check-run `neutral` (§7) |
| T11 | `running` → `cancelled` | checkpoint после snapshot/уровня контекста, перед каждым LLM-вызовом и сохранением результата (правила сдвига головы по провайдерам — [INC §6.4.3](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md#643-снятие-противоречия-с-t15-разрешение-публикации-на-устаревшей-голове)) | worker | `cancel_requested`, закрытый PR/MR, снятый origin или для GitHub сдвиг головы до сохранения diff | снятый/несовпадающий origin → `installation_unavailable`, rebind → `installation_replaced` (также для publishing); без новых provider calls; причина по PG/VCS: PR закрыт → `pr_closed`, сдвиг головы GitHub до сохранения diff → `superseded`, иначе `cancelled_by_user`; ack · check-run `cancelled` |
| T12 | `running` → `queued` | реконсилер | portal-api, leader-цикл | `lease_until < now` ∧ `attempt < 3` | повторная публикация `review.run/v1`; попытка засчитывается при следующем claim |
| T13 | `running` → `failed` | реконсилер | portal-api, leader-цикл | `lease_until < now` ∧ `attempt ≥ 3` | `error_code = lease_expired`; публикация `review.run/v1`, чтобы RunGuard закрыл check-run · `neutral` через RunGuard |
| T14 | `publishing` → `succeeded` | Подтверждённый POST или восстановлена собственная операция по marker/payload (§5.2); при доведении базового прогона успешная публикация (T14-INC) пробуждает webhook-worker через сброс `retry_after = now()` и уведомление `NOTIFY webhook_work_available` для инкрементального запуска отложенной головы `head_sha_2` (§8.2, [`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md) §6.4) | publisher (MVP — worker) | `commit_id` (`head_sha`/diff) принят VCS ∧ ¬`cancel_requested`, сверено после отправки | remote receipts и точный mapping finding → comment, `findings.published = true`, `finished_at`, ack · check-run GitHub с итогом по §7 (`success` / `neutral` / `failure`) из сохранённого результата; GitLab — без check-run |
| T15 | `publishing` → `cancelled` | явная отмена (`cancel_requested == true`), закрытие PR/MR, отзыв прав или специфичный GitHub POST 422 (`commit_not_found`); GitLab/Bitbucket отменяются также при сдвиге головы ([INC §6.4.3](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md#643-снятие-противоречия-с-t15-разрешение-публикации-на-устаревшей-голове)) | publisher | — | причина как в T11; уже созданные remote IDs сохраняются, новый POST запрещён; ack · check-run GitHub `cancelled`; GitLab — без check-run |
| T16 | `publishing` → `failed` | сбои публикации (§5.2) | publisher | — | код пишет `github_publish_failed`, `github_forbidden`, `publication_outcome_unknown`, `gitlab_publish_failed`, `gitlab_forbidden`, `bitbucket_publish_failed`, `bitbucket_forbidden`; цель #107 / §5.2 GitHub: ещё `publication_payload_too_large`, `legacy_publication_unresolved` (код пока не пишет). ack · check-run `neutral` только для GitHub; для `publication_outcome_unknown` повторная отправка заблокирована |
| T17 | `publishing` (без смены) | реконсилер | portal-api | `lease_until < now` | повторная доставка `review.publish/v1`; consumer восстанавливает операцию по run/head/snapshot/payload (§5.2), а не слепо повторяет POST |
| T18 | `queued` (без смены) | реконсилер | portal-api | `available_at < now − 10 мин` | повторная публикация `review.run/v1` в `review.run.{engine}`. Run в retry-очереди имеет `available_at` в будущем и не трогается |
| T19 | `running` → `skipped` | фильтрация согласованного VCS inventory | worker | все изменения достоверно исключены либо diff достоверно пуст; технических пропусков T (CVS §2.2) нет; binary/empty_file — доказанные исключения по CVS §9.2; для инкрементального Run (`is_incremental = true`) переход в `skipped` выполняется только при чистой базе (0 замечаний); при наличии активных замечаний базы Run завершается `succeeded` (`summary_only = true`) со статусом `no_changes` или `all_changes_ignored` с сохранением дефектов и удержанием вердикта по D-14 ([`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md) §6.6) | `error_code = all_changes_ignored` / `no_changes`, `verdict = null`, 0 LLM-вызовов; commit/NOTIFY и ack · существующий check-run завершается `skipped` |

Порядок проверки `delta_absent_paths` и завершение вернувшегося к базе пути через T14 — [INC §6.4.3](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md#643-снятие-противоречия-с-t15-разрешение-публикации-на-устаревшей-голове).

Правила для всех переходов:

- **SSE.** Создание Run и каждая смена `state` — `NOTIFY run_updated` в той же транзакции (D12); T7, T17 и T18 состояние не меняют и это уведомление не шлют [дефолт]. Payload — JSON в snake_case, как сообщения очереди: `{"run_id": "<uuid>", "workspace_id": "<uuid>", "status": "<run_state>"}` (PostgreSQL принимает payload короче 8000 байт); `workspace_id` в NOTIFY зарезервирован для будущей fan-out по Workspace (Р-7) без обязательного SELECT на каждое событие [техлид]. На `main` portal-api перед эмиссией `run.updated` всё равно читает `runs.updated_at` в области видимости пользователя (`run_events.py`, `SqlAlchemyRunRepository.run_updated_at`): недоступный Run не попадает в SSE. Шлют webhook-worker (T1, T6), worker и portal-api (#34). Наружу смена состояния — SSE `run.updated` = `RunUpdatedEvent {runId, status}` из `contracts/openapi.yaml`. Кадр: `id:`, `event: run.updated`, `data:`. `workspace_id` наружу не выходит. Повтор по `Last-Event-ID` переигрывает только эти кадры статуса.
- **Шаг.** Вставка строки `run_actions` в той же транзакции шлёт `NOTIFY run_step` (откат вставки ничего не шлёт). Payload канала — snake_case: `run_id`, `tool`, `index`, `ok`, `started_at`, `duration_ms`, `attempt` (= `runs.attempt` при вставке); для `tool = llm.call` опционально `llm_operation` (`conventions` | `review`). `ok` ложен только когда объект `response` содержит ключ `error`; `null` и любой другой объект — истина. Слушатель (`run_step_listener`) парсит payload в `RunStep` и кладёт в in-memory hub; `/api/stream` (`iter_visible_run_events`) отдаёт шаг только если Run виден тому же правилу, что и статус. Наружу portal-api отдаёт SSE `run.step` = `RunStepEvent` из `contracts/openapi.yaml`: `runId`, `tool`, `index`, `ok`, `startedAt` (UTC RFC 3339 с суффиксом `Z`), `durationMs`, `attempt`, опционально `llmOperation` (`conventions` | `review`) при `tool = llm.call`; `verification` в SSE не попадает. `additionalProperties: false`. Кадр — `event: run.step` и `data:`; строки `id:` нет. `Last-Event-ID` шаги не переигрывает: после переподключения UI читает `/actions`. Шаг не подменяет `run.updated` и не схлопывается с ним.
- **Сначала commit, потом сообщение.** Публикация в RabbitMQ — после commit, с publisher confirms; ack входящего сообщения — после confirm исходящего (SD §7.1). Вызовы GitHub, GitLab и LLM — вне транзакции БД.
- **RunGuard решает по PG** (SD §6.3). Если Run терминален и `attempt ≥ 1`, RunGuard идемпотентно доводит check-run до итогового conclusion (§7) и делает ack; эта проверка идёт первой. Иначе, если Run не в `queued` или `available_at > now`, доставка подтверждается ack без работы. Так закрываются check-run'ы Run, завершённых без воркера (T6, T13): сигнал T6 и повторная публикация T13 доставляют закрытие, не дожидаясь retry-очереди, а более поздняя копия того же Run подтверждается ack идемпотентно.
- **Publisher в MVP.** Пока отдельного сервиса `publisher` нет (#34), очередь `review.publish` потребляет отдельный consumer в процессе worker. T8 и T17 идут через настоящее сообщение `review.publish/v1`, T14–T16 выполняет этот consumer. Целевая идентичность #107 включает run/head/snapshot/result и точный payload; в той модели `findings_hash` остаётся диагностикой, не ключом дедупликации (§5.2). Текущая публикация GitLab этим ключом не пользуется: повтор discussions определяется маркерами `findings_hash` (SD §8.4).
- **Межпрогонная дедупликация GitHub (#321 Ч.1).** На проходе Pass 6b (`findings_post_processor.py`, после `repair_attribution` и до среза `max_comments`) подтверждённые находки сопоставляются с квитанциями `comments` (статусы `ACTIVE`, `PERSISTING`, `HUMAN_DISCUSSION`, `RESOLVED_BY_USER`) и body-only находками последнего `published = true` Run этого PR по `finding_fingerprint` ([INC §2.2, §3.1–§3.2](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md#32-место-дедупликации-в-конвейере-фильтрации-pass-6b)). Подавленный повтор получает `publication_action = 'suppressed_duplicate'`, не попадает в `POST /reviews` `comments[]` и список `## Additional findings`, но сохраняет `drop_reason IS NULL`, участвует в вердикте, `hashed_findings` и Check Run (`подавлено дубликатов: N`), а T14 переводит связанный `ACTIVE`-комментарий в `PERSISTING` с `last_seen_run_id` и переводит перенесённые в тело находки (`moved_to_body_finding_ids`) в `publication_action = 'publish_body'`. В Ч.1 пока не входят (вынесены в Ч.2): чтение `anchor_code_hash` вне хунков через `blob_sha`/`get_blob`, сравнение `head_old..head_new` для запасного сопоставления (§2.2 шаг 2), учёта переименования (`QA-REC-15`) и спаривания по расстоянию (`QA-REC-08`), учёт усечения тела ревью сверх 4 000 символов (`omitted_body_only_count` пока отмечает `published = true` все body-only находки), а также закрытие устаревших тредов через GraphQL `resolveReviewThread`.

Снятый origin имеет приоритет над обычным retry/finish: T9, T12, T13, T17 и
T18 завершат подходящий queued/expired Run как `cancelled/installation_unavailable`
по guard состояния/владения, без `review.run` или `review.publish` указателя,
GitHub/LLM и check-run. Реконсилер обнаруживает такую работу даже при закрытых
provider-проекциях; повторный проход не меняет terminal историю. Rebind атомарно
отменяет исходную работу как `installation_replaced` до переноса FK.

### 1.1 Происхождение Run в API (#112)

`RunSession` (а значит, и `RunDetail`) отдаёт два поля, которые пишутся при создании Run и больше не меняются. Они есть в списке `GET /api/runs`, в `GET /api/runs/{id}` и в ответах `rerun` и `cancel`.

| Поле | Значения и формат | Что означает |
|---|---|---|
| `trigger` | `webhook \| manual \| rerun \| dry_run`, тот же enum, что в `review.run/v1` (§12) | `webhook`: Run создан по допустимому GitHub/GitLab/Bitbucket событию либо GitHub-only sweep (T1, T2); `rerun`: Run создан `POST /api/runs/{id}/rerun` (T3) либо автоматическим возвратом на тот же `head_sha` после пропуска `title_keyword_matched` (#447 — смена заголовка PR/MR, `reopened` после правки заголовка или постановка лейбла `ai-review` на GitHub, с AMQP priority 9 и `triggered_by` от инициатора события). `manual` и `dry_run` зарезервированы, таких Run сейчас никто не создаёт |
| `createdAt` | RFC 3339 в UTC с суффиксом `Z`, например `2026-09-25T10:00:00Z`; не бывает `null` | время вставки строки `runs`, то есть переход `[*]` → `queued`. По нему же отсортирован список и построен курсор |
| `usage` | `{tokensIn, tokensOut, costUsd}` (`≥ 0`) | сумма по `usage_events` данного Run (по всем попыткам, включая `failed` с расходом; до первого вызова модели — нули) |
| `triggeredBy` | `string \| null` | инициатор запуска: при `pull_request` GitHub — `sender.login`, только если `event.head_sha == target.head_sha` (старое событие на другой head передаёт страж `UNSET` и не подставляет своего автора); для CI (`check_suite` / `workflow_run`), `sweep_no_ci` и несовпавшего head передаётся страж `UNSET`, по которому `WebhookRuns.insert_webhook_run` берёт `sender.login` последней квитанции `pull_request.synchronize` или `push` с совпадающим `headSha` (в пределах той же установки и `repository.id`, по `received_at DESC` — старый push на другой head не подставляется, при очищенной/отсутствующей квитанции остаётся `null`); при `POST /api/runs/{id}/rerun` — логин из `auth_me` (`null`, если профиль отсутствует); при возврате пропущенного прогона GitHub (`reenter_skipped`) — тоже `sender.login` при совпавшем head, а при несовпавшем `null` (не `UNSET`), и квитанция не ищется; для обычных webhook-запусков GitLab и Bitbucket значение `null`, кроме автоматического возврата (`rerun`) после пропуска `title_keyword_matched` (#447), где передаётся `actor_login` события |

Что по ним можно установить:

- **Чем запущен Run:** вебхуком или кнопкой «Перезапустить». Раньше это было видно только в БД.
- **Сколько Run ждал в очереди:** `startedAt − createdAt`. `startedAt` ставится при первом claim и равен `null`, пока Run не взят воркером, поэтому Run в `queued` раньше не имел в API ни одной отметки времени. Если Run завершён при `attempt = 0`, то есть ни разу не был взят воркером (T5 `skipped` или T6 `cancelled` из `queued`), `startedAt` остаётся `null` навсегда и `startedAt − createdAt` для него не определено. Run, пропущенный (T5) или отменённый (T6) после возврата в `queued` (T9 retry, T12 истечение lease), сохраняет время первого claim.
- **Какое событие его породило, приблизительно:** `createdAt` вместе с PR и `headSha` сопоставляется со временем доставки в Recent Deliveries или с `webhook_events.received_at`.

Чего они не дают:

- Историю переходов `queued → running → publishing → …`: она по-прежнему видна только в SSE и в `run_actions` (§2).
- Доказательство связи с конкретной доставкой: совпадение по времени, PR и head остаётся косвенным.

**`delivery_id` в `RunSession` не добавляется, решение отложено (#112).** Причины: связи `webhook_events → runs` в БД нет; Run создаётся из состояния PR, и к одному Run могут вести несколько доставок (`labeled`, `check_suite`, `workflow_run`), а у Run от sweep и от rerun доставки нет вовсе. Поле потребовало бы миграции и правила, какая из доставок считается источником. Это отдельный объём: задача заводится, когда приёмке или поддержке понадобится точная связь «доставка → Run».

### 1.2 Очищенный прогон в API (#457)

Текст диффа и контексты прогона хранятся `RUN_DATA_RETENTION_DAYS` дней, по умолчанию **90**, от `finishedAt` прогона в терминальном состоянии (SD §10). Потом задача очистки стирает их и ставит `runs.data_purged_at`. Это видно только в `RunDetail` (`GET /api/runs/{id}`): булево поле `dataPurged`. В списке `GET /api/runs` и в ответах `rerun` и `cancel` его нет.

| Прогон | `dataPurged` | `summaryOnly` | `GET /api/runs/{id}/diff` |
|---|---|---|---|
| обычный | `false` | `false` | файлы с `patch` |
| summary-only | `false` | `true` | файлы с доступным `patch` |
| без файлов | `false` | как вычислен | `[]` |
| очищенный | `true` | как до очистки | те же файлы, у каждого `patch: null`; у прогона без файлов — `[]` |

После очистки вердикт, находки, счётчики серьёзности и `summaryOnly` не меняются. `/diff` очищенного прогона отвечает 200; 404 — только для несуществующего или недоступного прогона. `patch: null` сам по себе очистку не означает: так же выглядят бинарный и слишком большой файл. Очистку показывает только `dataPurged`.

---

## 2. Фазы внутри `running` и трейс `run_actions`

Фазы — D5 [техлид]: новых состояний нет, каждая фаза видна в инспекторе как запись `run_actions`. Таблицы описывают текущий worker после #435; отдельные пометки «цель #107» относятся к ещё не реализованным полям или фазам. Новый путь фиксирует принятый ответ и candidate postprocess в `running`, затем verifier decision и immutable final result/plan, после чего T8 атомарно пишет marker и переводит Run в `publishing`. Старые строки `run_actions` не переписываются: у исторических запусков возможны финальный `review.postprocess` и `llm.verify` при T8 без `review.finalize` и `review.publish_start`. Публикация и чтение результата поддерживают такие строки. Отображение marker и исторических попыток в UI отслеживается в [dmc-268-ui-t6#143](https://github.com/larchanka-training/dmc-268-ui-t6/issues/143).

| Фаза | `tool` | Состояние | Кто | Что делает | Checkpoint |
|---|---|---|---|---|---|
| снимок политики | `policy.load` | `running` | worker | открывает попытку, если ещё нет сохранённого `review.finalize`; закреплённые при enqueue версии, документы `.review/rules.md` и корневой `AGENTS.md` из `policy_base_sha`, defaults/model/prompt profiles; полный immutable snapshot по RULES_FORMAT_SPEC §7; для инкрементального Run проверка снимка и доступности coverage базы с сохранением проверенных `base_run_id`, `base_snapshot_digest` и `base_coverage_status` в записи `run_actions` (`policy.load`) текущего Run, а также in-place деградация допустимы только пока diff дельты не сохранён и candidate checkpoint отсутствует (независимо от номера попытки); если diff уже сохранён, но candidate checkpoint ещё нет, статус и digest базы восстанавливаются из этой записи `run_actions` без повторного обращения к базе, а при наличии candidate checkpoint работа идёт по закреплённому coverage v2 текущего Run; при отсутствии/повреждении закреплённой записи или coverage v2 — `failed/snapshot_integrity_error`), INC §6.5.1 шаг 4 | до следующих стадий |
| загрузка и фильтрация diff | `vcs.fetch_diff` — только пока снимок diff не сохранён, обычно в первой попытке | `running` | worker, `VcsProvider` | до чтения diff сверяет живой base/target branch PR/MR с закреплённым `base_sha` (GitHub) или `base_ref` (GitLab, Bitbucket): retarget до сохранения diff → `failed`/`pr_base_changed` без retry и без чтения diff (на GitLab сверка `target_branch` выполняется при каждом чтении MR и после сохранения diff, пока Run не дошёл до публикации), rerun закрепляет новый base (§5.2, `#237`); согласованные inventory/provider refs, DiffMap; optional empty-file mode proof только для added с поддерживаемым каноническим путём, previous_filename=None/old_path=null, нулевыми тремя counters, точным empty blob SHA, size=None/0 и patch=None/пустой строкой (точная сохранённая пустая обёртка допустима только при reload) — не более одного recursive tree-запроса на pinned head при кандидатах, cap 1 500 000 response bytes, без кандидатов ноль, дополнительных blob-байт для доказанных кандидатов ноль; unique exact path+SHA/type=blob/regular mode и nontruncated tree, иначе missing_patch/incomplete; локальный пропуск `unsupported_path` до ignore, проверка обоих путей rename/copy; исходный patch для UI сохраняется, запрещённый `review_patch=null`; сохранить VCS-only DiffMap и отдельную run-классификацию до любого выхода; оба триггера summary-only первыми (unknown inventory/relevant counters либо >3 000 counted allowed); затем полный пустой/только E без T/incomplete → T19; полный E/T с хотя бы одним T без incomplete → backend none; нет текста, есть incomplete и возможные E/T при known counters ≤3 000 → backend partial, summaryOnly=false (CVS §2.2) | после фазы |
| сборка контекста до conventions | `context.build` | `running` | worker, `ReviewContextStage` | уровни L1–L4 и при плане RAG — уровень RAG, бюджет и coverage, summary в trace. Результат передаёт snapshot-путь с закреплённым v4, v5, v7, v8 или v10 после #130 F1; активный legacy-путь использует только diff; с #168 ч.6 это единственная запись `context.build` в попытке — до conventions (TL-9). При `no_changes` / `all_changes_ignored` попытка заканчивается этой записью → T19; если `all_changes_ignored` вернула сама сборка, при включённом RAG за ней ещё пишется `context.rag`, и попытка заканчивается на нём. Сбой необязательной сборки пишет `{error}`, ревью продолжается с diff; ошибка политики, отмена и дедлайн прерывают попытку | после каждого уровня |
| кандидаты графа RAG v1 | `context.rag` — только при включённом тумблере RAG доступного репозитория GitHub или Bitbucket Cloud (у GitLab нет источника индекса, #97) | `running` | worker, `ReviewContextStage` (`OpenReviewIndex`) | до `context.build` этой стадии проверяет индекс и сборку не ждёт: `stale` — запрос обновления, живой `empty` — full с троттлингом, после TTL-очистки — повторное включение; пока сборка держит живой lease, ничего не запрашивает; `last_used_at` у `ready` и `stale` и при full сдвигает не чаще раза в час; при выключенном тумблере выходит до блокировки строки репозитория и не читает состояние; писателя строки репозитория ждёт не дольше 2 с (`lock_timeout`), таймаут — сбой проверки, а не дедлайн; строку состояния читает без блокировки и берёт `FOR UPDATE SKIP LOCKED`, только если есть что писать, решая заново под блокировкой ([SD §10](SYSTEM_DESIGN.md#review-full-throttle), CONTEXT_AND_VERIFICATION_SPEC §3.5). Запись — одна на попытку, сразу после `context.build` этой стадии: и после перехваченного сбоя сборки, и до пропуска `all_changes_ignored`, который вернула сборка; ошибка политики, отмена и дедлайн сборки обрывают попытку без записи; `started_at` и `duration_ms` — проверки индекса. У неготового индекса — `not_ready` с его статусом. Готовый и отставший индекс даёт сборке план RAG, только если закреплённая версия промпта run есть в наборе версий с секцией retrieved, иначе — `not_ready`, `prompt_version`; в наборе — `review.system` v5, v7, v8 и v10 (`RETRIEVED_PROMPT_VERSIONS`); старшую сид делает живым промптом при выкатке, у v7, v8 и v10 комментарии блоков RAG заменены метками, у v10 так же docstring и иные голые строки, а обычные строки, строки внутри более крупных выражений и текст JSX остаются видимыми (ADR 0001 §9, #498). Сбой проверки пишет `{error: {type, message}}`, ревью продолжается без RAG; для неожиданных исключений `traced_step`, `context.build`, gate `context.rag` и слота RAG пишут только тип и фиксированное сообщение `step failed (exception details withheld)` без текста исключения (DSN, SQL, секреты; #299 Ч.2). `PolicyError` сохраняет структурированный `diagnostic` и сообщение (RFS §9); `RunFailure` — `code` и собственное сообщение; ошибки публикации (`PublishError`) сохраняют `http_status` и собственное доменное сообщение. Ошибка политики, отмена и дедлайн при проверке прерывают попытку. С планом кандидатов выбирает сама сборка (`BuildReviewContext`, `ReverseEdgeSelector`), после L4 и до L2/L3: одно чтение графа, подтверждение на ревизии PR, omissions `rag_*` (CONTEXT_AND_VERIFICATION_SPEC §3.5); запись тогда — `used` со счётчиками слота. Сбой слота пишет `{error}` и оставляет слот пустым, L1–L4 и L2/L3 сборки не меняются; ошибка политики, отмена и дедлайн в слоте прерывают попытку, как в сборке ([ADR 0001](adr/0001-graph-rag-v1.md#10-трейс-и-коды)) | проверка индекса — своя транзакция до `context.build`; чтение графа — своя транзакция REPEATABLE READ READ ONLY внутри `context.build` |
| общие конвенции | `llm.call` — только при cache miss, затем `llm.repo_conventions` | `running` | worker | разрешённые исходники исключительно base; cache hit не вызывает LLM; cache miss вызывает LLM без проверки на отсутствие источников (цель #107 — без источников вызова нет, `conventions_not_applicable`, CVS §4.2); при чтении кэша политику проверяет ключ записи: `policy_key` другой политики — промах; `llm.repo_conventions` пишется при каждом прогоне conventions, при miss — в одной транзакции с записью кэша | перед вызовом |
| фиксация отправки | `context.manifest` — только snapshot-путь с закреплённым v4, v5, v7, v8 или v10 после #130 F2 | `running` | worker → LLM Gateway | final pre-send policy guard, точный manifest для conventions/review/verifier и каждого repair/fallback; запрет на незаписанные/исключённые sources; строка `context_manifests` и запись — в одной короткой транзакции до вызова; сбой записи фатален: вызова нет (`internal_error`) | перед каждым LLM-вызовом, кроме retry (он переиспользует строку) |
| ревью моделью | `llm.call` — **одна запись на фактический generation-вызов** (`primary` / `retry` / `repair` / `fallback`); на snapshot-пути (v4, v5, v7, v8, v10) сюда же относится `llm.call` верификатора (`operation: verification`) — после ответа ревью и детерминированных проходов Reflection Pass, только при непустом наборе кандидатов; и последним — `llm.call` агента «что изменилось» (`operation: change_summary`, #316), только на snapshot-пути, без `context.manifest`, по записи на каждый его отправленный вызов (§4.5) | `running` | worker → LLM Gateway (verifier — через `ReflectionPass`) | лимиты и downstream reserve §4.5; запись best-effort: сбой записи логируется, ответ провайдера не теряется. Запись manifest перед вызовом на snapshot-пути (`context.manifest`) — не best-effort: при её сбое вызова нет (`internal_error`). Попадание в кэш ответа модели пишет `llm.result_cache` (`source_run_id`, `source_call_id`, `source_manifest_id` принятого вызова) и не пишет `llm.call` ни для ревью, ни для верификации. Ответ, который не проходит `check_answer` текущего manifest, попаданием не считается | до вызова |
| принятый ответ | `llm.review_output` | `running` | worker | На snapshot-пути коммитит принятый валидный ответ вместе с приватным checkpoint по попытке: точный fitted context, candidates и manifest ID; диагностический action response может быть ограничен по размеру, полный ответ хранится отдельно. Операция хранит исходный принятый ответ ревьюера до промежуточной schema-очистки `summary` в `VerifiedReviewOutput`, тогда как итоговая авторская сводка `summary_from_result` (CVS §8.2) формируется позже на `review.finalize`. У текущего legacy prompt path запись возникает при финализации без candidate checkpoint; backend-only её не пишет. | до verifier |
| детерминированные проходы | `review.postprocess` | `running` | worker | На snapshot-пути записывает candidate IDs и причины отбрасывания в одной транзакции с принятым ответом, до verifier. Финальная фильтрация, coverage, verdict и backend summary входят в `review.finalize`; новый путь не пишет вторую финальную `review.postprocess`. Исторический прямой путь сохраняет прежнюю финальную запись при T8. | до verifier |
| смысловая проверка | `llm.verify` — snapshot-путь при непустом наборе кандидатов | `running` | worker, `ReflectionPass` | Verifier вызывается после committed candidate postprocess, вне DB-транзакции. Принятое решение пишется один раз в транзакции `review.finalize`; при нуле кандидатов вызова и action нет. | после verifier, до T8 |
| итог | `review.finalize` | `running` | worker | В короткой транзакции сохраняет поддержанные findings, coverage, backend summary, change summary (если агент вызывался), verdict и приватный immutable final result/publication plan; `llm.verify` (если есть) записан перед ним. Backend-only сохраняет явные null accepted-call IDs. Повтор использует сохранённый plan без второго reviewer/verifier и без нового final action. | до T8 |
| граница публикации | `review.publish_start` | `running → publishing` (T8) | worker | Один marker на попытку Run: ссылка/digest сохранённого final result, исходная и текущая попытки; в той же транзакции — state, lease и NOTIFY. Queue publish идёт после commit. Marker без `*.publish_review` означает, что provider action ещё не записан; после вызова провайдера появляется отдельная запись `github.publish_review`, `gitlab.publish_review` или `bitbucket.publish_review`. Повтор T8 не создаёт marker заново. | после final result, до provider |
| публикация | `github.publish_review` | `publishing` | publisher (MVP — consumer `review.publish` в worker) | восстановить/отправить immutable operation, сохранить remote receipts и check-run; одна запись на попытку публикации (`try`) | перед новым POST и после ответа |
| бейдж в описании | `github.pr_description_badge` | `succeeded` | тот же consumer, после commit публикации | одно чтение описания PR и не больше одной записи помеченного блока; отказ GitHub не меняет Run (#455, SD §8.2) | после успешной публикации, вне её транзакции |
| публикация GitLab | `gitlab.publish_review` | `publishing` | тот же consumer `review.publish` в worker | discussions MR: inline на новой стороне с `position` по CVS §9.5 (`new_line`, `old_line` для context, исходный `old_path` при rename, `line_code`/`line_range` для диапазонов из DiffMap) и одна сводка; идемпотентность — маркеры `findings_hash` (SD §8.4); check-run GitHub не вызывается; одна запись `run_actions` на цикл публикации (`try`) с `request`/`response` вокруг последовательности HTTP (#97, #171); между вызовами GitLab нет RunProvider checkpoint, в отличие от GitHub | вокруг цикла HTTP в одной записи |
| публикация Bitbucket | `bitbucket.publish_review` | `publishing` | тот же consumer `review.publish` в worker | inline comments и одна сводка по маркерам run/head/finding; не создаёт GitHub check-run. Контракт текущей записи — `{head_sha, findings_hash, review_event, inline_count, try}` → `{bitbucket_comment_id}` либо `{error: {http_status, message}}` | вокруг цикла HTTP в одной записи |
| смена движка | `engine.fallback` — цель #107, код пока не пишет | `running` | worker | событие, не фаза: deep → fast (§5.3) | — |

**Порядок попытки текущего worker** (inline `PublishReviewOutput` без очереди остаётся отдельным историческим путём):

После F2 новый run закрепляет активную версию review prompt (v4, с #350 — v5, с #498 — v7, с #318 — v8, с #498 Ч.4 — v10), если
репозиторий не закрепил собственную (`repositories.prompt_version_id`). Закреплённый v3
или ниже сохраняет legacy-путь: его порядок — пункты cache miss, cache hit и retry ниже;
snapshot-путь (v4, v5, v7, v8 и v10, `SNAPSHOT_REVIEW_PROMPT_VERSIONS`) описывают два отдельных пункта.

- cache miss (закреплённый legacy prompt, ≤ v3): `policy.load` → `vcs.fetch_diff` → `context.build` → [`context.rag`] → `llm.call…` (conventions) → `llm.repo_conventions` → `llm.call…` (review) → `llm.review_output` → `review.finalize` в `running` → `review.publish_start` в T8 → `github.publish_review…`, `gitlab.publish_review…` или `bitbucket.publish_review…` в `publishing`. Legacy prompt не имеет candidate checkpoint и verifier; сохранённые до #435 исторические трейсы могут содержать финальный `review.postprocess` в T8 без нового marker.
- cache hit conventions: тот же путь без первой группы `llm.call…`; модельный cache hit review/verifier пишет `llm.result_cache` вместо соответствующего `llm.call`.
- retry с сохранённым diff: без `vcs.fetch_diff`; принятый candidate checkpoint переиспользуется без второго reviewer call. Если `review.finalize` уже committed, повтор использует сохранённый plan и сразу пробует T8 без reviewer/verifier/VCS. Marker содержит текущий `attempt` и `source_attempt` final result; stale claim не может перевести новый attempt в `publishing`.
- snapshot-путь (v4, v5, v7, v8, v10), cache miss: `policy.load` → `vcs.fetch_diff` → `context.build` → [`context.rag`] → `context.manifest` → `llm.call…` (conventions) → `llm.repo_conventions` → `context.manifest` → `llm.call…` (review) → `llm.review_output` → candidate `review.postprocess` (оба committed в `running`) → при непустых кандидатах `context.manifest` → `llm.call…` (verifier) → `llm.call…` агента «что изменилось» (`operation: change_summary`, без manifest; если вызов отправлен) → `llm.verify` → `review.finalize` (оба committed в `running`) → `review.publish_start` в T8 → `github.publish_review…`, `gitlab.publish_review…` или `bitbucket.publish_review…` в `publishing`. При нуле кандидатов verifier manifest/call/action отсутствуют. `context.manifest` пишется перед новым вызовом, retry переиспользует его строку; cache hit не создаёт новый provider call.
- Повтор после candidate checkpoint восстанавливает показанные файлы, блоки и метаданные PR из принятого reviewer-вызова и продолжает с verifier без повторного `llm.review_output` или candidate `review.postprocess`. Изменение title/labels/description/draft само по себе не заменяет принятый ответ. Если показанный контекст или вход фильтрации уже нельзя восстановить, новая попытка вызывает reviewer заново и пишет отдельный checkpoint по `(run_id, attempt)`; запись прежней попытки не меняется. Повтор после `review.finalize` использует готовый план и пишет только `review.publish_start` перед публикацией.
- snapshot-путь (v4, v5, v7, v8, v10), backend none и no-text partial без вызовов модели (#130 F5, #497 ч.3): `policy.load` → `vcs.fetch_diff` → `context.build` (`status: no_reviewable_text`, coverage `none` или `partial`) → `review.finalize` в `running` → `review.publish_start` в T8 → `github.publish_review…`, `gitlab.publish_review…` или `bitbucket.publish_review…`; принятые LLM-call IDs явно null.
- skip (`no_changes` / `all_changes_ignored`, включая доказанный empty-only/binary-only при полном inventory): попытка заканчивается на `context.build` до conventions, затем `skipped` (T19); если `all_changes_ignored` вернула сама сборка, а не проверка до неё, после `context.build` при том же условии ещё пишется `context.rag`.
- summary-only (больше 3 000 разрешённых строк, неполный список файлов или нет проверяемых файлов на legacy-маршруте; на snapshot path после #130 F5, #497 ч.3 и #585 ч.1 `no_reviewable_files` не возникает — truncated patch с сохранившимися строками идёт в обычное ревью и L1, а остальное без текста — в no-text partial выше; для инкрементального Run лимит 3 000 строк и полнота инвентаря проверяются по коммит-дельте на T1, поэтому в `context.build` по дельте проверяется только `no_reviewable_files`): stage останавливается до RAG, conventions, review и verifier. Trace: `policy.load` → `vcs.fetch_diff` → `context.build` (`status: summary_only`, `reason: diff_too_large | diff_inventory_incomplete | no_reviewable_files | no_changes | all_changes_ignored`, coverage partial) → `review.finalize` → `review.publish_start` → provider `*.publish_review`; `llm.call` и `llm.review_output` отсутствуют. Ровно 3 000 строк при полном inventory остаётся обычным review. На legacy-маршруте (≤ v3) изменение только с `unsupported_path` (даже больше 3 000 строк) не срабатывает по порогу и не даёт досрочный стоп: `context.build` записывает `status: summary_only`, `reason: no_reviewable_files` и `reviewable_lines: 0` (`coverage` partial, без пометки стопа), а попытка идёт дальше и модель вызывается.
- `tool` у `llm.call` стадию не различает: определяйте conventions, review, verifier или агент «что изменилось» по `request.operation` (`conventions | review | verification | change_summary`), а не по позиции записи. При возобновлении с verifier первый `llm.call` после `llm.repo_conventions` может быть вызовом verifier; при возобновлении с сохранённого `review.finalize` попытка пишет только `review.publish_start` до действий провайдера. В `run.step` для `llm.call` дополнительно `llmOperation: conventions | review` (#170 ч.2); `verification` и `change_summary` в SSE не попадают. Legacy `stage` в таблице ниже — цель #107. Записи `llm.call` best-effort: при сбое записи вызов остаётся без строки.
- `attempt` в NOTIFY/SSE — `runs.attempt` в момент вставки строки (#170 ч.2). `llm.call.request.attempt` берётся из claim (T4); `llm.review_output`, candidate `review.postprocess`, `llm.verify` и `review.finalize` закрепляют attempt записи. Их сохранённый checkpoint/result может принадлежать исходной попытке и переиспользоваться позднее. `review.publish_start.request.attempt` — текущий claim, `source_attempt` — попытка, сохранившая final result. Worker/cancel/attempt guards проверяются под lock в четырёх транзакциях `_claimed` (`store_review_output.py:277` checkpoint кандидатов до verifier, `:308` resume_finalized, `:463` review.finalize, `:482` review.publish_start при T8); для GitHub после сохранения diff `guard.head_current` исключается из `_claimed` целиком (для GitLab и Bitbucket проверка актуальности головы сохраняется во всех четырёх точках); поздняя запись старой попытки не проходит.
- `try` у `github.publish_review` / `gitlab.publish_review` / `bitbucket.publish_review` — счётчик цикла публикации, а не попытка Run.

**Цель #306 для инкрементального Run:** T1 проверяет полноту и лимит 3 000 строк по compare-дельте. `context.build` решает D-13 (`no_reviewable_files`) и D-14 (`no_changes` / `all_changes_ignored`) по закреплённому scope дельты; при активных дефектах базы D-14 идёт через `NoModelAnswer` к `succeeded` с удержанным вердиктом, при чистой базе — T19/`skipped`. Технический исход `NoReviewableText` тоже наследует активные находки. Полный PR-снимок и coverage имеют одинаковые digest и scope во всех последующих стадиях. Обработка возврата пути к базе — [INC §6.4.3](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md#643-снятие-противоречия-с-t15-разрешение-публикации-на-устаревшей-голове).


Текущий ограниченный контракт #213, отдельно от будущих фаз:

В #213 ограниченная внутренняя coverage хранится в существующих snapshots и JSON
`context.build`/`review.finalize` (в старых строках — `review.postprocess`), с привязкой к head, raw DiffMap digest и
snapshot digest; списки ограничены 20 безопасными элементами при точных counts.
В окне причин каждая причина с именем сохраняет первое имя, затем идут остальные
имена, затем причины без имени: по этому окну чеклист Executive summary называет
файлы (CONTEXT_AND_VERIFICATION_SPEC §8.2).
Точный fully reviewed count опирается на полный доверенный набор changed patches,
а не на первые 20 элементов диагностики: повторный пропуск уже непроверенного
файла не уменьшает count снова. Этот внутренний набор не сериализуется;
диагностические списки остаются bounded, ignored имена не раскрываются.

Внутренний `checked_paths` #170 — пути с сохранённым review_patch != null
(пустая строка тоже входит). Этот набор обозначает доступные текстовые входы,
а не доказывает fully reviewed coverage #213: её точный счётчик берётся из
доверенного покрытия после fit. При partial путь доступного входа может быть
перечислен, хотя fully reviewed count равен 0; coverage остаётся partial, а
при пустых/info findings verdict=null. Supported blocking/attention сохраняются.
Для списка путей overview сначала проверяется канонический поддерживаемый путь.
При classification_unavailable либо наличии ignored exclusions все имена
консервативно скрываются; иначе packer #170 выводит целые пути в бюджете 4 000
Unicode-символов и строку «… и ещё N файл/файла/файлов». Это отдельный бюджет:
ограничение 20 элементов относится к coverage diagnostics, а не к body path list.
Перепаковка через run_url/overflow footer сохраняет backend summary, coverage и
severity threshold; она не возвращает raw model summary и не делает partial clean.

Закреплённый policy_base_sha (= Run.base_sha) не заменяется живым base; фактический diff_old_sha
хранится отдельно и не подменяется policy_base_sha. Контекст и restore используют
одну достоверную durable identity; восстановление — application-решение над
реальными сохранёнными входами, без фиктивных provider locator/meta.
Выбирается новейшая context.build с явной coverage classification; последующие
prompt-only записи (их писали только попытки до #168 ч.6) её не заслоняют, невалидная
новая classification не
возвращает старый clean. Referenced response body принадлежит тому же run.

Итог учитывает точный контекст после ignore и единственного fit_review_context
в GatewayReviewModel перед отправкой провайдеру. Omitted или prefix-truncated
разрешённый changed patch даёт
review_input_incomplete/partial; такой файл исключается из fully reviewed count.
Потеря только вспомогательного контекста не означает пропуск changed patch.
Потеря changed patch на внутренней границе модели учитывается, даже если
внешний контекст не изменился. Эти доверенные факты сохраняются через обе
ветки возврата reflection до финализации и публикации без расширения
LLM ReviewOutput. Технические drops (`unknown_path`, `line_absent`,
`cross_hunk_range`, `anchor_not_visible`, `evidence_not_shown`) и verifier
`insufficient_context` также понижают coverage до partial; benign drops
(`lint_pattern`, `duplicate`, `severity_threshold`, `contradicted`, `ignored_file`,
а также `insufficient_context` внутри уже помеченного `summary_only`)
сами по себе coverage не понижают.

После #130 F1 worker собирает Reflection Pass; F2 seed активировал
`review.system:v4`, а после #350 новые runs закрепляют общий v5, после #498 — v7, после #318 — v8, после #498 Ч.4 — v10. Snapshot-путь выбирается по
закреплённому v4, v5, v7, v8 или v10; runs с v3 или ниже, созданные до F2 seed либо с pins до 0039,
сохраняют legacy-путь без verifier. Адаптер ревью
выполняет fit/guard/manifest один раз: snapshot-ответ `ReviewReply` несёт
фактический fitted context и manifest принятого вызова, legacy — mapping.
В обоих ответах факт потери changed patch передаётся доверенным внутренним
carrier, сохраняется после unwrap и обеих веток Reflection Pass; JSON/schema
ответа модели не расширяются. Run-owned проекция `file_omissions` реализована (#236,
`app/modules/reviews/application/file_omissions.py`) и сохраняется до любого раннего выхода;
остальной полный #107 (единый `FinalReviewResult`-DTO) не объявляется реализованным этим стыком.
Coverage понижается до summary/effort/verdict/body и сохранения
postprocess outcome. Supported blocking/attention сохраняются при partial;
пустые/info findings дают null. Complete допускается только без причин неполноты;
оба читателя сохранённого результата/coverage проверяют этот инвариант.

Старый action без достоверной classification использует unavailable/partial
fallback: counts-only, без имён потенциально ignored файлов. Валидные ignored
классификации также раскрывают только counts. Inline legacy без coverage
получает unavailable/partial, не complete/clean. Прямой legacy-вызов
FindingsPostProcessor.process с coverage=None также получает
classification_unavailable/partial до summary/body, без clean по отсутствию данных.
Повреждённый сохранённый JSON даёт warning с run_id без raw JSON, путей или
секретов; ожидаемое отсутствие записи само по себе не предупреждение. Оба
читателя используют общий валидатор status/count invariants; restore считает
snapshot digest один раз. StoreReviewOutput явно отклоняет отсутствующий backend
summary до записи/commit/очереди, независимо от Python -O.
Для none тело review и check-run
одинаково сообщают «нет доступных для анализа изменений».

В публичных detail/latest-run для всех состояний кроме SUCCEEDED summary=None и
saved_result=None; fallback не синтезируется заранее, latest-run batch читает
результаты только succeeded. Это gate публичного caller, не общего loader:
внутренний PUBLISHING recovery может читать доверенный finalized result для
сохранения исходных event/body/verdict. Существующие nullable поля API не меняются.
Для исторического succeeded без достоверного результата API может показать
fallback/null, тогда как ранее опубликованное GitHub-тело остаётся прежним;
историческая перепубликация не выполняется.

Нового публичного coverage DTO, LLM-полей или result_id нет. Приватные
`review_candidate_checkpoints` и `final_review_results` хранят данные для
возобновления, публикации и recovery; они не добавляют публичных полей API.
Run-owned проекция `file_omissions` реализована (#236); полный #107 остаётся целевым.
Zero-LLM lifecycle none активен на snapshot path с #130 F5; legacy (≤ v3) для того же
inventory по-прежнему вызывает модель. Zero-LLM no-text partial активен на snapshot path
с #497 ч.3; legacy (≤ v3) публикует тот же набор как summary-only `no_reviewable_files`.

**Связанные issues PR (#433 Ч.1, только GitHub).** Код и таблица готовы, воркер начнёт вызывать этап в #433 Ч.2 (тогда же подключатся настройки `LINKED_ISSUES_*`, `checkpoint` прогона и `.env.example`).
`CollectLinkedIssues` (`app/modules/reviews/application/linked_issues.py`, адаптер
`HttpGitHubLinkedIssuesProvider`) собирает ссылки из описания PR (`#N`, `owner/repo#N`,
URL GitHub `/issues/N`) и GraphQL `closingIssuesReferences`. Проверяются только issues
(не PR) в репозиториях, доступных той же установке App; issue приватного репозитория не
попадает в ревью публичного PR, а публичный issue из чужого репозитория попадает в снимок,
так как установка App может его прочитать. Лимиты задаются настройками `LINKED_ISSUES_MAX_COUNT=3` и
`LINKED_ISSUES_MAX_BODY_BYTES=8192` (UTF-8 обрезка с маркером `\n\n[truncated]`).
Каждый запрос идёт через `checkpoint` и классификацию сбоев §5.2; недоступные репозитории,
`301`/`403`/`404`/`410`/`451` и PR пропускаются с записью в лог. Снимок фиксируется на первой попытке в отдельной
таблице `run_linked_issues` (`run_id` PK/FK → `runs.id` с `ON DELETE CASCADE`, JSONB `issues`,
`created_at`; `ON CONFLICT DO NOTHING`): повторная попытка читает снимок без запросов к GitHub.
В отличие от `summary_only`-строк `context_payloads`, `run_linked_issues` очищается для всех
устаревших прогонов по `RUN_DATA_RETENTION_DAYS` (#457) и при удалении workspace (#551).
Промпт и категория находок `scope` добавляются отдельными частями (#433 Ч.2–Ч.3).
Summary-only с нулём вызовов модели — текущий жизненный цикл, не будущий:
стадия останавливается до RAG, conventions, ревью и verifier и публикует
`NoModelAnswer`; coverage partial, verdict null. Если обязательные блоки (system, policy,
service defaults) вмещаются в `send_budget` ревью и соблюдён mandatory-бюджет verifier, но после отбора
`fit_review_context` не вмещается ни один проверяемый файл или возникает
`llm_context_overflow` ревью-вызова, модель повторно не вызывается (при 0 вместившихся файлов
запрос провайдеру не уходит): ревью-вызов деградирует в публикацию `NoModelAnswer` без вызова
verifier и `change_summary` (#461 Ч.1). Непроверенные пути помечаются `review_input_incomplete`
в `finalize_run_coverage`, `coverage` становится `partial` (или `none` для legacy-прогона без
проверяемых файлов), `verdict = null`, `runs.state = succeeded` (`runs.error_code = null`),
check-run — `neutral`, а тело ревью перечисляет пропущенные файлы и причину по-русски. Для целевого инкрементального Run #306 это правило уточняется: D-13 с чистой базой сохраняет `null`, а активные подтверждённые дефекты базы удерживают `blocking` или `attention` даже при summary-only / technical-only; пустая или исключённая дельта с чистой базой остаётся T19/`skipped`.

**Текущий snapshot-путь после #435** (один `context.build` до conventions): `policy.load → vcs.fetch_diff → context.build → [context.rag] → [llm.call… conventions] → llm.repo_conventions → llm.call… review → llm.review_output → candidate review.postprocess → [llm.call… verifier → llm.verify] → review.finalize → review.publish_start (T8) → github|gitlab|bitbucket.publish_review`. Verifier блок условный по числу кандидатов; backend-only идёт от `context.build` к `review.finalize` без модели.

Существующие имена `llm.review_output`, `llm.repo_conventions` сохраняются. Принятый reviewer response — checkpoint для возобновления с verifier, но не разрешение на публикацию. Публичный loader читает проекцию action `review.finalize`; приватный `FinalReviewResult` хранит immutable result/plan для publisher и recovery. Retry публикации не вызывает модель. Снимки/manifest/result фиксируются короткими транзакциями с проверкой lease; ни одна транзакция не охватывает сеть.

Summary-only определяется после ignore: **более 3 000 добавленных и удалённых
разрешённых строк**; ровно 3 000 допускает обычное review. Неполный список
файлов — `diff_inventory_incomplete`, остаток без проверяемых файлов на legacy-маршруте —
`no_reviewable_files` (на snapshot path, v4+, после #497 ч.3 и #585 ч.1 `no_reviewable_files`
не возникает: truncated patch с сохранившимися строками идёт в обычное ревью и L1,
остальное без текста — в no-text partial выше). Стадия
останавливается до RAG, conventions, ревью и
verifier. Trace: `policy.load` → `vcs.fetch_diff` → `context.build` →
`review.finalize` → `review.publish_start` → `github.publish_review…`, `gitlab.publish_review…` или `bitbucket.publish_review…`.
Записей `llm.call` нет. Итог succeeded,
summaryOnly=true, coverage partial, verdict=null, check-run neutral для полного Run; инкрементальный Run #306 удерживает вердикт активных находок базы по INC §6.8 и оценивает пороги по дельте. Исходный
patch для UI сохраняется, review_patch=null. Это отличается от T19 с достоверно
пустым/исключённым scope (CVS §2.3).

Канонические классификация и исходы —
[CONTEXT_AND_VERIFICATION_SPEC §2.2](CONTEXT_AND_VERIFICATION_SPEC.md#22-порядок-операций),
критерии и хранение причин — §9.2. Порядок: изоляция unsupported_path/identity_unresolved
→ маски/generated → доказанные binary/empty_file → остальные пропуски.
Доказанные binary/empty_file по CVS §9.2 — E: binary-only/empty-only дают T19,
binary/empty_file + код сами по себе не снижают coverage. Непрочитанный oversized blob без независимого binary
proof — too_large/T; GitHub-удаление без blob/proof — missing_patch/incomplete. Маска/generated
побеждает too_large только при достоверных путях; безопасный alias не отменяет изоляцию.

В целевом #107 T (unsupported_path, identity_unresolved, too_large, unsupported_change)
не входят в порог 3 000 строк; исходные counters сохраняются отдельно, неизвестные
null, не 0. Они дают partial при анализе другого текста или summary-only при
превышении порога оставшегося scope. При полном inventory, хотя бы одном T и
остальных записях только E/T worker сохраняет backend none: 0 LLM, findings=[],
verdict=null, затем T8/T14 → succeeded/neutral; это не T19 и не summaryOnly.
На snapshot path (v4, v5, v7, v8 или v10) этот маршрут построен с #130 F5: после проверки T19 и до RAG и
сборки контекста stage пишет `context.build` со `status: no_reviewable_text` (таблица ниже)
и строку `context_payloads`; conventions, ревью и verifier не вызываются, проверки бюджета
verifier нет, `llm.review_output` не пишется; trace — `policy.load → vcs.fetch_diff →
`context.build → review.finalize → review.publish_start → github|gitlab|bitbucket.publish_review`, review — COMMENT.
Legacy (≤ v3) по этому маршруту не идёт и вызывает conventions и ревью: unsupported_path и
identity_unresolved там остаются incomplete (partial), too_large и unsupported_change дают
none с вызовом модели, как с #283. `too_large` не входит в порог 3 000 counted allowed строк
(CVS §2.2–§2.3), поэтому такой файл вместе с соседними строками кода идёт в обычное
ревью этих строк с coverage partial, а отдельно при полном inventory даёт backend none.
Обычный missing patch или неполный inventory не разрешают эту ветку.
Если нет анализируемого текста, есть incomplete (возможно E/T), inventory полный,
relevant counters известны и counted allowed ≤3 000, целевой исход — backend partial:
summaryOnly=false, findings=[], verdict=null, reviewed_changed_lines=0; исходная
неизвестная статистика остаётся null. На snapshot path (v4+) маршрут построен с #497 ч.3:
после обоих триггеров summary-only stage пишет `context.build` со `status: no_reviewable_text`
и coverage partial, как в маршруте none выше; legacy (≤ v3) публикует этот набор как
summary-only `no_reviewable_files`, coverage partial, 0 LLM. Затем
T8/T14 → succeeded/neutral. Оба
триггера summary-only имеют приоритет: unknown inventory/counters или >3 000
counted allowed, в том числе missing-patch-only 4 000 строк. Все backend-ветки
пишут `context.build`, сохраняют pins и below_severity_threshold_count=0,
обходят conventions/reviewer/verifier и идут в общий review.finalize/publication plan; T19 завершает
попытку без публикации. Классификация сохраняется до любого выхода, включая T19.

| `tool` | `request` (JSONB, только метаданные, ≤ 64 КБ) | `response` |
|---|---|---|
| `policy.load` | `{policy_base_sha}` | `{policy_snapshot_id, policy_base_sha, policy_digest, documents: [{path, presence, bytes, lines}], ignore_patterns, ignore_digest}`; `ignore_patterns` — число масок; содержимое документов в trace не пишется — оно в снимке политики; сбой — `{error: {type, message}}`; ошибка политики добавляет `diagnostic` с полями RULES_FORMAT_SPEC §9 |
| `vcs.fetch_diff` | `{pr_number, head_sha, base_sha}` | `{files: [{filename, status, additions, deletions, too_large}], total_lines, summary_only}`; `total_lines` — сумма `changes` всех сохранённых файлов, включая исключённые ignore, — это не счётчик порога summary-only; патчи не дублируются — они в снимке (Р-15); сбой — `{error: {type, message}}`; ошибка политики добавляет `diagnostic` с полями RULES_FORMAT_SPEC §9 |
| `context.build` — до conventions | `{head_sha, policy_snapshot_id}` | `{status, reason, diff: {digest, files, diff_old_sha, file_list_complete, incomplete_reasons?, pr_base_sha?}, reviewable_lines, ignored_files, levels_present, blocks_by_level, tokens_by_level, tokens_by_role, tokens_used, imports, omissions, blocks, coverage, degraded_error_codes?}` — `degraded_error_codes?` содержит коды бюджета Bitbucket (`bitbucket_request_budget_exceeded` / `bitbucket_response_budget_exceeded`) и пишется только при деградации необязательного контекста; `reason` равен `tree_unavailable` при недоступном дереве (в том числе при локальном бюджете необязательного чтения) и `budget` при усечении L1 бюджетом токенов; эти значения общие для GitHub, GitLab и Bitbucket; `coverage` является bounded internal classification #213, сохраняемой и при сбое optional enrichment; остальные поля — счётчики и диапазоны источников, текст блоков не пишется; за первыми 200 блоками diff-файлов в `blocks` идут блоки слота RAG `{level, role, path, side, revision, ranges, representation, tokens, reason}`, каждый с ревизией своей стороны, а уровень `RAG` входит в `levels_present`, `blocks_by_level`, `tokens_by_level` и `tokens_used`; `tokens_by_level` и `tokens_by_role` — токены блоков по уровню и по source role, доля RAG — роль `retrieved_excerpt` (#145); `omissions[].diagnostic_path` — исходное имя провайдера у файла, изъятого картой диффа (`unsupported_path`, `identity_unresolved`), экранированное обратимо: `\` удваивается, управляющие и форматирующие символы, суррогаты и разделители строк и абзацев становятся `\xNN`, `\uNNNN` или `\UNNNNNNNN`, остальные символы, в том числе кириллица, сохраняются; до 1 024 символов экранированного текста, при обрезке — плюс `…`; обрезка проходит между символами имени и, в отличие от экранирования, необратима (CONTEXT_AND_VERIFICATION_SPEC §9.1); при `no_changes` / `all_changes_ignored` до сборки — `{status, reason, diff: {digest, files, pr_base_sha?}, ignored_files, blocks: [], coverage?}`; при `no_reviewable_text` (snapshot path, полный inventory только из T и E, #130 F5) до сборки — `{status, reason, diff: {digest, files, diff_old_sha, file_list_complete, incomplete_reasons?, pr_base_sha?}, ignored_files, blocks: [], coverage}`, а при досрочном стопе summary-only (#313, #627) — те же поля и явная метка `summary_only_stop: true` (по ней отличают стоп от ответа сборщика `status: summary_only` на legacy-пути); `ignored_files` — число исключений E, `diff_old_sha` нужен публикации, чтобы восстановить карту и coverage; `diff.incomplete_reasons` (непустой список значений `IncompleteReason`: `file_count_mismatch`, `unknown_line_counts`) пишется только при непустом `diff_map.incomplete_reasons`; если ключа нет (включая строки до #616), публикация восстанавливает причины по эвристике из `file_list_complete` и `unknown_line_counts`; `pr_base_sha` — живая база PR, только когда она отличается от закреплённой `Run.base_sha` (ретаргет после сохранения диффа): карта диффа, merge base и политика остаются на закреплённой базе, а `pr_base_sha` не входит ни в DiffMap, ни в его digest, ни в `incomplete_reasons`; ретаргет всё равно может дать `file_count_mismatch`: живой `meta.files_changed` сравнивается с файлами закреплённой базы, тогда `file_list_complete=false` и контекст summary-only, а причина видна только как `diff.pr_base_sha` в trace; сбой optional enrichment — `{error: {type, message, code?}, coverage, diff: {digest, diff_old_sha, pr_base_sha?}}`: `code` — код `RunFailure`, пишется только для него; classification и pinned digest сохраняются; `diff.pr_base_sha` добавляется только при фактическом retarget, как на успешном пути; ошибка политики добавляет `diagnostic` с полями RULES_FORMAT_SPEC §9. Тот же ответ сохраняется в `context_payloads` (`schema_version` 2; строки до #168 ч.6 — 1, summary чтения входа промпта): одна строка на run, повтор её перезаписывает; при `no_changes` / `all_changes_ignored` и при перехваченном сбое сборки строка не пишется, и повтор с таким сбоем оставляет строку прошлой попытки; сбой записи и отозванный origin прерывают попытку до conventions |
| `context.rag` | `{index_status, indexed_commit_sha, default_head_sha, stale}`; `default_head_sha` — цель индекса (`target_commit_sha` строки состояния: HEAD default branch, для которого индекс строится, или `null`), `indexed_commit_sha` — только у готового и отставшего индекса, `stale` — `index_status = stale`; при сбое проверки все четыре ключа `null` | без плана RAG — `{outcome: not_ready, reason, error_code?}`: `reason` — статус индекса (`empty`, `building`, `failed`) или `prompt_version` у готового и отставшего без секции retrieved в закреплённой версии промпта; `error_code` — только при `failed`, код отказа строки состояния (`archive_unsafe` или `limit_exceeded:*`); сбой проверки — `{error: {type, message}}`. С планом RAG (готовый или отставший индекс и версия промпта с секцией retrieved) ответ даёт сборка: `{outcome: used, candidates: {found, confirmed, dropped}, tokens}` — только счётчики, без путей; `tokens` — токены блоков слота. `dropped` — «причина → число», только ненулевые из `rag_candidate_missing`, `rag_edge_unconfirmed`, `rag_limit`, `source_read_failed`, `excluded`, `old_revision_unknown`. `found = confirmed + Σdropped`: кандидат считается один раз — подтверждён или отброшен по одной причине; в `dropped` входят и цели графа сверх 200 (`rag_limit`, одна на цель) и файлы-источники битых ссылок без извлечения на `diff_old_sha` (один на файл). Кандидат остаётся в `confirmed`, когда его место уже показывает L4 или место не вошло в слот: места сверх третьего и не поместившиеся в слот — omission `rag_limit` с путём, не `dropped`; место, текст которого не совпадает строка в строку с его диапазонами, — omission `rag_candidate_missing` с путём, тоже не `dropped`. Если определение удалённого экспорта битой ссылки не читается на `diff_old_sha` (или его границы комментариев/строк недостоверны при скрытии), место на `head_sha` всё равно показывается без этого определения, а в `context.build` пишется omission (`source_read_failed`, `rag_limit` или `rag_candidate_missing`) с путём определения (не `dropped`, #299 Ч.3; при отсутствии `diff_old_sha` кандидат уже отбрасывается с `old_revision_unknown`). Сборка вернулась до слота — `{outcome: used, reason, candidates: {found: 0, confirmed: 0, dropped: {}}, tokens: 0}`, `reason` — причина возврата: `diff_inventory_incomplete`, `no_changes`, `all_changes_ignored`, `no_reviewable_files`, `diff_too_large`, `budget` (L1 урезан бюджетом), `tree_unavailable`. Чтение графа нашло индекс непригодным — `not_ready` со свежим статусом (`error_code` при `failed`; тумблер, выключенный после проверки, или очистка — `empty`). Сбой слота — `{error: {type, message}}`. Перехваченный сбой сборки — `{outcome: used, reason: context_build_failed}` без `candidates` и `tokens`. Блоки RAG входят в checkpoint кандидатов/manifest (CONTEXT_AND_VERIFICATION_SPEC §7.4): их записывает manifest каждого вызова с секцией retrieved (`context.manifest`). У RAG нет собственного checkpoint: повтор до финализации может записать новый `context.rag`, хотя принятый candidate checkpoint переиспользуется без reviewer call; после committed final result повтор сразу идёт к T8. Пути исключённых ignore кандидатов и код не пишутся |
| `llm.call` — conventions, ревью, verifier и агент «что изменилось» | `{kind: primary \| retry \| repair \| fallback, model, call_no, attempt, timeout_s, prompt_version_id, rule_version_id, input_tokens_estimate, paid_metadata_error?: true, operation?: conventions \| review \| verification \| change_summary}`; optional `fx` — при использовании курса (§4.5); на snapshot-пути (v4, v5, v7, v8, v10) после #130 F2, ещё `call_id`, `stage: conventions \| review \| verification` (повторяет `operation`), `policy_snapshot_id` и `manifest_id` (`null` только у gateway без хранилища manifest — тестовые композиции; worker подключает его в `build_gateway`); у legacy-вызова и у вызова агента (`change_summary`: без manifest, `prompt_version_id: null`) этих ключей нет | raw ответ либо `{error: {class, http_status, message}}`; вызов, отклонённый шлюзом на следующем ключе после отправки на ранний (ротация на 401/403/429), пишет здесь `class` отказа (`deadline_exceeded`, `verification_deadline_exceeded`) и `http_status: null`, записи в `usage_events` нет; отказ до первой отправки строки не пишет; у verifier хранится только разрешённое (#130 F1-7, fail-closed): на верхнем уровне — метаданные провайдера (`id`, `object`, `created`, `model`, `provider`, `system_fingerprint`, `usage`), в каждом choice — `index`, `finish_reason` и `message` из `role` и текста ответа; текст — допустимый ответ verifier без `decisions[].reason` (`candidate_id`, `status`, `evidence_refs`, `requirement_refs`), любой другой скрыт целиком; токены/стоимость — `usage_events`; raw содержимое остаётся диагностикой; публичный summary строится backend по findings и coverage (новый итог — `review.finalize`, исторический — `review.postprocess`) |
| `llm.result_cache` — попадание в кэш ответа ревью или верификатора | `{operation: review \| verification, cache: "hit", source_run_id, source_call_id, source_manifest_id}`; `source_call_id` и `source_manifest_id` — принятый вызов прогона-источника, `null` если у того вызова не было manifest | `{}` |
| `llm.repo_conventions` | `{}`; `policy_base_sha`, `policy_snapshot_id`, `cache_key` — цель #107, код пока не пишет | `{files: [{path, relevance}]}` — пути изменённых файлов, которые получает ревью (без исключённых ignore и пропущенных); при cache miss `relevance` из ответа модели (первые 100 путей), иначе типовой текст; `provenance`, `cache_status` — цель #107, код пока не пишет; источник всегда base |
| `context.manifest` — только snapshot-путь с закреплённым v4, v5, v7, v8 или v10 после #130 F2 | `{call_id, stage, policy_snapshot_id, diff_snapshot_id}`; `diff_snapshot_id` пока всегда `null` | `{manifest_id, digest, block_count, input_tokens, tokens_by_role}`: `digest` — SHA-256 канонического JSON блоков, `input_tokens` — оценка входа вызова закреплённым счётчиком, `tokens_by_role` — токены блоков manifest по source role после fit, закреплённым счётчиком (R19); блоки, которые сборщик manifest не считает, в сумму не входят. Блоки секции retrieved (#144) — роль `retrieved_excerpt`, токены отрендеренной выдержки: у review — блоки, которые секция показывает после fit, у verifier — только те, на которые ссылаются кандидаты (CONTEXT_AND_VERIFICATION_SPEC §5.1, §5.2); секция retrieved есть только у v5, v7, v8 и v10 (`RETRIEVED_PROMPT_VERSIONS`), поэтому у run на v4 этой роли в `tokens_by_role` нет; пишется перед каждым вызовом провайдера, кроме retry (он переиспользует строку), в одной короткой транзакции со строкой `context_manifests`; сбой записи — вызова нет (`internal_error`). Точные блоки — в `context_manifests`; строка ссылается на снимок run (`policy_snapshot_id`, FK на `run_policy_snapshots.snapshot_id`) и хранит идентичности CVS §5.1: `rendered_messages_sha256` — SHA-256 канонического JSON точных сообщений вызова по порядку, `prompt_checksum` — checksum промпта стадии из закреплённых prompt bindings, `model_profile_version` — SHA-256 канонического JSON закреплённого execution profile снимка (меняется с любой закреплённой моделью, маршрутом или версией счётчика, на retry тот же) |
| `llm.review_output` | Snapshot: `{attempt, checkpoint_id, digest, accepted_call_id}`; legacy prompt без candidate checkpoint: `{attempt}`. На snapshot-пути полный accepted output, candidates и fitted context находятся в приватной attempt-keyed строке; diff не входит в request. Legacy-путь такой checkpoint не пишет | Нормализованный ответ модели в диагностическом action, с возможным ограничением размера; на snapshot-пути полный валидный ответ остаётся в приватном checkpoint. Backend-only action не пишет |
| `review.postprocess` | Snapshot candidate: `{attempt, checkpoint_id, digest, phase: candidate}` | `{candidate_ids, dropped: [{index, drop_reason}]}`; коммитится вместе с `llm.review_output` в `running` до verifier. Историческая финальная T8 запись имеет request `{min_confidence, max_inline, severity_threshold}` (`max_inline` и `severity_threshold` — пара Run, у Run с NULL-парой — значения Repository на момент обработки) и response с inline/body-only counts, verdict, coverage, severity_counts, findings_hash и backend summary; новый путь итог в этой записи не пишет |
| `llm.verify` — snapshot-путь при непустых кандидатах | `{candidate_ids, accepted_call_id, manifest_id, attempt}`; manifest ID может быть null в тестовой композиции | `{decisions: [{candidate_id, status, evidence_refs, requirement_refs}]}` без `reason`; коммитится вместе с `review.finalize` в `running`. Историческая T8 запись может не иметь `attempt` в request |
| `review.finalize` | `{attempt, accepted_review_call_id: string|null, accepted_verifier_call_id: string|null, digest}`; оба ID ключа обязательны и явно null для backend-only; verifier ID null при пустых кандидатах. Digest — SHA-256 приватных result+publication plan | Bounded итоговая проекция: verdict, coverage, severity_counts, findings_hash, summary, inline/body-only counts, dropped и budget metadata; полные findings/body/plan остаются в приватной `final_review_results`. Пара `severity_threshold` и `max_inline` в ответ не входит: она хранится в `final_review_results.result` — пара Run на обоих путях (legacy и snapshot/verifier), у Run с NULL-парой — значения Repository на момент обработки. Коммитится в `running` до T8, без дубликата на retry; change_summary при наличии агента записан здесь |
| `review.publish_start` | `{attempt, source_attempt, final_result_id, digest}`; attempt — текущий claim, source_attempt — попытка сохранения immutable result | `{head_sha, findings_hash, review_event}`; marker, state `publishing`, lease и NOTIFY атомарны в T8. Queue publish после commit; marker без provider action означает, что операция публикации ещё не записана. Исторические трейсы могут не иметь marker |
| `github.publish_review` | `{head_sha, findings_hash, review_event, inline_count, try}`; `publication_key`, `operation_key`, `payload_digest` — цель #107, код пока не пишет | `{github_review_id}` либо `{error: {http_status, message}}`; `remote_receipts`, `delivery_state` — цель #107, код пока не пишет |
| `gitlab.publish_review` | `{head_sha, findings_hash, review_event, inline_count, try}` | `{gitlab_review_id}` либо `{error: {http_status, message}}` |
| `bitbucket.publish_review` | `{head_sha, findings_hash, review_event, inline_count, try}` | `{bitbucket_comment_id}` либо `{error: {http_status, message}}` |
| `engine.fallback` — цель #107, код пока не пишет | `{from: "deep", to: "fast", reason: daily_budget \| sandbox_timeout}` | `null` |

Канонические тексты причин #213 для summary/body/check-run (без завершающей
точки; оформление сводки может добавить счётчик, разделитель и точку):

| Случай | Полный текст причины |
| --- | --- |
| Доказанный pure rename, unsupported_change | Семантика переноса файла (включая импорты) не анализируется |
| Rename без no-text proof, missing_patch | Отсутствующий patch не подтверждает неизменность содержимого переноса |
| Доказанный mode-only, unsupported_change | Изменения прав доступа/типа файла не анализируются |
| Mode-change metadata без mode-only proof, missing_patch | Отсутствующий patch не подтверждает изменение только прав доступа/типа файла |
| Удаление без независимого binary proof | Удалённое содержимое недоступно для подтверждения binary |
| too_large без сохранённого точного источника лимита | Превышен лимит размера, содержимое не проверено |
| Квалифицированный кандидат empty-added без принятого ordinary-file proof | Нет подтверждения обычного пустого файла |
| Фактически отправленный changed patch опущен или усечён, review_input_incomplete | модель получила не весь patch |
| Технический drop unknown_path | не удалось сопоставить замечание с доступным diff |
| Технические drops `line_absent`, `cross_hunk_range`, `anchor_not_visible`, `evidence_not_shown` и verifier `insufficient_context` | не удалось подтвердить замечание в доступном контексте |

Общие тексты причин (точные значения `REASON_TEXT`; специализированные случаи
выше имеют приоритет, счётчики и завершающая точка добавляются при оформлении):

| Код | Общий текст причины |
| --- | --- |
| classification_unavailable | нет достоверного сохранённого покрытия |
| diff_inventory_incomplete | список изменённых файлов неполон |
| missing_patch | Отсутствует подтверждённый patch |
| unsupported_change | семантика изменения метаданных не анализируется |
| too_large | Превышен лимит размера, содержимое не проверено |
| unsupported_path | неподдерживаемый путь |
| identity_unresolved | не установлена идентичность файла |
| patch_truncated | patch неполон |
| patch_malformed | patch повреждён |
| patch_unsupported | формат patch не поддерживается |
| summary_only | краткий обзор без проверки всех строк |
| review_input_incomplete | модель получила не весь patch |
| unknown_path | не удалось сопоставить замечание с доступным diff |
| line_absent, cross_hunk_range, anchor_not_visible, evidence_not_shown, insufficient_context | не удалось подтвердить замечание в доступном контексте |
| `base_coverage_incomplete` (цель #306 Ч.2) | часть файлов базового ревью не была проверена |

Метки оформления сводки и списка причин (не коды причин):

| Условие | Точная метка |
| --- | --- |
| coverage=partial | Проверка неполная |
| coverage=none | Текстовые изменения не проверены |
| Остаток причин после пяти отображённых, n — их количество | Ещё причин: {n} |
| Строчная метка verdict при partial без supported риска | проверка неполная |
| summary.done_well; reviewed_files — проверенные текстовые файлы, excluded_files — сумма exclusions (в v2 инкремента — без `outside_incremental_delta`); при `classification_unavailable` — без числовых счётчиков | Проанализировано файлов с текстовыми изменениями: {reviewed_files}; исключено файлов: {excluded_files}. При `classification_unavailable`: Объём анализа не подтверждён: нет достоверного сохранённого покрытия. |
| Число проверенных текстовых файлов в partial/none overview | **Проверено файлов с текстовыми изменениями:** {reviewed_files} |
| summary.problem при наличии findings; n — число оставшихся findings | Подтверждено замечаний: {n} |
| Строка coverage в partial/none overview; summary_problem включает точку | **Coverage:** {status} — {summary_problem} |

Текст «Нет подтверждения обычного пустого файла» выбирается только по
доверенным backend-фактам квалифицированного кандидата: поддерживаемый
канонический путь, status=added, `previous_filename is None` (логический
`old_path=null`), additions=deletions=changes=0, точный Git empty-blob SHA и
size=None/0. Исходный patch равен None или пустой строке; при reload допустима
также точная сохранённая пустая обёртка `diff --git` / `---` / `+++` того же пути
без иных строк. При этом принятого ordinary-file proof нет. Один added, пустые
counters либо raw metadata_only недостаточны. Предыдущий путь, неподдерживаемый
путь, неизвестные/ненулевые counters, неверный/неизвестный SHA, конфликт размера
или иной patch не получают empty-текст: действует соответствующая общая причина,
для обычного added без patch — «Отсутствует подтверждённый patch».
У GitLab в этом потоке нет независимого tree-доказательства обычного файла:
пустое добавление остаётся `missing_patch`/partial, даже при empty SHA и size=0.
Квалификация переносится из durable фактов, не из model JSON. Новые сохранённые
coverage с более чем 20 причинами могут содержать внутренний optional
`reason_variant_counts`: не более шести фиксированных семантических ключей и
числа, без путей. Это сохраняет канонический текст за окном первых 20
диагностических путей без раскрытия новых имён. Restore проверяет суммы по
reason_counts и доверенную snapshot capacity; legacy без агрегата не получает
выдуманной квалификации за окном. Поле не добавляется в публичный DTO/LLM schema.
Отсутствие proof не утверждает, что файл действительно обычный и пустой.
Для исключения E=empty_file нужен независимый полный nontruncated tree на
закреплённом head: уникальное точное совпадение path+SHA, type=blob,
mode=100644/100755 и size=None/0; предел ответа — 1 500 000 сырых байт.
Для too_large снимок не хранит источник лимита (blob bytes, patch bytes или
строки), поэтому публичный текст нейтрален и не приписывает всем случаям binary/1 MiB.

**Размер `response`** (D1, §14). Сериализованный JSON до 64 КБ включительно хранится в `run_actions.response`. Больший ответ — строка отдельной таблицы PG (таблица и миграция — #34): `run_actions.response_ref` хранит её id, `response = null` (CHECK `ck_run_actions_response_location` уже есть). UI читает тело через `GET /api/runs/{id}/actions/{index}/response`. Предел строки — 1 МиБ на всю сериализованную запись, включая обёртку [дефолт]. Больший диагностический ответ заменяется обёрткой `{"truncated": true, "original_bytes": N, "text": "<начало сериализованного JSON>"}`: `text` — самый длинный префикс сериализованного ответа, обрезанный по границе символа UTF-8, при котором сериализованная обёртка с экранированным `text` не превышает 1 МиБ. У `request` ссылки нет: туда пишутся только метаданные. Эта обрезка диагностического trace не распространяется на обязательные документы политики, evidence/manifest, принятый checkpoint, итог и payload: они сохраняются полностью в целевом хранилище из RULES_FORMAT_SPEC §7 и CONTEXT_AND_VERIFICATION_SPEC §8.3.

---

## 3. Таймауты

| Что | Значение | Где | При превышении |
|---|---|---|---|
| Ack вебхука | p95 < 500 мс (SD §13) | webhook-api | — |
| HTTP-запрос к GitHub | 10 с | webhook-worker (проекция и `try_enqueue`), worker, publisher | класс «5xx / таймаут» (§5.2) |
| `vcs.fetch_diff` | своего лимита нет; ориентир — DiffEngine p95 ≤ 40 с на весь движок (SD §13) | worker | принудительный дедлайн попытки: watchdog прерывает фазу (ниже) |
| `policy.load`, `context.build`, `review.postprocess`, `review.finalize` | общий дедлайн попытки; AST имеет собственные ограничители CONTEXT_AND_VERIFICATION_SPEC §3.4 | worker | watchdog прерывает фазу (ниже) |
| LLM-вызов fast / deep | 90 с / 300 с; verifier всегда ≤90 с | LLM Gateway | класс «таймаут» (§5.1), downstream reserve обязателен |
| Дедлайн fast | 8 мин от claim каждой попытки (2 × p95 SD §13) | worker: watchdog на всю попытку в `running`; досрочно — перед вызовом и на checkpoint | `deadline_exceeded` |
| SandboxEngine (deep, фаза 3) | 10 мин (SD §13); после fallback — новый дедлайн fast, 8 мин | worker, deep-пул | `engine.fallback` (§5.3) |
| `github.publish_review` | не более 4 безопасных HTTP-попыток/чтений восстановления: паузы 2 с, 8 с, 30 с (или `Retry-After` ≤60 с в общем дедлайне) | publisher | `github_publish_failed` либо `publication_outcome_unknown` (`#732`); timeout и 5xx на POST не разрешают слепой повтор POST |
| Lease / heartbeat | 5 мин / 60 с | worker в `running`, heartbeat — только до дедлайна текущей попытки (T7); в `publishing` действует lease из T8, публикация короче его | реконсилер: T12, T13, T17 |
| `consumer_timeout` | 45 мин (SD §7.1) | RabbitMQ | канал закрывается, сообщение возвращается; RunGuard решает по PG |
| Реконсилер | раз в 5 мин (SD §6.4) | portal-api, лидер `pg_advisory_lock` | T12, T13, T17, T18 |
| `queued` без доставки | 10 мин после `available_at` | реконсилер | T18 |
| Sweep триггера | раз в 30 с (D2) | worker, лидер `pg_advisory_lock` (#34) | T2 |
| Ожидание CI при `wait_for_ci = auto` | 2 мин | sweep | старт без CI |
| Задержки retry | 30 с / 2 мин / 10 мин; `Retry-After` дольше 10 мин — через `available_at` и T18 | `reviews.retry` | §4.2 |

**Дедлайн попытки и зависания.** Механизмов два, итоги у них разные. Первый — дедлайн принудительный [дефолт]: воркер ведёт попытку в `running` под watchdog с текущим дедлайном. Для fast это 8 мин от claim; для deep — 10 мин SandboxEngine, по их истечении `engine.fallback` (§5.3) и новый дедлайн fast 8 мин. Когда истекает дедлайн fast, watchdog прерывает работу в любой фазе, в том числе внутри `context.build` и `review.postprocess`: Run → `failed`, `deadline_exceeded` (T10), retry нет, check-run `neutral`. Проверки перед вызовом и на checkpoint остаются: они лишь завершают попытку раньше, если остатка не хватит на следующий вызов. У внешних вызовов внутри фаз свои лимиты (HTTP GitHub 10 с, LLM 90 / 300 с); watchdog покрывает локальную работу и зависания. Второй — heartbeat не продлевает lease после дедлайна текущей попытки (T7) [дефолт]. Если завис весь процесс (заблокирован event loop, работа не реагирует на отмену), встают и watchdog, и heartbeat: lease истекает, реконсилер применяет T12 / T13 (`lease_expired` после 3 попыток), а не `deadline_exceeded`. Верхняя граница `running` на попытку — дедлайн + lease 5 мин + период реконсилера 5 мин: fast 8 + 5 + 5 = 18 мин, deep 10 + 8 + 5 + 5 = 28 мин (граница heartbeat сдвигается вместе с дедлайном при fallback); обе меньше `consumer_timeout` 45 мин.

В новом профиле admission перед reviewer резервирует его окно, один verifier call и 10 с локального завершения; перед verifier — 90 с и 10 с. Каждый recovery требует своё окно с сохранением downstream резерва; conventions его не расходуют. Недостаток окон обязательной стадии даёт `verification_deadline_exceeded`, без непроверенной публикации. Deep передаёт кандидаты не позднее чем за 100 с до своего дедлайна либо переходит в fast с новым дедлайном и сохранёнными общими cost/call limits (CONTEXT_AND_VERIFICATION_SPEC §7.4). После checkpoint reviewer повтор продолжает с verifier; после сохранённого FinalReviewResult смысловые LLM-вызовы не повторяются.

Как построено (#130, только snapshot-путь; legacy-путь резерва времени не держит): вызов ревью оставляет verifier 100 с — его вызов 90 с и 10 с локального завершения; вызов конвенций оставляет вызов ревью с таймаутом движка и те же 100 с; verifier оставляет себе 10 с завершения (CONTEXT_AND_VERIFICATION_SPEC §7.4). Агент «что изменилось» (§4.5) идёт после verifier и оставляет те же 10 с: его вызов допускается, только если до дедлайна осталось окно вызова маршрута ревью (fast — 90 с) и 10 с. Иначе шлюз отказывает с `verification_deadline_exceeded`, но этот отказ не обязательной стадии: прогон не падает, ревью публикуется без текста агента, а код пишется только в `review.finalize` (§2; о кодах — §6).

---

## 4. Retry и backoff

### 4.1 Доменный счётчик и AMQP x-attempt (D13 [дефолт])

- `runs.attempt` — единственный доменный счётчик попыток: `0` при INSERT, `+1` в том же UPDATE, что T4. Предел — 3 попытки. Отдельный счётчик `x-attempt` в AMQP считает любые исключения, вылетевшие из обработчика, в очередях `review.run.*`, `review.publish` и `review.simulation`; гибель процесса не считается (SD §6.8, §7.3).
- `attempt` в `review.run/v1` — номер попытки с 1, которую ожидает отправитель: `runs.attempt + 1` на момент публикации, в том числе повторной. Его ставит каждая публикация (T1–T3, T6, T9, T12, T13, T18); копия в T9 публикуется с новым значением. Поле информационное: при расхождении прав `runs.attempt`.
- `x-death` — только диагностика (из какой очереди, когда, сколько раз). Решения по нему не принимаются; это уточняет SD §7.2.
- Истёкший lease тоже тратит попытку (T12, T13). Если воркер падает на одном Run раз за разом, Run приходит в `failed` (`lease_expired`) после 3 попыток. При остановке worker по SIGTERM (бюджеты и последовательность фаз — в [WORKER_SHUTDOWN.md](WORKER_SHUTDOWN.md)) lease сбрасывается только у `running`-прогона после остановки пайплайна (`publishing` не затрагивается) без изменения `state`, `attempt` и `error_code`, а попытка расходуется затем через T12/T13; потребители `review.*` и `index.repo` защищены per-delivery guard.
- Классы без retry (§6) ведут в `failed` при любом `attempt`.

### 4.2 Задержки

| Ситуация | Задержка | Очередь |
|---|---|---|
| сбой попытки 1 | 30 с | `retry.30s.{engine}` |
| сбой попытки 2 | 2 мин | `retry.2m.{engine}` |
| сбой GitHub или GitLab с паузой провайдера: GitHub VCS вне blob-чтений — ответ любого статуса, кроме 404; GitHub blob — подтверждённый лимит при любом HTTP-статусе (§5.2); GitHub политика — 429, лимитный 403 и 5xx; при `X-RateLimit-Remaining: 0` GitHub VCS и политика также учитывают время до `X-RateLimit-Reset`; `Retry-After` GitHub — целые секунды (ASCII-цифры) или HTTP-date: дата отсчитывается от заголовка `Date` ответа, без читаемого `Date` — от часов worker, прошедшая даёт 0 с и остаётся лимитом; 403/429 без читаемого `Retry-After` и `X-RateLimit-Remaining: 0`, но с вторичным лимитом в теле (§5.2), несут 60 с; GitLab (default-off, §8.4) — любой ответ-ошибка, `Retry-After` в секундах (до 10 цифр) или HTTP-date, у политики — на `policy_rate_limited` и `policy_fetch_transient` | не меньше 2 мин и не меньше большей из пауз `Retry-After` и `X-RateLimit-Reset` (если применим): пауза > 2 мин → 10 мин, > 10 мин → сама пауза, не больше суток | `retry.2m.{engine}` / `retry.10m.{engine}` |
| rate limit LLM: `llm_rate_limited` | не меньше 2 мин и не меньше наибольшего `Retry-After` из 429 одного вызова шлюза, правило то же, что у GitHub; без заголовка — 2 мин | `retry.2m.{engine}` / `retry.10m.{engine}` |
| сбой попытки 3 | — | T10: `failed`, копия в `reviews.dlq` |

`{engine}` — текущий `runs.engine`; после `engine.fallback` это `fast`. На GitHub один `X-RateLimit-Reset` без `X-RateLimit-Remaining: 0` не превращает обычный 403 в лимит. Ответ 5xx с `X-RateLimit-Remaining: 0` сохраняет `policy_fetch_transient` для политики или `diff_fetch_failed`/`commit_messages_fetch_failed` для VCS, но учитывает задержку до сброса.

Пауза провайдера больше 10 мин (#247): копия идёт в `retry.10m.{engine}`, а `available_at` = сейчас + пауза провайдера (не больше суток). Ранняя копия из `retry.10m` приходит до `available_at`; RunGuard подтверждает её (ACK) без claim, попытка не тратится. Run остаётся `queued`, и T18 публикует его заново через 10 мин после `available_at` (реконсилер раз в 5 мин): фактическая пауза — от заданной паузы + 10 до + 15 мин. Новых очередей нет, аргументы retry-очередей не меняются. Механизм работает только для fast: у `review.run.deep` нет consumer до фазы 3, и T18 deep не публикует.

Пока Run так ждёт, check-run GitHub остаётся «AI-ревью выполняется» с «попытка N из 3», а rerun по этому PR получает `409` (T3: есть активный Run), пока ожидающий Run не отменён. Через 10 мин после `available_at` Run считается `stale_queued`, пока ближайший проход реконсилера (до 5 мин) не опубликует его и worker не возьмёт; это может задеть условие `ReviewRunsStuckInQueue` (`for: 5m`, [MONITORING.md §5](MONITORING.md#5-алерты)).

Правило «не меньше паузы провайдера» действует там, где сбой его несёт: в чтениях GitHub и GitLab (VCS, дерево репозитория для conventions и политика), в rate limit LLM ревью и conventions — `classify_failure` берёт из `LlmCallFailed` (`retry_after_s`) наибольший `Retry-After` среди 429 одного вызова шлюза (`generate`: основной вызов, повтор, repair, fallback и все ключи, по которым прошла ротация), не больше суток, — и в rate limit verifier (snapshot-путь, v4, v5, v7, v8 или v10, после #130 F2): он становится `verification_unavailable` с тем же `Retry-After` (не больше суток). Внутри шлюза ничего не меняется: он сам ждёт `Retry-After` не дольше 30 с, при большем переходит на fallback (§5.1); короткое ожидание следует за `Retry-After` последнего ключа с 429, и в Run заголовок приносит только итоговый отказ. `Retry-After` чтений GitHub (VCS, дерево и политика) читается в секундах или как HTTP-date (таблица выше), а `Retry-After` LLM — только в секундах: значение в формате HTTP-date игнорируется, и действует нижняя граница 2 мин. Сбой дерева conventions на cache miss даёт у GitHub коды §5.2, у GitLab — `diff_fetch_failed`. У GitLab заголовок приносят и листинг, и чтение размера файла: после первого ответа с `Retry-After` остальные размеры не читаются, сбой без заголовка чтение не прерывает, а исчерпанный бюджет запросов (`budget_exhausted`) `Retry-After` не несёт.

### 4.3 Возврат из retry-очереди — требование к топологии SD §7.1 (реализует #34)

RabbitMQ пересылает dead-letter с исходным routing key, если у очереди не задан `x-dead-letter-routing-key`. В топологии SD §7.1 сообщение из `retry.30s` вернулось бы в `reviews` с ключом `retry.30s`, а привязки для него нет — сообщение потерялось бы. Поэтому retry-очередь заводится на каждую пару «задержка, цель»:

| Очередь (= routing key в `reviews.retry`) | `x-message-ttl`, мс | `x-dead-letter-exchange` | `x-dead-letter-routing-key` |
|---|---|---|---|
| `retry.30s.fast`, `retry.2m.fast`, `retry.10m.fast` | 30 000 / 120 000 / 600 000 | `reviews` | `review.run.fast` |
| `retry.30s.deep`, `retry.2m.deep`, `retry.10m.deep` | 30 000 / 120 000 / 600 000 | `reviews` | `review.run.deep` |
| `index.repo.retry.30s`, `index.repo.retry.2m`, `index.repo.retry.10m` — routing key в `code_index.retry` (#142) | 30 000 / 120 000 / 600 000 | `code_index` | `index.repo` |

- TTL задан на очереди, а не на сообщении, поэтому в очереди одной задержки сообщения истекают по порядку.
- Аргументы очереди после объявления не меняются. #34 объявляет их сразу в таком виде, иначе понадобятся удаление и повторное объявление.
- Свойство `priority` (rerun — 9) при dead-letter сохраняется.
- У `review.publish` retry-очереди нет: публикация повторяется внутри процесса (§5.2).
- У `review.simulation` (#311) retry-очереди нет: у симуляции одна попытка (§4.5).
- Retry-очереди `index.repo` объявляет consumer индексатора на своём канале вместе с `code_index` и `code_index.dlx` (SD §7.4); TTL — из тех же задержек.

### 4.4 DLQ

- В `reviews.dlq` (через `reviews.dlx`, хранение 7 дней, SD §7.1) попадают три вида сообщений. Первый — сообщение Run, исчерпавшего попытки: T10 делает `nack(requeue=false)` после commit `failed`. Второй — сообщение с незнакомой мажорной версией `schema` или не проходящее `contracts/schemas/*` (SD §7.2). Третий — сообщение из `review.run.*`, `review.publish` или `review.simulation`, исчерпавшее три неожиданные ошибки обработчика (`MAX_UNEXPECTED_RETRIES = 3`, заголовок `x-attempt`, SD §7.3); такой отказ сам по себе не переводит Run в `failed`.
- `runs.attempt` и AMQP `x-attempt` — независимые бюджеты: первый увеличивается при доменном claim, второй — при исключении, вышедшем из обработчика. `x-death` — диагностика, в бюджет неожиданных сбоев не входит. Копия после неожиданной ошибки публикуется в `reviews` с исходным routing key доставки (`review.run.{fast,deep}`, `review.publish` или `review.simulation`).
- Сбои классов без retry подтверждаются ack без DLQ: причина уже записана в PG (`error_code`, `run_actions`).
- DLQ читает оператор. Реконсилер её не разбирает. При исчерпании доменных попыток Run уже `failed` и повторяется через rerun; при невалидном сообщении или неожиданных ошибках оператор сначала сверяет PG и логи: Run может отсутствовать или остаться в прежнем состоянии.
- В `code_index.dlq` (через `code_index.dlx`, хранение 7 дней) попадают сообщение `index.repo`, не прошедшее `contracts/schemas/index.repo.v1.schema.json`, с чужим `schema` или с `message_id`, не выведенным из полей, сообщение после третьей неожиданной ошибки обработчика (`x-attempt`, копия — в `code_index` с ключом `index.repo`) и сообщение на третьем неудачном проходе, когда брокер не подтвердил его копию в retry-очередь: неподтверждённые копии и исключения обработчика считает один счётчик, max(`x-attempt`, локальный) + 1, поэтому после двух исключений в DLQ уходит уже первая неподтверждённая копия; перед каждым повтором — пауза. Отложенные копии (BUSY, TRANSIENT, LEASED) несут текущий счётчик в `x-attempt` без + 1, а локальный счётчик индекса живёт `CODE_INDEX_LEASE_SECONDS` (не меньше 300 с), поэтому ни откладывание, ни долгое задание его не сбрасывают. Туда же без счётчика уходит доставка, оставшаяся неподтверждённой на открытом канале после исключения из самой обработки доставки, а не из задания (SD §7.4). Исходы FAILED, RELEASED и TRANSIENT на третьей попытке подтверждаются ack без DLQ: причина уже в `code_index_states` (`error_code`, `last_error_code`), SD §7.4. Исключение задания пишет `internal_error` в `last_error_code` на каждой попытке, где задание ещё держит lease (best effort: если снятие lease не удалось, код не пишется), а не только на уходящей в DLQ. LEASE_LOST тоже подтверждается ack, но ничего не пишет: строкой владеет новый держатель lease.

### 4.5 Лимиты вызовов и стоимости

- На попытку — не больше **4 фактических generation-вызовов**, на Run — **12** при максимуме трёх доменных попыток. Общий лимит включает conventions, reviewer, обязательный verifier и все repair/fallback; `call_no` сквозной. Cache miss обычно занимает C→R→V и оставляет один recovery, cache hit — R→V и два. До дополнительного вызова сохраняется по одному слоту для каждой ещё не начатой обязательной стадии; verifier reserve освобождается только после детерминированного пустого набора кандидатов. Неиспользованные слоты не разрешают новый поиск. Максимальные цепочки §5.1 ограничены этими резервами: reviewer не получает все четыре слота. Скрытые generation retries SDK и transport retry, который мог начать generation, учитываются консервативно; только ротация после доказанного отказа авторизации не считается generation. Исчерпание слотов сохраняет исходный класс последней ошибки и не превращает invalid output в retryable unavailable (CONTEXT_AND_VERIFICATION_SPEC §7.3).
- Стоимость проверяется **до** каждого вызова: сумма `usage_events.cost_usd` по Run за все попытки **+ upper_bound(next_call) + reserved_remaining_calls** не должна превышать fast $0.50 / deep $3. Оценка использует вход и максимум выхода по цене закреплённого профиля. До формирования кандидатов резерв verifier считается по максимально разрешённому envelope с 10 кандидатами; затем может уменьшаться. Для recovery отдельная admission-проверка, гарантированного денежного резерва на repair нет. Сначала сокращается необязательный контекст; если обязательные стадии всё ещё не помещаются — `verification_budget_exceeded`, без непроверенных findings даже в deep. Для маршрута `api.eurouter.ai` шлюз перед чтением ledger получает пригодный курс ЕЦБ и использует его для верхней границы известной EUR-цены; каждый вызов получает один снимок курса. Если курс недоступен или цена при нём непредставима, LLM-запрос не отправляется, этот вызов не оплачивается, а ошибка `llm_unavailable` допускает retry прогона (для стадии verifier — `verification_unavailable`). Дедлайн и downstream reserve повторно проверяются после ожидания ЕЦБ и чтения ledger. Граница покрывает опубликованные цены маршрутов и оценочные токены, но не будущую смену цен или ошибку оценки токенов.
- Как построено (#130, только snapshot-путь): вызов ревью оставляет 1 слот попытки (verifier), вызов конвенций — 2 (ревью и verifier), verifier — 0; по времени — 100 с, таймаут вызова ревью + 100 с и 10 с соответственно (§3). Legacy-путь слотов и времени не резервирует. Денежного резерва verifier пока нет: проверка стоимости до вызова сравнивает с лимитом только потраченное по Run и верхнюю оценку следующего вызова, без `reserved_remaining_calls`; это follow-up (TL-6 в [`130-snapshot-path-plan.md`](https://github.com/larchanka-training/dmc-268-api-t6/blob/f1c1b9587f4edaecf784eefd5a0aed79488ec7fa/docs/plans/130-snapshot-path-plan.md), CONTEXT_AND_VERIFICATION_SPEC §7.4).
- Курс — последний пригодный дневной USD за EUR из CSV ЕЦБ `EXR/D.USD.EUR.SP00.A` (SECRETS §1), без env-переменной и встроенного значения. Кэш процесса обновляется через час и использует последний проверенный курс не более 7 календарных дней от даты наблюдения по UTC. Worker сохраняет каждый успешно полученный курс (`Decimal` строкой) в Redis (`fx:ecb:EXR.D.USD.EUR.SP00.A:v1`) с лимитом 0.2 с и fail-open при сбое Redis: более старое наблюдение не перезаписывает более новое. После перезапуска (или в другом процессе worker) при недоступном ЕЦБ кэш читает этот сохранённый курс из Redis с теми же правилами (не старше 7 календарных дней по UTC, не в будущем, корректная строка `Decimal`), помечает его `stale_cache=true`, а при отсутствии пригодного курса пауза до следующей попытки составляет 10 с (`COLD_FAILURE_BACKOFF_SECONDS`), короче задержки первого retry прогона (30 с, §4.2). `LLM live run` работает без Redis и использует только кэш в памяти. После сбоя обновления с пригодным курсом следующий запрос к ЕЦБ идёт не раньше чем через 5 минут; предупреждение в лог пишет безопасную причину сбоя (таймаут, HTTP-статус, неверный CSV или устаревшее/более старое наблюдение) без тела ответа провайдера. В метаданных запроса каждого использовавшего курс `llm.call` находятся `fx.source`, `fx.observation_date`, `fx.rate_usd_per_eur`, `fx.stale_cache`; сырой ответ провайдера в `response` не меняется. Тот же набор виден по вызовам в CLI JSON и ручном `LLM live run` Step Summary.
- После оплаченного ответа шлюз сохраняет сумму `usage.cost` и `usage.cost_currency` отдельно до расчёта `LlmUsage`: USD записывает как USD, EUR умножает на курс, закреплённый за этим вызовом, затем один раз округляет до 6 знаков для `usage_events.cost_usd`. Для другого endpoint необходимость курса может выясниться только после оплаченного EUR-ответа: шлюз запрашивает его тогда же, без повторного LLM-вызова. Если `cost_currency` отсутствует, прежняя трактовка как USD сохраняется с предупреждением без содержимого ответа и ключей. Без `usage.cost` шлюз оценивает USD по цене модели.
- При неизвестной валюте, некорректной стоимости или счётчиках токенов, недоступном курсе для уже оплаченного EUR-ответа либо невозможности представить результат в USD оплаченный ответ не теряется: сырой ответ остаётся в `llm.call`, корректные счётчики токенов сохраняются, а неизвестные заменяются предварительной оценкой входа, максимумом выхода и нулём чтения кэша. В `usage_events.cost_usd` записывается консервативная оценка по цене модели без скидки на кэш, не меньше предварительного резерва входа и максимума выхода. Если сумма `usage.cost` и валюта пригодны, при ошибке других метаданных берётся максимум этой суммы в USD и оценки; невалидная или непредставимая сумма в этот максимум не входит. Шлюз добавляет `paid_metadata_error: true` только в метаданные `request` записи `llm.call` для такого оплаченного ответа (в остальных вызовах поле отсутствует), завершает вызов явной ошибкой `llm_invalid_output` без repair, fallback и retry прогона; исходную EUR-сумму он никогда не записывает как USD. Если watchdog отменит ожидание курса после оплаченного ответа, запись консервативной стоимости и сырого ответа завершается перед распространением отмены, без второго LLM-вызова.
- Входные токены: fast 60 000, deep 150 000 (SD §13). Превышение по предварительному подсчёту — класс «переполнение контекста».
- Агент «что изменилось» (промпт `review.summary` v1, #316) — свой вызов с операцией `change_summary`: своя строка `usage_events` и свой `llm.call`, маршрут ревью, без снимка политики и manifest. Его вход вместе с system prompt — не больше **16 000** токенов (`CHANGE_SUMMARY_MAX_INPUT_TOKENS`) и не больше окна маршрута. Diff сверх бюджета обрезается, вызов из-за этого не падает: файлы идут по порядку целиком, первый не влезший показан префиксом строк с trailer, остальные — только числом. Находки ревью во вход не передаются. Прогон вызывает агента только на snapshot-пути: после verifier (или после ревью, если кандидатов нет) и до транзакции T8. На входе — заголовок PR и файлы, которые увидело ревью. Его вызовы входят в общий лимит 4 на попытку и в лимит стоимости Run. Своего резерва слотов у агента нет, а обязательные стадии к этому времени уже закончены. Как verifier, он оставляет попытке 10 с локального завершения (§3). Ревью публикуется без текста, статус прогона и находки не меняются, если: шлюз отказал до отправки (нет слота — `llm_unavailable`, бюджета — `budget_exceeded`, времени — `verification_deadline_exceeded`); вызов сорвался; пакетный промпт не совпал с пином (`policy_snapshot_integrity_error`). Код ошибки попадает в `review.finalize` (`change_summary`, §2), а отправленные вызовы — в свои `llm.call`. Отмена прогона и прочие ошибки обрывают попытку, как у других стадий. Summary-only, backend none, legacy, skipped и failed прогоны агента не вызывают.
- Предварительная оценка входа (`input_tokens_estimate`) считает каждый блок prompt — в system, user и любом дополнительном сообщении; её же получают ответ без `usage` (`tokens_in` в `usage_events`) и проверка лимита run до вызова (#145). Поэтому блоки RAG учитываются, как только они отрендерены в сообщения (#144); фактический расход пишется в `usage_events` своего run (`run_id`, FK `runs`), и дневной бюджет Workspace считает его как прежде.
- Симуляция песочницы правил (#311) вызывает модель без Run через отдельную сборку шлюза (`build_simulation_gateway`): та же политика вызовов, лимит fast ($0.50) на всю симуляцию, расход — в `usage_events` с `rules_simulation_id` вместо `run_id` (ровно один из двух, CHECK). Строк `run_actions` (`llm.call`) и `context_manifests` нет: обе таблицы требуют Run, а сырой ответ может цитировать вставленный код. Кэша результатов нет. Расход входит в дневной бюджет Workspace (§5.3). В логах шлюза `run_id` такого вызова — id симуляции. Ошибки сверки ответа с манифестом шлюз симуляции только считает: id, не найденный в манифесте, — текст модели и может цитировать вставку.
- Ревью симуляции (#311, `ReviewRulesSimulation`) выполняет сам `ExecuteReviewRun`: вставка заменяет сохранённый дифф, переданный текст — `.review/rules.md`, а результат не публикуется, а возвращается. Поэтому промпт, проверки кандидатов, verifier и постобработка (§9) — те же, что у PR. AGENTS.md, конвенции, RAG и агент «что изменилось» не участвуют; порога серьёзности и лимита inline репозитория нет. Версии берутся как у нового прогона репозитория: активные правила сервиса, `review.system` (выбор репозитория раньше активного), `review.verifier`. На промпте вне snapshot-набора — отказ `policy_snapshot_integrity_error`, а не legacy-путь. Без вызова модели, как у PR: путь под маской или встроенным исключением (`all_changes_ignored`) и больше 3 000 изменённых строк (`diff_too_large`). Переполнение контекста — ошибка `llm_context_overflow`: пустой список читался бы как чистый код.
- Выполнение симуляции (#311, `ExecuteRulesSimulation`): API после commit строки `queued` публикует указатель `review.simulation/v1` (SD §7.2); worker переводит `queued` → `running`, вызывает ревью вне транзакции и записывает `succeeded` с замечаниями или `failed` с кодом. Попытка одна: повторная доставка находит строку не `queued` и подтверждается без вызова модели, иначе те же вызовы были бы оплачены дважды. Реконсилера у симуляций нет, поэтому активной она не остаётся так:
  - брокер не подтвердил сообщение — API сразу ставит `failed` с `internal_error` (только если строка ещё `queued`), ответ остаётся `202`; без `RABBITMQ_URL` симуляция ждёт дедлайна;
  - дедлайн 10 мин считается от `created_at`, время в очереди входит: worker обрывает ревью и пишет `deadline_exceeded`, а симуляцию, до которой очередь дошла позже, закрывает без вызова модели;
  - остановка worker (SD §7.3, WORKER_SHUTDOWN) — `failed` с `internal_error`; после гибели процесса строку `running` закрывает дедлайн при следующем `GET` или `POST` её автора.
- Коды `failed` у симуляции — те же, что у прогона (§7), плюс `deadline_exceeded` и `internal_error`; `verification_deadline_exceeded` отдаётся как `deadline_exceeded`. В `error_code` и логи worker идут код и тип исключения, но не его текст: он может цитировать вставленный код, правила или ответ провайдера о них. `stop_reason` — причина ревью без вызова модели (`all_changes_ignored`, `diff_too_large`), только у `succeeded`. Расход (`tokens_in`, `tokens_out`, `cost_usd`) не хранится в строке симуляции, а суммируется по её `usage_events`, поэтому вызовы, оплаченные до сбоя, видны и у `failed`.
- Что симуляция говорит о своих замечаниях (#311): у замечания — `verification`, статус из решения verifier, и `requirementRefs`, строки переданного `rulesMd` или проверка сервиса с её `checkId`. Отклонённые verifier замечания не отдаются, как и в PR, поэтому сегодня статус всегда `supported`. `context` описывает контекст, который получила модель ревью после обрезки под бюджет: язык, оценку размера промпта (`tokens`; не `tokensIn` — тот считает провайдер по всем вызовам), правила с SHA-256 и, если файл вставлен целиком, имена верхнего уровня и импорты показанных строк. Для имён вставка разбирается после ревью отдельным парсером: бюджет проверки подсказок (§9) не меняется, а сбой разбора даёт `null` и не роняет оплаченную симуляцию. У ревью без вызова модели, у `failed` и у симуляций, завершённых до ревизии `20261227_0081`, `context` — `null`.

### 4.6 Очередь `index.repo` (#142)

Задание индекса — не Run: доменного счётчика нет, номер попытки несёт поле `attempt`
сообщения (1–3), а `x-attempt` считает исключения обработчика, как в §4.1. Исходы и действия
с доставкой — SD §7.4.

| Ситуация | Задержка | Очередь |
|---|---|---|
| TRANSIENT после попытки 1 | 30 с | `index.repo.retry.30s` |
| TRANSIENT после попытки 2 | 2 мин | `index.repo.retry.2m` |
| `vcs_rate_limited`, `policy_rate_limited` или `Retry-After` | не меньше 2 мин; `Retry-After` > 2 мин → 10 мин, consumer не ждёт в процессе | `index.repo.retry.2m` / `index.repo.retry.10m` |
| TRANSIENT на попытке 3 | — | ack: `last_error_code` записан, последняя публикация остаётся |
| BUSY: лимит параллельности | 30 с, тот же `attempt` | `index.repo.retry.30s` |
| LEASED повторной доставки (`redelivered`, `x-lease-wait` или `x-attempt` ≥ 1) | 10 мин, ⌈`CODE_INDEX_LEASE_SECONDS` / TTL очереди 10m (600 с)⌉ раз (`x-lease-wait`) на всё сообщение: 2 при 1200 с; BUSY- и TRANSIENT-копии переносят потраченный `x-lease-wait` | `index.repo.retry.10m` |

- Лимит параллельности — `CODE_INDEX_MAX_CONCURRENT` = 2 lease на весь деплой и
  `CODE_INDEX_MAX_CONCURRENT_PER_INSTALLATION` = 1 на установку. Его проверяет claim под
  advisory-локом `CODE_INDEX_ADMISSION_LOCK`, отказ — BUSY. Процесс берёт одну доставку за
  раз (`prefetch_count=1`).
- Дедлайн задания `CODE_INDEX_DEADLINE_SECONDS` = 900 с, не больше 1500 с: ack приходит
  раньше `consumer_timeout` брокера. Lease `CODE_INDEX_LEASE_SECONDS` = 1200 с, не меньше
  дедлайна + 60 с и не больше 86 400 с. Soft cutoff очистки `CODE_INDEX_SOFT_CUTOFF_SECONDS` = 300 с, меньше
  дедлайна. Недопустимое значение любой `CODE_INDEX_*` не даёт worker стартовать.

---

## 5. Сбои и деградация

### 5.1 Классы сбоев LLM

Fallback-модель — вторая модель шлюза с тем же strict structured output (D7): `mistral-small-3.2-24b` при основной `mistral-small-4` (OQ-2, §14, SD §15). Модели/маршруты/schema profiles закрепляются в snapshot; пригодность нового verifier отдельно проверяется при реализации. Если запрос не помещается в окно fallback, она не вызывается. Все количества повторов ниже — верхние пределы **при наличии свободного слота, стоимости и времени после downstream резерва** (§4.5). Пауза/повтор/fallback не расходуют резерв обязательных стадий. Итог смешанной цепочки сохраняет класс последнего вызова: 429 и затем invalid output дают terminal invalid output, а не retry из-за исчерпания слотов.

| Класс | Обнаружение | Попытки и backoff | Repair / fallback / контекст | Итог Run, `error_code` | Автор PR (check-run) | UI |
|---|---|---|---|---|---|---|
| Таймаут | нет ответа за 90 с / 300 с | 1 повтор в шлюзе через 2 с + jitter до 1 с | fallback 1 раз, затем retry прогона (§4.2) | `failed`, `llm_timeout` после 3 попыток | `neutral` «AI-ревью не выполнено» + текст §6; ревью нет | `failed` + `errorCode`; каждый вызов — `llm.call` |
| 429 | HTTP 429 после ротации ключей в шлюзе (#33) | 1 повтор по `Retry-After` последнего ключа с 429: ждать его, если ≤ 30 с; без заголовка — 2 с + jitter до 1 с; больше 30 с — сразу fallback | fallback 1 раз, retry прогона с задержкой ≥ 2 мин и не меньше наибольшего `Retry-After` из 429 вызова шлюза, включая ротированные ключи (§4.2) | `failed`, `llm_rate_limited` | то же | то же |
| 402 | HTTP 402 от модели | тот же запрос не повторяется, ключи не ротируются | fallback 1 раз, если настроен и помещается в контекст; если последний ответ — 402, retry прогона нет | `failed`, `llm_payment_required` после первой попытки | `neutral` «AI-ревью не выполнено» + текст §6; ревью нет | `failed` + `errorCode`; каждый вызов — `llm.call` |
| 5xx / соединение | HTTP 5xx, отказ или обрыв соединения | 2 повтора: 2 с, 8 с (+ jitter до 1 с) | fallback 1 раз, retry прогона | `failed`, `llm_unavailable` | то же | то же |
| Невалидный или нестрогий JSON | не JSON; вывод обрезан по длине; нарушена `review-output.schema.json` или семантика §9 (`InvalidReviewOutput`) | тот же запрос не повторяется | 1 repair-вызов той же модели с ошибками валидатора, затем fallback 1 раз; если repair-переписка (ответ модели + ошибки) не помещается в лимит контекста, repair пропускается и сразу идёт fallback с исходным запросом; retry прогона нет | `failed`, `llm_invalid_output` | то же | то же; ответ модели — в `response` записи `llm.call` |
| Переполнение контекста | предварительный подсчёт > лимита, HTTP 400 о длине или 413 | тот же размер не повторяется | Сокращается только необязательный контекст по CONTEXT_AND_VERIFICATION_SPEC §4.1; обязательный системный промпт, defaults и документы политики не усекаются (при их превышении — сразу `policy_prompt_budget_exceeded` до обращения к модели). При `llm_context_overflow` ревью-вызова при вместившихся system/defaults/policy ревью деградирует в `succeeded` с частичным покрытием (partial coverage, §2, #461) | деградация в `succeeded` при `llm_context_overflow` ревью-вызова при вместившихся system/defaults/policy (§2, #461); `failed` с `policy_prompt_budget_exceeded` (если не помещается обязательный промпт), `llm_context_overflow` (на conventions) либо `verification_context_overflow`; retry нет | `neutral` с частичным ревью при деградации (#461); `neutral` без ревью при `failed` | `succeeded` с partial coverage при деградации (#461); `failed` + `errorCode` при `failed` |
| Бюджет прогона | spent + next + обязательный резерв превышают лимит (§4.5) | вызов не делается | сокращение необязательного контекста | `failed`, `verification_budget_exceeded`, если обязательные стадии не помещаются; общая ошибка legacy/прочего бюджета — `budget_exceeded`. Deep может публиковать только уже сохранённый подтверждённый FinalReviewResult | `neutral`; непроверенных кандидатов нет | сохранённые coverage/ошибка |
| Дедлайн | нет окна вызова и downstream резерва; истёк watchdog (§3) | вызов не делается; watchdog прерывает работу | — | `failed`, `verification_deadline_exceeded` при admission, `deadline_exceeded` при общем watchdog | `neutral`, без непроверенной публикации | `failed` + `errorCode` |

Для verifier используются отдельные итоговые коды: invalid schema/семантика/ID/refs → после доступного repair/fallback (§4.5; ID, refs и атрибуция проверяются по manifest каждого вызова, CONTEXT_AND_VERIFICATION_SPEC §7.3) `verification_invalid_output` без retry; временные timeout/5xx после доступного восстановления → `verification_unavailable` с bounded retry run (30 с / 2 мин, §4.2); 429 → тоже `verification_unavailable`, retry run не раньше чем через 2 мин и не раньше `Retry-After` провайдера, ограниченного сутками (§4.2); 402 → `llm_payment_required`, как у ревью: retry run нет; переполнение контекста → `verification_context_overflow`, бюджет → `verification_budget_exceeded`, дедлайн → `verification_deadline_exceeded` — все три без retry. Неуспешный verifier запрещает публикацию любого кандидата этого набора. Provider code остаётся в trace. Ошибки оплаченных metadata сохраняют существующую terminal-политику §4.5; резерв не разрешает повторить уже оплаченный ответ.

Агент «что изменилось» (§4.5) — необязательный вызов. Обнаружение, повторы, repair и fallback внутри шлюза у него те же, что в таблице, а итог другой. Любой сбой его вызова (нет слота, бюджета или времени, таймаут, ошибка провайдера, ответ вне схемы) только убирает текст агента из тела: прогон идёт дальше, его статус и находки те же. Код ошибки пишется в `review.finalize.change_summary.error_code` (§2), а не в `runs.error_code`. Отмена прогона и ошибки, которые не являются сбоем вызова, обрывают попытку, как у других стадий.

### 5.2 Сбои GitHub

| Сбой | Фаза | Обнаружение | Попытки | Итог Run, `error_code` | Автор PR | UI |
|---|---|---|---|---|---|---|
| HTTP-ошибка / таймаут / транспорт | `vcs.fetch_diff`, чтения дерева репозитория для conventions | любой 429, в том числе без заголовков; 403 с `Retry-After` (целые секунды или HTTP-date, §4.2) или `X-RateLimit-Remaining: 0` (при нуле берётся большая из `Retry-After` и задержки до читаемого `X-RateLimit-Reset`, не дольше суток); 403 и 429 без них, если `message` JSON-тела содержит «secondary rate limit» в любом регистре — вторичный лимит с задержкой 60 с (GitHub документирует такое сообщение, но не его точный текст); HTTP 5xx (при `X-RateLimit-Remaining: 0` тоже с паузой до читаемого `X-RateLimit-Reset`, код остаётся ошибкой чтения), 401/422 и прочие HTTP-ошибки, кроме 404 и 403 без признаков лимита; таймаут 10 с или другой сбой транспорта/соединения | retry прогона (§4.2) | `failed`, `diff_fetch_failed` после 3 попыток | check-run `neutral` | `failed` |
| Целевая ветка PR сменилась (retarget) | `vcs.fetch_diff` (на GitLab — также при последующих чтениях MR до публикации) | живой base PR ≠ закреплённому `base_sha` run (GitHub) или живой `target_branch` ≠ закреплённому `base_ref` (GitLab, Bitbucket); на GitLab проверка работает при каждом чтении MR и после сохранения diff, пока Run не дошёл до публикации (`#237`) | нет: политика закреплена на старом base, каждый retry упал бы так же | `failed`, `pr_base_changed` | check-run `neutral` (GitHub) | `failed`; rerun закрепляет новый base |
| Сообщения коммитов PR не прочитаны | чтение сообщений коммитов для `pr_meta` после подготовки конвенций, до вызова модели ревью (`draft_review`); отдельного шага трейса нет | любой 429; 403 с `Retry-After` (секунды или HTTP-date) или `X-RateLimit-Remaining: 0` (при нуле берётся большая из `Retry-After` и задержки до читаемого `X-RateLimit-Reset`, не дольше суток); вторичный лимит, как строкой выше (из потока читается не больше 4 KiB тела ошибки, сжатое тело не разбирается); HTTP 5xx (при `X-RateLimit-Remaining: 0` тоже с паузой до читаемого `X-RateLimit-Reset`, код остаётся ошибкой чтения) и прочие HTTP-ошибки, кроме 404 и 403 без признаков лимита; таймаут 10 с или другой сбой соединения; невалидный JSON или неверная структура, более 10 записей на странице, тело больше 1 MiB, `Content-Encoding` кроме identity | retry прогона (§4.2) | `failed`, `commit_messages_fetch_failed` после 3 попыток | check-run `neutral` | `failed` |
| Нет доступа | `vcs.fetch_diff`, чтения дерева репозитория для conventions, чтение сообщений коммитов для `pr_meta` (после подготовки конвенций, до `draft_review`), `github.publish_review` | 403 без признаков лимита (у `vcs.fetch_diff`, чтений дерева и сообщений коммитов — и без вторичного лимита в теле); 404 на PR, репозиторий или дерево | нет | `failed`, `github_forbidden` | check-run `neutral`, если его удалось обновить | `failed` |
| Запрос достоверно не отправлен / подтверждённый rate limit | `github.publish_review` | доказанный transport rejection либо 429/лимитный 403 | до 3 безопасных повторов с паузами 2 с, 8 с, 30 с; `Retry-After ≤60 с` заменяет паузу, больший игнорируется и сохраняется фиксированная пауза 2/8/30 с | после бюджета `failed`, `github_publish_failed` | check-run `neutral` | сохранённые delivery state и попытки |
| Timeout/reset после возможной отправки, неоднозначный 5xx | `github.publish_review` | возможен side effect | поиск своей операции с полной пагинацией; слепой POST запрещён | если исход не восстановлен в бюджете — `failed`, `publication_outcome_unknown` (`#732`) | check-run `neutral`; существование remote review неизвестно | явный unknown, автоматическая повторная отправка блокируется |
| Подтверждённые неверные path/line/side/range | `github.publish_review` | структурированная coordinates error при неизменном diff и достоверном отказе исходной операции | один заранее сохранённый body-only вариант тех же supported findings, собственные payload digest/key, без применяемых suggestions; **второй** coordinates в той же попытке → `github_publish_failed` | `succeeded` только при подтверждённом успехе варианта | одно ревью, подтверждённые находки в теле | тот же result_id и фактически выбранный вариант |
| GitHub POST 422: `commit_id` вне PR | `github.publish_review` | структурированная диагностика о `commit_id` вне PR ([INC §6.4.3](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md#643-снятие-противоречия-с-t15-разрешение-публикации-на-устаревшей-голове)) | нет | `cancelled`, `commit_not_found` (или `pr_closed`) | check-run `cancelled` | `cancelled`; ранее полученные remote IDs сохраняются |
| 400/422 по body/event/schema, spam/abuse или неизвестная validation error | `github.publish_review` | endpoint + structured fields/codes; один HTTP-код 422 недостаточен | нет координатного fallback; подтверждённый rate limit классифицируется отдельно | `failed`, `github_publish_failed` | check-run `neutral` | причина в trace |
| 401 | `github.publish_review` | подтверждённый отказ авторизации | одно обновление токена, безопасный повтор; затем access failure | `failed`, `github_forbidden` | check-run `neutral`, если доступен | `failed` |

Ошибка при обновлении check-run состояние Run не меняет: пишется лог и метрика.

Чтения GitHub blob (`get_blob` / `get_repository_blob`) просят `Accept-Encoding: identity`, чтобы
прочитать до 4 KiB тела ошибки. Без заголовков лимита 403/429 с `message` JSON-тела, содержащим
«secondary rate limit», даёт через `ClassifiedVcsProvider` retryable `diff_fetch_failed` с
паузой 60 с. Заголовки `Retry-After` или `X-RateLimit-Remaining: 0` дают тот же код и
`rate_limited`, пауза из заголовков, при любом HTTP-статусе blob-чтения, включая 404 и 5xx.
403/429 без признаков лимита, как и прочие HTTP-ошибки blob, — best effort, не
`github_forbidden`. `fetch_files` пропускает контекстный файл при HTTP-ошибке или ошибке
декодирования, а при первом `RunFailure.rate_limited=True` прекращает цикл чтения остальных
файлов с одним warning; другие `RunFailure` пробрасываются. Чтение `AGENTS.md` передаёт
подтверждённый лимит попытке как retryable `diff_fetch_failed`. Остальные сбои blob диффа
остаются best effort. Если сервер всё же вернул сжатое тело ошибки, оно не разбирается и без
других признаков лимит не подтверждается.

**Сбои GitLab (`gitlab.publish_review`, SD §8.4).**

| Сбой | Фаза | Обнаружение | Попытки | Итог Run, `error_code` | Автор PR | UI |
|---|---|---|---|---|---|---|
| Нет доступа | `gitlab.publish_review` | 401, 403, 404 на MR/project; 409 (конфликт состояния MR) | нет | `failed`, `gitlab_forbidden` | check-run GitHub не вызывается | `failed` |
| Запрос достоверно не отправлен / rate limit | `gitlab.publish_review` | transport rejection; 429 (с `Retry-After` или без него) | до 3 пауз 2 с / 8 с / 30 с внутри публикации; `Retry-After ≤60 с` заменяет паузу | после бюджета `failed`, `gitlab_publish_failed` | check-run GitHub не вызывается | сохранённые попытки в trace |
| 5xx / таймаут 10 с | `gitlab.publish_review` | HTTP 5xx, таймаут, обрыв | те же 3 паузы | `failed`, `gitlab_publish_failed` | check-run GitHub не вызывается | `failed` |
| Подтверждённые неверные path/line/position | `gitlab.publish_review` | 400/422 с полями position/line/line_code/diff refs при неизменном head | один body-only fallback **только** для unposted findings; уже опубликованные inline остаются inline; **второй** coordinates в той же попытке → `gitlab_publish_failed` | `succeeded` при подтверждённом успехе варианта | discussions + сводка | per-finding `inline_comment` в БД |
| Недопустимый head MR | `gitlab.publish_review` | GET `/versions`: текущий head ≠ `commit_sha` (в т.ч. между двумя POST) | нет | `cancelled`, `superseded` | check-run GitHub не вызывается | `cancelled`; частичные remote IDs не сохраняются |
| 400/422 по body/schema без position | `gitlab.publish_review` | validation без признаков coordinates | нет координатного fallback | `failed`: 422 **без** position → `gitlab_forbidden`; 422 **с** position → coordinates fallback (строка выше); иначе retryable ×3 → `gitlab_publish_failed` | check-run GitHub не вызывается | причина в trace |
| Исчерпание пагинации discussions | `gitlab.publish_review` | более 20 страниц `discussions` | нет | `failed`, `gitlab_forbidden` | check-run GitHub не вызывается | без бесконечного retry |
| Runtime GitLab не настроен | `gitlab.publish_review` | шлюз публикаций не собран | — | Run остаётся в `publishing` (lease/reconciler T17), HTTP нет | check-run GitHub не вызывается | publishing до настройки runtime |
| Нет сохранённого токена connection или отзыв | `gitlab.publish_review` | origin неактивен, либо revoke стирает ciphertext connection | нет нового HTTP | revoke: `cancelled`, `installation_revoked` (queued, running и publishing в той же транзакции); неактивный origin на публикации: `cancelled`, `installation_unavailable` | check-run GitHub не вызывается | `cancelled` |

Перед **каждым** POST discussion publisher сверяет актуальный head MR (GET `/versions`, первый элемент — текущая версия). Идемпотентность — маркеры `findings_hash` в теле note (SD §8.4). Адаптер ходит в `instance_origin` connection; код добавляет `/api/v4`. Координатный fallback для неопубликованных inline — тот же `move_inline_to_body`, что у GitHub.

**Сбои Bitbucket Cloud (`bitbucket.publish_review`, #333).**

| Сбой | Обнаружение | Итог Run / `error_code` | Публикация |
|---|---|---|---|
| Нет доступа к PR, закрытый или недоступный origin | 401/403/404 либо проверка active binding | `failed/bitbucket_forbidden` для отказа доступа; закрытый PR завершает `cancelled/pr_closed` | Новый POST не отправляется; ранее записанные remote IDs сохраняются. |
| Устаревший head или diff | Bitbucket сверяет текущий head и pinned diff до следующей операции; при смене базы PR до сохранения diff (а на GitLab — при любом чтении MR до публикации) — отказ `failed/pr_base_changed` | `cancelled/superseded` при сдвиге головы; `failed/pr_base_changed` при смене базы (до сохранения diff, на GitLab — до публикации) | Новый POST запрещён при сдвиге головы или смене базы. |
| 429, временный transport/5xx | `Retry-After` и ограниченное число повторов | после исчерпания безопасных попыток `failed/bitbucket_publish_failed` | Сначала читаются существующие comment markers, включая страницы после первой; уже опубликованные находки не дублируются. |
| Неверная inline-координата | отказ конкретного comment POST | при сохранённом head только ещё не опубликованная находка переходит в текст сводки; повторная ошибка даёт `failed/bitbucket_publish_failed` | Уже подтверждённые inline comments не переносятся задним числом в тело. |

Bitbucket review event сейчас не отправляет отдельное approve/request changes API действие: настройка `review_event` не меняет формат comments. Многострочный patch показывается текстом для ручного применения; нативное действие Apply в UI не заявляется до живой проверки. Status `STOPPED` для failed/cancelled/skipped описан отдельно в §7.1 и требует проверки политики merge checks на disposable PR.

**Индексатор (#142).** Источник снимка ([github_snapshot_source.py](../app/modules/code_index/infrastructure/github_snapshot_source.py)) переводит ответы GitHub в коды порта без привязки к провайдеру. 5xx, таймаут 10 с, сбой транспорта и 401 → `vcs_unavailable`; 429 и 403 с `Retry-After` или `X-RateLimit-Remaining: 0` → `vcs_rate_limited`. Оба — TRANSIENT, retry по §4.6; `Retry-After` читается в целых секундах и не больше суток, иной формат задержки не даёт. 403 без признаков лимита и 404 → `vcs_access_denied`: RELEASED, lease снимается с `last_error_code`, без retry. Пустой репозиторий (409) или репозиторий без default branch — `empty` без ошибки. Редирект архива не на `codeload.github.com` → `vcs_unavailable`; архив больше `CODE_INDEX_MAX_DOWNLOAD_BYTES` → `failed`, `limit_exceeded:download_bytes`. Installation-токен каждое задание получает заново, поэтому попытка после 401 идёт с новым токеном. Любое другое неожиданное исключение задания (не отмена) снимает lease и пишет `internal_error` в `last_error_code` (не в `error_code`) на каждой попытке, где задание ещё держит lease (best effort: если снятие lease не удалось, код не пишется); доставка повторяется по §4.6, после третьего учтённого прохода (§4.4) — `code_index.dlq`. Отказ по квоте хранения при claim записывает `failed` и нулевые метрики задания: запросов к GitHub не было.

**Авторитетная политика индексатора (#207).** Приведённые выше `vcs_*` относятся
к HEAD/compare/archive. Отдельный `rules_document(commit_sha)` читает оригинальный
`.review/rules.md` из полных Git tree и blob той же ревизии, даже если файл есть в
архиве. `export-ignore` делает отсутствие в архиве недоказательным, `export-subst`
не меняет применяемые маски. `AGENTS.md` при индексации не читается. Ошибки этого пути
классифицируются как `policy_*`: 404/409/422, усечённый или неоднозначный листинг дерева (RFS §9) → `policy_revision_unavailable`,
401 и 5xx/transport → `policy_fetch_transient`, 429/limited 403 →
`policy_rate_limited`, обычный 403 → `policy_access_denied`; недопустимый документ
сохраняет код RFS §9. `Retry-After` здесь разбирается, как у run (§4.2): целые секунды
или HTTP-date, не больше суток; невалидное значение задержки не даёт. 403/429 с
вторичным лимитом в теле (§5.2) — тоже `policy_rate_limited`. Терминальные ошибки
политики (`policy_access_denied`, `policy_revision_unavailable`, тип, размер, decode,
синтаксис) завершают задание RELEASED: lease снят, `last_error_code=policy_*`, метрики
записаны, старая публикация сохранена, новой нет; повтор возможен только при смене цели,
ветки или версий ([SD §11](SYSTEM_DESIGN.md#11-данные-согласование-с-erd-роли-6)).
Повторяемые сбои чтения (`policy_fetch_transient`, `policy_rate_limited`) завершают
попытку TRANSIENT: lease снят с `last_error_code` и `retry_after`, очередь планирует
backoff по §4.6 (для `policy_rate_limited` и при наличии `Retry-After` — не меньше
2 мин), на попытке 3 — ack с сохранением последней публикации и повтором через
leader-сверку с HEAD на каждом проходе ([SD §11](SYSTEM_DESIGN.md#11-данные-согласование-с-erd-роли-6)). Классификация 401
при чтении политики ревью не меняется: `policy_access_denied`.

Запросы успешной сборки без retries (API и codeload включены, token exchange исключён):

| Политика на закреплённом commit | Дополнительные запросы | Full без compare | Full после compare | Incremental |
|---|---|---:|---:|---:|
| `.review` отсутствует в полном root tree | 1 tree | 5 | 6 | 6 |
| `.review` есть, `rules.md` отсутствует в полном tree | 2 tree | 6 | 7 | 7 |
| Обычный rules blob, в том числе скрытый из архива | 2 tree + 1 blob | 7 | 8 | 8 |

UNCHANGED — **2** запроса HEAD, без policy read. Неудачные запросы считаются в
`github_request_count` (историческое имя колонки: считает также Bitbucket HTTP-запросы); ранняя ошибка политики не делает archive/codeload запросы.
Full, выбранный после compare (`EXCLUSIONS_CHANGED`, `NOT_AHEAD` и др.), стоит как
incremental: порядок HEAD → compare → политика → archive. Full без compare
(`NO_INDEX`, `PROFILE_CHANGED`, `BRANCH_CHANGED`) читает политику сразу после HEAD.
Все чтения идут вне DB-транзакций и внутри общего дедлайна задания.
`index-exclusions/v2` меняет `limits_profile_version` и требует full для старой v1
даже на том же commit; изменение digest масок также требует full. Эти +1–3 запроса
делят installation-бюджет 5 000/час с ревью; выбор единого пути исключает archive
fallback и расхождение при `export-subst`. Канонический контракт хранения и handoff
для #144 — [SD §7.4](SYSTEM_DESIGN.md#index-row-contract).

**План доставки #107.** Канонические формулы и marker заданы в CONTEXT_AND_VERIFICATION_SPEC §10: `publication_key` включает provider/repository/PR, `run_id`, `head_sha`, `diff_snapshot_id`, `final_result_digest`; `operation_key` — ключ публикации, ordinal и точный `payload_digest`. Публикационный план с основным и body-only вариантом фиксируется до T8. При retry запрещены новый LLM-вызов, пересборка summary текущим шаблоном, изменение event/координат или повторное хеширование старого `findings_hash` как идентичности. Rerun одного head, включая пустые findings, получает собственный ключ.

Перед каждым новым POST publisher сверяет отмену (`cancel_requested`), открытость PR и ищет собственную операцию. Совпадение требует ожидаемого bot/app, PR, head, marker и точного payload; чтение всех страниц обязательно. `lookup_incomplete` и отсутствие marker после неоднозначной отправки не доказывают неуспеха. После POST сохраняются remote IDs и явный mapping по marker/координатам/body. При push между GET и POST после подтверждённого POST (успешный ответ 2xx) Run завершается T14 (`succeeded`) с исходным `commit_id`, remote IDs сохраняются в `comments`, Run становится базой для последующего инкрементального ревью, а новый head не объявляется проверенным и запускает собственный Run. Правило закреплённого `commit_id`, нового GitHub head и переходов T14/T15 — [INC §6.4.3](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md#643-снятие-противоречия-с-t15-разрешение-публикации-на-устаревшей-голове). Lease не заменяет серверную идемпотентность и не обещает exactly-once. Для `publication_outcome_unknown` допустима последующая сверка чтением без автоматического повторного POST.

Legacy marker `<!-- ai-review findings_hash=… -->` не используется для новых runs. Старый незавершённый publishing восстанавливается по сохранённому payload и remote IDs; legacy marker принимается только вместе с bot/head/body/event/полным набором координат и однозначной принадлежностью run. Иначе `legacy_publication_unresolved`, без присвоения чужого review или новой публикации. Реализованный адаптер GitLab (#97, #171, SD §8.4) публикует discussions с `position` по координатному профилю CONTEXT_AND_VERIFICATION_SPEC §9.5 (`old_line`/`old_path`/`line_range`/`line_code` из DiffMap) и узнаёт повтор по маркерам `findings_hash`; несколько операций, ключи и частичные receipts из CONTEXT_AND_VERIFICATION_SPEC §10 и сторона LEFT этот код не реализует.

Компактная backend `summary_text` ограничена 4 000 Unicode-символов; supported general findings добавляются в полное тело review сверх сводки. Перед первым POST выбранного варианта (включая body-only fallback) publisher сверяет все готовые payload и markers с лимитами закреплённого профиля VCS-адаптера, где явно заданы единицы и пределы. Превышение → `failed/publication_payload_too_large` до отправки этого варианта, без усечения findings или пересборки плана. При подготовке `suggestion_unrenderable` позволяет убрать только применяемый блок, сохранив подтверждённое замечание.

**Тело review на `main` (#170).** Проверенный файл (`checked_paths`) — канонический поддерживаемый путь со снимком, у которого `review_patch` не `null` (пустая строка тоже считается проверенной), без `unnamed_paths`; это множество доступных текстовых входов, а не доказательство `fully reviewed` покрытия (#213, см. правило скрытия имён в [§2](#2-фазы-внутри-running-и-трейс-run_actions)). Если допустимые пути есть, но в покрытии присутствует `ignored`-исключение (`review-ignore`) или `classification_unavailable` (#213), `_pack_review_body` (`_names_withheld`) консервативно скрывает все пути и выводит в `**Checked files:**` строку `(список не показывается: имена файлов в этом ревью скрыты)` (#500); встроенные исключения (`generated` — lock-файлы, build output и др., #507) и `binary` список не скрывают, а при отсутствии допустимых путей выводится `(none)`. Backend собирает markdown из `summary`, overview (verdict, checked paths, severity counts) и целых body-only пунктов в пределе **4 000 Unicode-символов** (`REVIEW_BODY_CHAR_BUDGET`). Видимые body-only пункты выбираются по качеству (severity, затем confidence, затем позиция во входе), тем же ключом, что и отбор inline; сохранённый порядок `body_only` не меняется. При нехватке места список путей сжимается строкой «… и ещё N файл/файла/файлов», body-only — строкой «**Ещё N находка/находки/находок:** {run_url}» (без `PORTAL_URL` — та же строка без ссылки, как у check-run §7). Числительное согласуется: 1 файл/находка, 2 файла/находки, 5 файлов/находок. Если сам префикс (summary + overview) длиннее бюджета и переносить в футер нечего, тело не усекается. Если body-only находки есть, но тело не помещается и после перепаковки, оно обрезается по символам (`review_body_budget_degraded: true`), что может срезать конец summary. Числа в check-run GitHub считаются по `publication_action`: `inline` — `publish_inline`, «в теле ревью» — `publish_body`, «подавлено дубликатов» — `suppressed_duplicate` (только при N > 0). Markdown не разбирается. GitLab check-run не вызывается.

### 5.3 Деградация deep → fast (SD §13)

`deep` относится к фазе 3: до неё API принимает для репозитория только `fast`, а реконсилер не публикует в `review.run.deep` (#52). Таблица ниже описывает поведение фазы 3.

| Причина | Когда проверяется | Что происходит | `runs.engine` | Итог |
|---|---|---|---|---|
| Остаток дневного бюджета Workspace < лимита deep ($3) | при claim deep-Run | Run выполняется как fast тем же воркером deep-пула | → `fast` | путь fast; не `failed` |
| Таймаут SandboxEngine, 10 мин | в фазе движка deep | тот же Run продолжается как fast; дедлайн fast отсчитывается от fallback | → `fast` | путь fast; не `failed` |
| Остаток дневного бюджета < лимита fast ($0.50) | при claim любого Run | Run не запускается | — | `skipped`, `budget_paused` |

Оба fallback пишут действие `engine.fallback` (§2). Это заменяет формулировку SD §13 «failed с фоллбэком на fast»: `failed` терминален. Retry после fallback идёт в `retry.*.fast`.

---

## 6. Каталог `error_code`

`runs.error_code` (`String(100)`, Zod `errorCode: string | null`): для `failed` — причина сбоя, для `cancelled` и `skipped` — причина завершения, в остальных состояниях — `null`. Новые коды миграции не требуют. Технические детали пишутся в `error_message` и `run_actions`, в check-run они не попадают (исключение — диагностическая ссылка policy-ошибки и совпавшее слово из `repositories.skip_title_keywords` в `title_keyword_matched`, но никогда не заголовок PR). Для `llm_payment_required` публичный check-run показывает только нейтральный текст: код остаётся в `runs.error_code` и UI, но не выводится в summary check-run. Для `failed` к тексту добавляется ссылка на прогон в UI. Тексты причин снятого origin предназначены для UI: check-run через снятую установку не отправляется. HTTP-отказы rerun описаны в [§6.1](#61-http-отказы-rerun).

Строки таблицы ниже без пометки описывают коды, которые `main` уже пишет в `runs.error_code`.
Пометки **цель #107, код пока не пишет**, **цель #306 Ч.2 для инкремента и #107 для полного Run, код пока не пишет** и **цель #306 Ч.3, код пока не пишет** — контракты PIPELINE_SPEC / CONTEXT / INCREMENTAL_REVIEW_AND_LIMITS_SPEC, но runtime на
`main` этот код пока не присваивает (типично — восстановление и лимиты payload GitHub §5.2, инкрементальная публикация и DoS-квоты Ч.3).

Коды в `review.finalize.change_summary.error_code` (§2, §4.5) — не `runs.error_code`: это
исход необязательного вызова агента «что изменилось». Там встречаются и коды, которые в
таблицах ниже ведут к `failed` (`verification_deadline_exceeded`, `budget_exceeded`,
`llm_unavailable` и другие), но для агента они значат только одно: его текста в теле нет.
Прогон завершается так же, как без агента.

<!-- SYNC: множества error_code в §6 и §6.2 должны совпадать с KNOWN_ERROR_CODES -->
| `error_code` | Состояние | Класс | Retry | Текст автору PR (summary check-run) |
|---|---|---|---|---|
| `llm_timeout` | `failed` | LLM | да: шлюз, fallback, прогон | Модель не ответила вовремя. Прогон можно перезапустить из UI. |
| `llm_rate_limited` | `failed` | LLM | да | Провайдер модели ограничил частоту запросов. Перезапустите прогон позже. |
| `llm_payment_required` | `failed` | LLM | fallback, если настроен; ротации ключей, повтора той же модели и retry прогона нет | AI-ревью временно недоступно. |
| `llm_unavailable` | `failed` | LLM | да | Провайдер модели недоступен. |
| `llm_invalid_output` | `failed` | LLM | repair и fallback; прогон — нет | Модель вернула ответ не по контракту. |
| `llm_context_overflow` | `failed` вне ревью (на ревью-вызове деградирует в `succeeded` по §2) | LLM | сокращение необязательного контекста по §5.1 и CONTEXT_AND_VERIFICATION_SPEC §4.1; деградация ревью-вызова регламентируется §2 (Refs #461); вне ревью — прогон не повторяется | Деградация ревью-вызова описана в §2; для `failed` (`conventions` / исторических записей): PR не помещается в контекст модели. |
| `budget_exceeded` | `failed` | локальный бюджет Run (§4.5) | нет | Превышен лимит стоимости прогона. |
| `deadline_exceeded` | `failed` | время | нет | Прогон не уложился в лимит времени. |
| `diff_fetch_failed` | `failed` | GitHub | да: прогон | Не удалось получить дифф из GitHub. |
| `bitbucket_fetch_failed` | `failed` | Bitbucket Cloud, обязательное чтение | да: прогон, не более 3 попыток | Не удалось получить данные ревью из Bitbucket. |
| `bitbucket_request_budget_exceeded` | `failed` для обязательного чтения (`succeeded` с пометкой «Ограничение контекста» при сбое в необязательном контексте) | Bitbucket Cloud, лимит 800 HTTP-запросов на попытку; необязательный контекст ограничен первыми 400 запросами, остальные оставлены для конвенций и `pr_meta` | нет для обязательного чтения; при достижении лимита в необязательном контексте сборка продолжается по diff с записью `degraded_error_codes` / `error.code` в `context.build` и пометкой в тексте ревью | Лимит запросов к Bitbucket для ревью исчерпан. |
| `bitbucket_response_budget_exceeded` | `failed` для обязательного чтения (`succeeded` с пометкой «Ограничение контекста» при сбое в необязательном контексте) | Bitbucket Cloud, 32 MiB суммарных байт HTTP-ответов на попытку; необязательный контекст имеет отдельный байтовый потолок, чтобы оставить резерв для обязательных чтений после него | нет для обязательного чтения; при достижении потолка в необязательном контексте сборка продолжается по diff с записью `degraded_error_codes` / `error.code` в `context.build` и пометкой в тексте ревью | Исчерпан бюджет ответов Bitbucket для одного прогона. |
| `bitbucket_invalid_response` | `failed` | Bitbucket Cloud, некорректный ответ при обязательном чтении | нет | Bitbucket вернул некорректные данные для ревью. |
| `bitbucket_source_unavailable` | `failed` | Bitbucket Cloud, исходный fork недоступен через разрешённый источник | нет | Нет доступа к исходному fork-репозиторию Bitbucket. |
| `bitbucket_review_limit_exceeded` | `failed` | Bitbucket Cloud (legacy): исторический код до #314 Ч.2 при превышении предела файлов; новые прогоны пишут общий код `too_many_files` (`bitbucket_vcs.py`, `review_context_stage.py`), а этот код сохранён как алиас для чтения/рендера исторических строк `runs.error_code` | нет | PR Bitbucket превышает лимит файлов для ревью. |
| `bitbucket_engine_unsupported` | `failed` | Bitbucket Cloud, выбранный движок ревью не поддерживается | нет | Выбранный движок ревью не поддерживается Bitbucket. |
| `commit_messages_fetch_failed` | `failed` | GitHub | да: прогон | Не удалось получить сообщения коммитов PR из GitHub. |
| `bitbucket_commit_messages_fetch_failed` | `failed` | Bitbucket Cloud | да: прогон, не более 3 попыток | Не удалось получить сообщения коммитов PR из Bitbucket. |
| `pr_base_changed` | `failed` | GitHub, GitLab, Bitbucket Cloud (`#237`) | нет | Целевая ветка PR изменилась после запуска ревью. Перезапустите ревью из UI. |
| `github_forbidden` | `failed` | GitHub | нет | У GitHub App нет доступа к репозиторию или PR. |
| `github_publish_failed` | `failed` | GitHub | до 3 безопасных повторов §5.2; прогон — нет | Не удалось завершить публикацию ревью в GitHub. |
| `gitlab_forbidden` | `failed` | GitLab (#97) | нет | check-run GitHub не вызывается |
| `gitlab_publish_failed` | `failed` | GitLab (#97) | до 3 пауз 2 с / 8 с / 30 с внутри публикации; прогон — нет | check-run GitHub не вызывается |
| `bitbucket_forbidden` | `failed` | Bitbucket Cloud | нет | Нет доступа к PR или публикации; статус Bitbucket публикуется отдельно, GitHub check-run не вызывается. |
| `bitbucket_publish_failed` | `failed` | Bitbucket Cloud | безопасные повторы и восстановление по маркерам в пределах publisher-дедлайна; прогон — нет | Публикацию comments не удалось завершить; GitHub check-run не вызывается. |
| `publication_payload_too_large` — **цель #107, код пока не пишет** | `failed` | payload | нет; выбранный вариант не отправляется | Результат превышает лимит публикации VCS. |
| `publication_outcome_unknown` | `failed` | доставка GitHub | только последующая сверка чтением, автоматический повтор POST запрещён | Исход публикации не удалось подтвердить. Требуется сверка. |
| `legacy_publication_unresolved` — **цель #107, код пока не пишет** | `failed` | legacy-доставка GitHub | нет автоматического POST | Не удалось однозначно восстановить прежнюю публикацию. |
| `verification_context_overflow` | `failed` | verifier | нет | Обязательные данные проверки не помещаются в контекст. |
| `verification_invalid_output` | `failed` | verifier | bounded repair/fallback по §4.5; прогон — нет | Проверяющий вернул ответ не по контракту. |
| `verification_unavailable` | `failed` | verifier | да, сохранённые candidates/manifest checkpoint; максимум 3 попытки | Проверяющий временно недоступен. |
| `verification_budget_exceeded` | `failed` | бюджет | нет | Бюджета недостаточно для обязательной проверки. |
| `verification_deadline_exceeded` | `failed` | время | нет | Недостаточно времени для обязательной проверки. |
| `snapshot_integrity_error` — **цель #306 Ч.2 для инкремента и #107 для полного Run, код пока не пишет** | `failed` | diff/контекст | нет, требуется новый Run | Закреплённый scope/coverage/digest или идентичность пути инкремента не прошли проверку. Ревью не опубликовано; запустите новый Run. На `main` пишется `policy_snapshot_integrity_error` только для снимка политики. |
| `lease_expired` | `failed` | инфраструктура | да: реконсилер | Обработка прервалась 3 раза подряд. |
| `internal_error` | `failed` | прочее | да: прогон | Внутренняя ошибка сервиса. |
| `superseded` | `cancelled` | отмена | — | В PR новый коммит — ревью будет для него. |
| `commit_not_found` — **цель #306 Ч.2, код пока не пишет** | `cancelled` | VCS / публикация | — | GitHub не принял закреплённый коммит для PR (POST 422 с диагностикой `commit_id` вне PR). Запустите ревью на актуальном коммите. |
| `cancelled_by_user` | `cancelled` | отмена | — | Прогон отменён из UI. |
| `pr_closed` | `cancelled` | отмена | — | PR закрыт. |
| `installation_replaced` | `cancelled` | доступ GitHub App | нет | Установка GitHub App заменена. Создайте новый прогон после обновления доступа. |
| `installation_unavailable` | `cancelled` | доступ GitHub App | нет | Исходная установка GitHub App недоступна. Обновите доступ перед новым прогоном. |
| `repo_disabled` | `skipped` | отбор | — | GitHub check-run не создаётся; Bitbucket публикует `STOPPED` (см. §7.1) |
| `rule_not_matched` | `skipped` | отбор | — | Целевая ветка PR не подходит под фильтр веток репозитория. |
| `title_keyword_matched` | `skipped` | отбор (RunGuard T5, #447) | — (возврат на том же `head_sha` создаёт `trigger = rerun` при правке заголовка / `reopened` / лейбле `ai-review`) | В заголовке PR найдено слово `` `{keyword}` `` из настроек репозитория, ревью пропущено. Чтобы запустить ревью, уберите его из заголовка или перезапустите ревью в портале. |
| `budget_paused` | `skipped` | бюджет | — | Дневной бюджет исчерпан, ревью на паузе. |
| `rate_limited` | `skipped` | лимит частоты (RunGuard T5, `attempt = 0`, `webhook`/`manual`: PR 3/5 мин и 10/ч, repo 30/ч и 100/24 ч, workspace 120/ч и 500/24 ч по `started_at`; `rerun` не блокируется) | — | Превышен лимит частоты запусков ревью. Требуется новый пуш в PR или ручной перезапуск из UI. |
| `too_many_files` | `failed` | VCS / лимит размера PR (единый `pr_limits.py`: GitHub >3 000 файлов в `github_vcs.py`, Bitbucket >200 в `bitbucket_vcs.py`, GitLab >200 или `"1000+"` в `gitlab_vcs.py`; битый JSON GitLab остаётся `diff_fetch_failed`) | нет | В PR слишком много изменённых файлов (лимит 3 000 для GitHub, 200 для Bitbucket и GitLab). Разбейте PR на меньшие части. |
| `pr_diff_too_large` | `failed` | VCS / лимит размера PR (единый `pr_limits.py`: инкрементально на L2 ingestion до `review-ignore` и `StoreDiffSnapshot` при >100 000 сырых строк или >20 MiB UTF-8 патча) | нет | Суммарный размер диффа PR превышает допустимый предел (порог >100 000 строк или >20 MiB патча). Разбейте PR на меньшие части. |
| `all_changes_ignored` | `skipped` | политика после claim | — | Все изменения исключены из AI-ревью. |
| `no_changes` | `skipped` | достоверно пустой diff после claim | — | В PR нет изменённых файлов. Ревью не выполнялось. |

Для Bitbucket Cloud суммарный предел HTTP-ответов одной попытки — 32 MiB.
Необязательный контекст получает по байтам не больше
`min(remaining // 2, max(0, remaining - 6_422_528))`: фиксированные
6 MiB + 128 KiB оставлены для двух последующих canonical PR-проверок
(до 2 MiB каждая), двух страниц commits (до 1 MiB каждая) и выбранных
conventions files (до 128 KiB). Если остатка не хватает, контекст не
делает нового provider-запроса и ревью продолжается по diff. Обход
каталогов ограничен числом запросов, но этот байтовый резерв не даёт
гарантии для произвольно длинной пагинации. Исчерпание общих 32 MiB при
обязательном чтении остаётся терминальным.

«Retry: да» означает T9 при `attempt < 3`. `summary_only` — не код: такой Run заканчивается `succeeded` с `summaryOnly: true` (§2).

Полный каталог policy-кодов и безопасная диагностика `source_path`, `policy_base_sha`, nullable line/column/limit/actual заданы в [RULES_FORMAT_SPEC §9](RULES_FORMAT_SPEC.md#9-ошибки-и-наблюдаемость); все эти коды входят в контракт pipeline:

| Коды | Исход и retry |
|---|---|
| `policy_document_too_large`, `policy_document_decode_error`, `policy_document_control_character`, `policy_document_type_unsupported` | failed без retry; точная причина документа, без полного содержимого в публичном сообщении |
| `policy_ignore_block_duplicate`, `policy_ignore_block_nested`, `policy_ignore_block_unclosed`, `policy_ignore_info_invalid`, `policy_ignore_pattern_invalid`, `policy_ignore_limit_exceeded`, `policy_match_budget_exceeded`, `policy_prompt_budget_exceeded` | failed без retry; правила не заменяются пустыми и не усекаются |
| `policy_access_denied`, `policy_revision_unavailable`, `policy_snapshot_integrity_error`, `policy_context_violation` | failed без retry; никакой смены закреплённой ревизии/профиля; context violation останавливает отправку |
| `policy_fetch_transient`, `policy_rate_limited` | T9 с общими лимитами/дедлайном, затем failed после 3 попыток; Retry-After учитывается |

Необязательное tree-proof empty_file не является чтением policy: ошибка,
response >1 500 000 байт, truncated/duplicate/mismatched tree либо отсутствие
regular mode оставляют missing_patch/incomplete, не failed и не ignored.
Cancellation/deadline распространяются по общему контракту.

Достоверно отсутствующий документ — `presence=missing`, не ошибка; ошибка доступа/чтения — не missing. T из CVS §2.2 (`unsupported_path`, `identity_unresolved`, `too_large`, `unsupported_change`), `ast_*`, `rag_*`, `insufficient_context` и технические drops отражают coverage reasons, сами по себе не переводят Run в failed; их влияние на полноту — CONTEXT_AND_VERIFICATION_SPEC §8.1/§8.4. Состояние индекса RAG v1 и отбор кандидатов не задают `runs.error_code`: выключенный тумблер, `rag: not_ready`, отказ или превышение лимитов индекса дают ревью без RAG. Статусы индекса и их коды (`limit_exceeded:*`, `archive_unsafe`, `last_error_code`) — состояние индекса на его строке, а не `error_code` Run ([ADR 0001 §7](adr/0001-graph-rag-v1.md#7-лимиты-индексации)). Исключение — общий pre-send guard: блок с ревизией индекса вместо ревизии PR даёт `failed/policy_context_violation`, как для любого источника. `policy_path_invalid` больше не используется для локального нарушения контракта пути. Если источник нельзя надёжно изолировать или нарушена целостность снимка, сохраняется `failed/snapshot_integrity_error`; попытка отправить запрещённый источник — `policy_context_violation`. Непроверенные кандидаты не становятся публичным результатом.

---

### 6.1 HTTP-отказы rerun

`POST /api/runs/{id}/rerun` возвращает:
- **HTTP 429 Too Many Requests (`цель #306 Ч.3, код пока не пишет`):** при превышении любого из четырёх лимитов частоты перезапусков (более 3 перезапусков на PR за 15 минут по `code_change_id`, более 10 на пользователя за 1 час по `runs.triggered_by` [при `triggered_by IS NULL` окно пользователя пропускается], более 20 на репозиторий за 1 час или более 60 на воркспейс за 1 час, [INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md §7.4.1](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md#741-ручной-перезапуск-прогона-post-apirunsrun_idrerun)). Сериализуется строгой транзакционной блокировкой `pg_advisory_xact_lock(hashtext('rerun_rate:' || workspace_id::text))`. Возвращает заголовок `Retry-After: <секунды>` (до освобождения ближайшего слота по `min(created_at)` в сработавшем окне) и тело `{"detail": "rerun_rate_limited"}` строго по схеме `ErrorResponse`; в рамках реализации Ч.3 в операцию `rerunRun` [`contracts/openapi.yaml`](../contracts/openapi.yaml) добавляется ответ `"429"` с заголовком `Retry-After` и схемой `ErrorResponse` по образцу `BitbucketRateLimited`.
- **HTTP 409 Conflict:** по четырём причинам: у PR есть активный
Run (`queued`, `running` или `publishing`), PR закрыт, ревью репозитория на паузе
или GitHub App недоступна. Во всех случаях тело одинаковое:

```json
{"detail": "the pull request has an active run or is closed, or repository reviews are paused or unavailable"}
```

`detail` возвращает строку ошибки по контракту `ErrorResponse`. Это HTTP-отказ до
создания нового Run, а не `runs.error_code`.

После проверки авторизации и видимости исходного Run порядок решений в
`SqlAlchemyRerunStore.create_rerun` такой:

1. Превышение любого из лимитов частоты перезапусков (`цель #306 Ч.3, код пока не пишет`: более 3 на PR за 15 мин, более 10 на пользователя за 1 час [при `triggered_by IS NULL` пропускается], более 20 на репозиторий за 1 час или более 60 на воркспейс за 1 час под блокировкой `rerun_rate:{workspace_id}`) → 429 (`detail: "rerun_rate_limited"`, заголовок `Retry-After`).
2. Закрытый PR или активный Run → 409.
3. Нет кандидата запуска (в частности, активной версии правил или промпта) → 422.
   Отсутствующая связанная GitHub installation тоже не даёт кандидата; это
   отличается от недоступности существующей установки на следующем шаге.
4. При наличии кандидата пауза репозитория или недоступность App → 409.
5. Иначе создаётся новый Run (`202 Accepted`).

Поэтому приостановленный репозиторий без активной конфигурации получает 422,
если PR открыт и активного Run нет. Проверка доступности учитывает предпочтение
`enabled`, `installation_available` и `deleted_at` установки; сетевого вызова
GitHub для этого нет.

422 имеет два тела в [OpenAPI](../contracts/openapi.yaml): невалидный UUID в пути
даёт `HTTPValidationError` с массивом `detail`, а отсутствие кандидата —
`ErrorResponse` со строкой:

```json
{"detail": "the repository has no active rule or prompt version"}
```

### 6.2 Матрица нештатных условий: стратегия «падаем» или «деградируем»

Для каждого кода из `KNOWN_ERROR_CODES` (в `app/modules/reviews/application/run_failures.py`) определена стратегия обработки: **«падаем»** (`failed`) или **«деградируем»** (`succeeded` с частичным покрытием либо безопасное продолжение по diff без необязательного обогащения). Детальные правила переходов, ретраев и видимости в Check-run / VCS статусах определены в основном каталоге [§6](#6-каталог-error_code) и каталоге текстов ошибок `check_runs.py` (`_ERROR_TEXTS`).

#### Принципы классификации решений:
1. **Деградируем (`succeeded`, `partial`/`none`, `runs.error_code = null` или продолжение без необязательного шага):**
   - Сбой носит локальный характер и не затрагивает безопасность или корректность обязательных правил (`rules.md`, `AGENTS.md`).
   - Исходный diff доступен, обязательный контекст вмещается в бюджет.
   - Для `llm_context_overflow`: пользователь получает честное информативное ревью с перечислением непроверенных файлов (`review_input_incomplete`) и нейтральный статус check-run («проверка неполная»), вместо скрытого падения системы. Для бюджетов Bitbucket (`bitbucket_request_budget_exceeded`, `bitbucket_response_budget_exceeded`): при сбое в необязательном контексте сборщик (`BuildReviewContext` / `rag_context.py`) и стадия (`review_context_stage.py`) продолжают прогон по diff, фиксируют код в `context.build` (`degraded_error_codes` при перехвате внутри сборки или `error.code` при перехвате на стадии), а `FindingsPostProcessor` добавляет строку `**Ограничение контекста:** ...` в опубликованный текст ревью (без понижения статуса coverage самого diff). При исчерпании тех же бюджетов на обязательных чтениях прогон завершается с терминальным отказом `failed`.
   - Реализованные пути:
     - `llm_context_overflow` на стадии ревью: публикуется частичное ревью `NoModelAnswer` со статусом coverage `partial/none` и перечнем файлов (`review_input_incomplete`), без вызова verifier и `change_summary` (§2). Вне стадии ревью (например, на конвенциях) — терминальный отказ `failed`.
     - `bitbucket_request_budget_exceeded` и `bitbucket_response_budget_exceeded`: деградируем только в необязательном контексте; любое обязательное чтение — `failed` (§6). При перехвате внутри `BuildReviewContext` / `rag_context.py` код сохраняется в `degraded_error_codes` ответа `context.build`, а при исключении на уровне `review_context_stage.py` — в `error.code`; анализ продолжается по полному diff, а при публикации (`run_repository.py` → `FindingsPostProcessor`) в шапку ревью добавляется пометка `**Ограничение контекста:** ...`.
2. **Падаем (`failed`, `runs.error_code != null`):**
   - Нарушена целостность правил или политик (`policy_*`): заменять правила пустыми или игнорировать их запрещено (инвариант безопасности).
   - Сбой верификации находок (`verification_*`): публиковать непроверенные (unverified) замечания модели запрещено (инвариант CVS §8 / SD §7).
   - Невозможно получить обязательный diff (`diff_fetch_failed`, `bitbucket_fetch_failed`): без кода анализ невозможен.
   - Исчерпаны глобальные ресурсы или авторизация (`budget_exceeded`, `deadline_exceeded`, `llm_payment_required`, `github_forbidden`).

#### Сводная матрица стратегий по `KNOWN_ERROR_CODES`

<!-- SYNC: множества error_code в §6 и §6.2 должны совпадать с KNOWN_ERROR_CODES -->
| `error_code` | Класс | Стратегия | Обоснование решения (детали состояния и видимости см. §6) |
|---|---|---|---|
| `bitbucket_commit_messages_fetch_failed` | Bitbucket Cloud | падаем | Обязательное чтение истории коммитов PR из Bitbucket API. T9 до 3 попыток с backoff; при исчерпании — терминальный `failed` (§6). Деградация невозможна: анализ версий и конвенции требуют достоверных коммитов. |
| `bitbucket_engine_unsupported` | Bitbucket Cloud | падаем | Запрошенный движок анализа (например, deep/sandbox) не поддерживается в интеграции с Bitbucket Cloud. Терминальный отказ без ретрая. |
| `bitbucket_fetch_failed` | Bitbucket Cloud | падаем | Обязательное чтение diff и проверяемых файлов PR из Bitbucket Cloud API. T9 до 3 попыток с backoff. Без исходного diff анализ невозможен. |
| `bitbucket_invalid_response` | Bitbucket Cloud | падаем | Ответ Bitbucket API нарушает контракт данных или повреждён при передаче (невалидный JSON или схема payload). Без корректных данных продолжение невозможно. |
| `bitbucket_request_budget_exceeded` | Bitbucket Cloud | деградируем | Превышен лимит запросов к Bitbucket API: деградируем только в необязательном контексте (перехватывается в `BuildReviewContext`/`rag_context.py` в `degraded_error_codes` либо в `review_context_stage.py` в `error.code`, ревью продолжается по diff); любое обязательное чтение — терминальный `failed` (§6). Причина фиксируется в логе воркера, в шаге `context.build` и строкой `Ограничение контекста` в тексте ревью. |
| `bitbucket_response_budget_exceeded` | Bitbucket Cloud | деградируем | Превышен суммарный объём ответов Bitbucket API: деградируем только в необязательном контексте (аналогично `request_budget` перехватывается в `degraded_error_codes` или в `review_context_stage.py` с продолжением по diff); любое обязательное чтение — терминальный `failed` (§6). Причина фиксируется в логе воркера, в шаге `context.build` и строкой `Ограничение контекста` в тексте ревью. |
| `bitbucket_review_limit_exceeded` | Bitbucket Cloud | падаем | PR Bitbucket превышает предел файлов diffstat (`HttpBitbucketVcsProvider._diffstat` и `get_merge_base` в `bitbucket_vcs.py`, диффы более 200 файлов). Терминальный отказ без ретрая. |
| `bitbucket_source_unavailable` | Bitbucket Cloud | падаем | Исходный fork недоступен в Bitbucket Cloud (удалён fork или отозван доступ, `bitbucket_vcs.py:_canonical` и `_verify_source`; §6 `bitbucket_source_unavailable` и каталог `check_runs.py`). Деградация невозможна. |
| `budget_exceeded` | Бюджет Run | падаем | Превышен локальный лимит стоимости прогона ($0.50 fast / $3.00 deep). Немедленный останов всех вызовов модели во избежание неконтролируемого перерасхода. |
| `commit_messages_fetch_failed` | GitHub | падаем | Обязательное чтение метаданных коммитов PR из GitHub API. T9 до 3 попыток со backoff; при исчерпании — терминальный `failed` (§6). |
| `deadline_exceeded` | Время | падаем | Истёк глобальный дедлайн выполнения прогона (watchdog 8 мин fast / 10 мин deep с fallback на fast, §3). Воркер обязан немедленно прервать обработку. |
| `diff_fetch_failed` | GitHub | падаем | Не удалось загрузить diff PR из GitHub (HTTP 5xx, таймаут или 429). T9 до 3 попыток с экспоненциальным backoff. Без diff ревью невозможно. |
| `github_forbidden` | GitHub | падаем | HTTP 403 Forbidden (без rate limit) или 404 Not Found от GitHub App API (отозваны права, удалён репозиторий или закрыта установка; `classify_vcs_error` в `app/modules/reviews/infrastructure/vcs_failures.py`; 401 относится к `diff_fetch_failed`). Терминальный отказ. |
| `github_publish_failed` | GitHub | падаем | Доказанный сбой публикации ревью до отправки (сеть при подключении, лимит/5xx на чтении, 4xx-отказ валидации). До 3 безопасных повторов публикации (§5.2); при исчерпании — терминальный отказ `failed`. |
| `internal_error` | Система | падаем | Непредвиденное внутреннее исключение в коде сервиса. Прогон падает в `failed` с логированием полного stack trace для расследования разработчиками. |
| `lease_expired` | Система | падаем | Обработка задачи прервалась 3 раза подряд из-за потери lease воркером (§6; таблица жизненного цикла §1, переходы T12/T13). Восстановление через реконсилер, затем терминальный `failed`. |
| `llm_context_overflow` | LLM | деградируем | На стадии ревью при соблюдении mandatory-бюджетов деградирует в частичное ревью `NoModelAnswer` (`succeeded`, coverage `partial/none`, `review_input_incomplete`, §2); вне ревью (например, на `conventions`) — терминальный отказ `failed`. |
| `llm_invalid_output` | LLM | падаем | Ответ модели не является валидным JSON либо нарушает JSON Schema контракта `ReviewOutput`. Bounded repair + fallback; при исчерпании — `failed`. |
| `llm_payment_required` | LLM | падаем | HTTP 402 от шлюза провайдера LLM (исчерпан баланс токенов). Запрос fallback-модели; при отсутствии — терминальный отказ `failed`. |
| `llm_rate_limited` | LLM | падаем | HTTP 429 от шлюза провайдера после ротации ключей и исчерпания локальных попыток. T9 с учётом `Retry-After`; при исчерпании — `failed`. |
| `llm_timeout` | LLM | падаем | Таймаут ожидания ответа модели (90 с fast / 300 с deep). Повтор в шлюзе, затем fallback; при исчерпании — терминальный отказ `failed`. |
| `llm_unavailable` | LLM | падаем | HTTP 5xx или сетевой обрыв связи со шлюзом провайдера. Повтор в шлюзе, затем fallback, затем T9; при исчерпании — терминальный отказ `failed`. |
| `policy_access_denied` | Политика | падаем | HTTP 403 / отказ доступа к файлу правил в репозитории. Деградация невозможна: правила обязательны к исполнению. |
| `policy_context_violation` | Политика | падаем | Попытка отправить в модель запрещённые политики или нарушить изоляцию правил. Терминальный отказ безопасности. |
| `policy_document_control_character` | Политика | падаем | В документе правил обнаружены управляющие символы: ASCII 0–31 (кроме `\t`, `\n`; `\r` нормализуется), U+007F (DEL) и непарные суррогаты (`RULES_FORMAT_SPEC.md` §3). Защита от prompt injection. |
| `policy_document_decode_error` | Политика | падаем | Ошибка декодирования UTF-8 в файле правил (`rules.md` или `AGENTS.md`). Деградация запрещена: файл должен быть валидным текстом. |
| `policy_document_too_large` | Политика | падаем | Размер файла правил превысил предел raw-документа 65 536 байт (64 KiB, `RULES_FORMAT_SPEC.md` §3). Терминальный отказ. |
| `policy_document_type_unsupported` | Политика | падаем | Необычный тип файла правил в Git: символическая ссылка, submodule/gitlink или Git LFS-указатель вместо обычного текстового файла (`RULES_FORMAT_SPEC.md` §3.1, каталог `check_runs.py`). Терминальный отказ. |
| `policy_fetch_transient` | Политика | падаем | Временный сетевой сбой или HTTP 5xx при загрузке документа правил из VCS. T9 со backoff; при исчерпании — терминальный `failed`. |
| `policy_ignore_block_duplicate` | Политика | падаем | Повторный блок `review-ignore` в одном документе правил (нарушение формата `RULES_FORMAT_SPEC`). |
| `policy_ignore_block_nested` | Политика | падаем | Вложенный блок `review-ignore` внутри другого блока (нарушение формата `RULES_FORMAT_SPEC`). |
| `policy_ignore_block_unclosed` | Политика | падаем | Незакрытый блок `review-ignore` (отсутствуют закрывающие тройные обратные кавычки). |
| `policy_ignore_info_invalid` | Политика | падаем | Некорректная info-строка блока `review-ignore` (недопустимые пробелы или лишние параметры). |
| `policy_ignore_limit_exceeded` | Политика | падаем | Превышен лимит блока `review-ignore` (более 256 непустых строк, маска длиннее 256 байт или более 32 сегментов, `RULES_FORMAT_SPEC.md` §3.3). |
| `policy_ignore_pattern_invalid` | Политика | падаем | Некорректный синтаксис glob-паттерна в `review-ignore` (непарные скобки, экранирования). |
| `policy_match_budget_exceeded` | Политика | падаем | Превышен бюджет шагов сопоставления путей и правил (защита от алгоритмической сложности и ReDoS). |
| `policy_path_invalid` | Политика | падаем | Путь изменённого файла PR, переданный в `IgnoreMatcher.match`, нарушает контракт путей `is_supported_path` (пустой путь, `\` в любом месте, символ категории `Cc`, пустые, `.` или `..` сегменты, более 1024 байт или 128 сегментов, путь не кодируется в UTF-8 (например, одиночный суррогат); штатно такой файл получает `unsupported_path` (RFS §9), а `policy_path_invalid` является защитной страховкой, на `main` недостижим, `RULES_FORMAT_SPEC.md` §9). |
| `policy_prompt_budget_exceeded` | Политика | падаем | Текст обязательных правил превышает выделенный базовый бюджет промпта. Деградация невозможна: правила обязательны к исполнению. |
| `policy_rate_limited` | Политика | падаем | HTTP 429 от API VCS при загрузке правил. T9 с учётом `Retry-After`; при исчерпании попыток — `failed`. |
| `policy_revision_unavailable` | Политика | падаем | Закреплённая базовая ревизия для чтения правил недоступна в репозитории (удалена ветка, force-push), либо её листинг дерева усечён или неоднозначен (запись без mode или с mode не своего типа, имя с `/`, `.`/`..`, повтор имени; `RULES_FORMAT_SPEC.md` §9). |
| `policy_snapshot_integrity_error` | Политика | падаем | Нарушена целостность снимка правил: checksum или версии противоречат snapshot, закреплённый artifact/prompt/tokenizer недоступен или искажён, неизвестные версии `counter_version` или профиля, либо имя изменённого файла нельзя сохранить без потерь (`RULES_FORMAT_SPEC.md` §4.2, §7.2, §9). |
| `pr_base_changed` | VCS / Жизненный цикл | падаем | Базовая ветка PR изменилась во время прогона (retarget до сохранения diff; на GitLab — также при последующих чтениях MR до публикации). Прогон завершается ошибкой `failed` без повтора (§6, §5.2 `pr_base_changed`). |
| `pr_diff_too_large` | VCS / Лимит размера PR | падаем | Суммарный сырой дифф PR превышает потолок L2 ingestion (`>100 000` строк или `>20 MiB` UTF-8 патча, `pr_limits.py`) до `review-ignore` и `StoreDiffSnapshot`. Аварийная остановка без ретрая для защиты памяти воркера и БД (§6, INC §7.5.2). |
| `publication_outcome_unknown` | GitHub | падаем | Неоднозначный сбой после возможной отправки `POST /pulls/{n}/reviews` (`ReadTimeout`, `WriteTimeout`, `RemoteProtocolError` или HTTP 5xx на POST), когда подтвердить наличие ревью чтением за бюджет повторов не удалось (`#732`, §5.2), включая 403/404 на проверочном чтении. Повторный слепой POST заблокирован (`allow_post=False`); терминальный отказ `failed`. |
| `too_many_files` | VCS / Лимит размера PR | падаем | Число изменённых файлов PR превышает предел провайдера (`>3 000` для GitHub, `>200` для Bitbucket и GitLab, `pr_limits.py`). Терминальный отказ без ретрая до вызова модели (§6, INC §7.5.1). |
| `verification_budget_exceeded` | Верификатор | падаем | Исчерпан денежный бюджет verifier на прогон (§4.5, `ReflectionPass.verify_recorded` в `reflection_pass.py`, каталог `check_runs.py`). Публикация непроверенных находок модели запрещена инвариантом безопасности (CVS §8). |
| `verification_context_overflow` | Верификатор | падаем | Обязательный verifier envelope с находками не поместился в окно контекста модели верификатора. Непроверенные кандидаты отбрасывать нельзя. |
| `verification_deadline_exceeded` | Верификатор | падаем | До стадии verifier не осталось безопасного временного окна до глобального дедлайна прогона. |
| `verification_invalid_output` | Верификатор | падаем | Верификатор вернул ответ не по схеме. Repair + fallback; при повторном отказе — `failed` (публикация непроверенных кандидатов запрещена). |
| `verification_unavailable` | Верификатор | падаем | Шлюз или модель верификатора вернули 5xx/недоступны. T9 до 3 попыток, затем терминальный `failed`. |

---

## 7. Check-run бота (SD §8.3)

Этот раздел и все check-run эффекты T4–T18 относятся только к GitHub. GitLab Run
проходит те же lifecycle/retry/cancel guards без mint/update/close GitHub check-run;
сигналы и реконсилер не дают GitLab GitHub authority.

Один check-run на Run (`external_id = run_id`). Он создаётся при первом claim (T4), следующие попытки его обновляют.

Итог `succeeded` выбирается по правилам сверху вниз (#320):

| Условие | `conclusion` |
|---|---|
| summary-only — при любом вердикте и событии ревью (после #365 такой Run останавливается до ревью, находок нет и verdict null, §2; правило защитное) | `neutral` |
| verdict null (partial или coverage none без значимых находок, §11) | `neutral` |
| `blocking` и ревью этого Run отправлено с событием `REQUEST_CHANGES` (§11) — даже если все находки подавлены как повторы и inline-комментариев в POST нет | `failure` |
| `blocking` и событие `COMMENT` (или иное событие кроме `REQUEST_CHANGES`) | `neutral` |
| `clean` (включая ревью с событием `APPROVE` при `reviewEvent = APPROVE`, #463) или `attention` | `success` |

Событие — то, с которым GitHub принял ревью этого Run: `check_run_report` читает `request.review_event` первого шага `github.publish_review` в `run_actions` с `github_review_id` в ответе (значение пришло в `review.publish`, §12, и пишется трассой до T14); трасса читается только при вердикте `blocking`. Настройку `reviewEvent` репозитория при обновлении check-run никто не перечитывает, поэтому `failure` не расходится с ревью этого Run, а повторная отрисовка RunGuard (§1) показывает тот же итог. С #478 событие замораживается на T8 в `final_review_results.publication_plan.review_event`, и T17 пересобирает `review.publish` из плана, а не из настройки — поэтому любой принятый шаг трассы, включая находку по маркеру, несёт исходное событие. Для исторических Run без `final_review_results` T17 пересобирает `review.publish` по текущей настройке, поэтому чтение первого принятого шага отсекает повторную запись после смены настройки; известное ограничение (если ответ на первый POST потерян и до T17 сменилась настройка, первым принятым шагом становится находка по маркеру) остаётся только для таких Run без плана. Без принятой публикации в трассе (или при неизвестном значении `request.review_event`) события нет, и `failure` не ставится. `failed`, `cancelled` и `skipped` — сбой или отказ нашего сервиса — никогда не дают `failure`.

`failure` красит PR, но merge блокирует, только если владелец отметил check `AI Review` обязательным в защите ветки; `neutral`, `success` и `skipped` обязательную проверку проходят. По умолчанию (`reviewEvent = COMMENT`) бот merge не блокирует, как раньше. Обязательный check ждёт PR без Run вечно: без лейбла `ai-review` Run и check-run не создаются (§8.1), пока авто-ревью всех PR (#293) не включено в репозитории. Свой check suite исключён из CI-гейта по `app.id` (§8.1), поэтому собственный `failure` бот не ждёт.

| Итог Run | `status` / `conclusion` | Заголовок | Summary |
|---|---|---|---|
| выполняется | `in_progress` | AI-ревью выполняется | попытка N из 3 |
| `succeeded` | `completed` / `success`, `neutral` или `failure` по таблице выше | AI-ревью: `blocking` / `attention` / `clean` (§11); partial с verdict null — реализованный в #213 заголовок «AI-ревью: проверка неполная»; summary-only — реализованный заголовок «AI-ревью: только сводка»; coverage none — реализованный в #213 заголовок «AI-ревью: нет доступных для анализа изменений» (на snapshot path — без вызовов модели, #130 F5; legacy вызывает модель) | сохранённые summary/counts/coverage и размещение из одного result/варианта (в #107 — FinalReviewResult, включая below_severity_threshold_count), ссылка на прогон; summary-only — одна из причин со ссылкой на прогон: `diff_too_large` — «Построчное AI-ревью не выполнено: превышен лимит diff»; `diff_inventory_incomplete` — «Построчное AI-ревью не выполнено: список изменённых файлов неполон»; `no_reviewable_files` — «Построчное AI-ревью не выполнено: нет проверяемых файлов»; для дельты инкрементального ревью (D-14) также `no_changes` — «Построчное AI-ревью не выполнено: нет изменений в дельте» и `all_changes_ignored` — «Построчное AI-ревью не выполнено: все файлы дельты исключены из проверки»; для инкрементального ревью (`is_incremental = true`) выводится сводная строка: `Инкрементальное ревью (дельта diff_base_commit...head_sha): N новых замечаний, M сохраняющихся активных замечаний PR (всего активных: K)` ([`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md) §6.8); неполнота не называется clean; если порог severity репозитория отсёк N > 0 находок — строка `ниже порога severity: N` (§9) |
| `failed` | `completed` / `neutral` | AI-ревью не выполнено | текст §6 и ссылка; обычно `error_code`, для `llm_payment_required` код скрыт. При verification failure новых findings нет; при `publication_outcome_unknown` (`#732`) существование удалённой публикации не утверждается |
| `cancelled` | `completed` / `cancelled` | AI-ревью отменено | причина §6; до первого claim check-run'а нет |
| `skipped` | `completed` / `skipped` | AI-ревью пропущено | причина §6; T5 создаёт сразу завершённым (кроме repo_disabled), T19 завершает созданный при claim check-run; verdict null |

Ссылка на прогон — `{PORTAL_URL}/runs/{run_id}` (SD §7.3). В summary она есть у `succeeded` (включая partial и summary-only) и `failed`; у выполняющегося, `cancelled` и `skipped` её в summary нет. Тот же URL уходит в `details_url` (кнопка «View more details» в GitHub) при каждом создании и обновлении check-run, при любом итоге. Без `PORTAL_URL` нет ни ссылки в summary, ни ключа `details_url`, и GitHub показывает домашнюю страницу App.

Check-run Run, завершённого без воркера (T6 после первого claim, T13), закрывает RunGuard при доставке сигнала T6 или повторной публикации T13 (§1). Сигнал T6 ждёт не TTL retry-очереди, а только ближайшего свободного consumer пула (`prefetch_count=1`): priority 9 ставит его в голову очереди (`x-max-priority=10` на `review.run.*`, SD §7.1). Напрямую в T6 check-run не закрывается [техлид, #56, 04.10.2026]: у portal-api нет ключа App (SD §8.3; §15, вопрос 1), а webhook-worker ключ App имеет, но check-run не трогает. Состояние check-run пишет только RunGuard вместе с путём worker → publisher (выше): закрытие из T6 гонялось бы с claim и публикацией.

### 7.1 Статус Bitbucket Cloud

Для одного PR и полного `head_sha` бот обновляет один ключ `AI-REVIEW-<30 hex>` на коммите исходной ветки. `queued`/`running`/`publishing` дают `INPROGRESS`, `succeeded` — `SUCCESSFUL`. `failed`, `cancelled` и `skipped` дают `STOPPED` с различными описаниями: соответственно `AI review did not complete`, `AI review cancelled`, `AI review skipped` (для пропуска `title_keyword_matched` (#447 Ч.3) — `AI review skipped: title keyword <keyword>`, где `<keyword>` — только слово из настроек репозитория, никогда не заголовок PR; сбой публикации статуса не меняет Run). Это явное решение для `failed`: сообщить о невыполненном ревью и не выставлять блокирующий красный `FAILED`, по смыслу GitHub `neutral`. Политики Bitbucket, требующие именно успешный build, могут иначе трактовать `STOPPED`; это проверяется при живой приёмке #333.

Для fork-PR статус пишется на исходный коммит токеном подключения репозитория назначения. Если этот токен не может писать в fork, `403` сохраняется как `author_forbidden` и не повторяется до смены credential generation. Локальный mock проверяет адрес, токен и этот отказ; доступность записи для конкретного fork проверяется при живой приёмке #333. Старый Run с тем же PR/head не получает права заменить статус нового Run: порядок определяется `bitbucket_run_origins.run_order`, а состояние сохраняется в `bitbucket_status_publications`.

При `repo_disabled` Bitbucket завершает статус как `STOPPED` с описанием
`AI review skipped`; GitHub для того же отбора не создаёт check-run. Эти
провайдеры показывают разное удалённое состояние, хотя Run в портале получает
`skipped`. При появлении нового source head старый статус `INPROGRESS` остаётся
на прежнем коммите: надо ли переводить его в `STOPPED` после вытеснения Run,
решает техлид (P3-52); локальные тесты не подтверждают поведение merge checks
в приватном Bitbucket.

---

## 8. Триггер (Р-10, D2)

### 8.1 Условие GitHub

`try_enqueue(pr)` (#11) — одна функция для обработчиков вебхуков и для sweep в worker (§8.3). Она решает по состоянию, а не по последнему событию (SD §6.1). Run создаётся, когда выполнены все условия:

| Условие | Проверка |
|---|---|
| На PR стоит лейбл `ai-review` | `code_changes.ai_review_labeled` — наш флаг (§8.2) [техлид, #37] |
| CI зелёный для `head_sha` | REST в момент `try_enqueue`, порядок событий не важен [дефолт]: (а) `GET /repos/{owner}/{repo}/commits/{head_sha}/check-suites` — каждый чужой suite (все, кроме suite нашего App, `app.id`, и suites в `queued` с `latest_check_runs_count = 0` [техлид, #72]) имеет `status = completed` и `conclusion ∈ {success, neutral, skipped}`; (б) `GET /repos/{owner}/{repo}/commits/{head_sha}/status` — combined status `success` или статусов нет (`total_count = 0`; SD §8.2, события `status`); (в) CI есть: хотя бы один чужой suite, кроме `queued` без check run, или статус. При `wait_for_ci = never` проверка не выполняется; при `auto` и отсутствии CI через 2 мин — T2 |
| Нет активного Run по PR | Р-2 |
| Нет Run с `trigger = webhook` для `(PR, head_sha)` | повторные `check_suite.completed` по тому же sha второго прогона не создают; повторить можно только через rerun |

Свой suite исключается из условия. GitHub создаёт его для App с `checks: write`, а завершается он только нашим check-run — без исключения условие ждало бы само себя. Сам check-run бот ставит по-прежнему (§7). `ci_status` в `code_changes` — кэш событий, решение принимается по REST.

Чужой suite `queued` без check run (`status = queued` ∧ `latest_check_runs_count = 0`) тоже исключается из условия и не считается признаком «CI есть» [техлид, #72]. GitHub создаёт suite на каждый push для каждой App с `checks: write`, а пока App не создаст в нём check run, suite остаётся `queued` и не присылает `completed`: ни одно событие не запустило бы повторную проверку, и PR завис бы навсегда. Признак приходит в том же ответе check-suites. `in_progress` и `completed` учитываются всегда, при любом числе check run (`completed` — по `conclusion`), а `queued` с хотя бы одним check run блокирует, как раньше. Нет поля `latest_check_runs_count` в ответе — запуски считаются возможными (подставляется 1), и `queued` блокирует, как до #72: защитное правило, его не убирают [техлид, #80]. Исключение действует и на единственный CI: при `auto`, если к проверке sweep не раньше чем через 2 мин после постановки лейбла или пуша его suite всё ещё `queued` без check run, (в) не выполнено, и sweep (§8.3) запускает ревью до CI; при `always` Run не создаётся до `completed` [техлид, #80]. Отвергнутые варианты, обоснование и оба остаточных риска раннего ревью — SD §6.1.

| `wait_for_ci` | Поведение |
|---|---|
| `always` | ждать зелёного CI без срока; пока нет ни чужих suites (кроме `queued` без check run), ни статусов, Run не создаётся |
| `auto` | как `always`, но если через 2 мин после постановки лейбла или пуша нет ни чужих suites (кроме `queued` без check run), ни статусов — старт без CI (§8.3), в том числе когда единственный CI всё ещё `queued` без check run: ревью до CI (SD §6.1) |
| `never` | достаточно лейбла |

### 8.2 Флаг и повторное ревью после пуша

| Событие | `ai_review_labeled` | Действие |
|---|---|---|
| `labeled`, `label.name == "ai-review"` | `true` | если на текущем `head_sha` последний терминальный Run завершён с `skipped/title_keyword_matched` и нет активного или более позднего Run — создаётся `rerun` на тот же `head_sha` (#447, `triggered_by = sender`); иначе `try_enqueue` |
| `edited` | не меняется | обычный `try_enqueue` не вызывается; если PR открыт, заголовок больше не содержит стоп-слов `skipTitleKeywords` (или стоит `ai-review`), на `head_sha` есть `skipped/title_keyword_matched` без активного или более позднего Run — создаётся `rerun` на тот же `head_sha` (#447, AMQP priority 9, `triggered_by = sender`) |
| Бот опубликовал ревью | не меняется | бот лейбл не снимает, флаг остаётся [техлид, #37] |
| `synchronize` | не меняется | если активный Run в очереди (`state = queued`, независимо от `attempt`) — отменяется (`superseded`, T6); если активный Run уже выполняется (`state = running` после сохранения diff или `publishing`) — доводится до публикации и фиксации квитанций на своем `commit_id` (до сохранения diff `running` отменяется как `superseded` по T11; дефолт лектора, SD §6.3, [`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md) §6.4), а событие `synchronize` получает статус `deferred_run_trigger` (`deferred (active_run)`) либо при ожидании CI-гейта — статус `ineligible` с причиной `waiting_for_ci` ([`WEBHOOK_WORKER.md`](WEBHOOK_WORKER.md) §13) с отложенной перепроверкой по `retry_after`. Завершение T14 первого Run пробуждает `try_enqueue` для нового `head_sha` через сброс `retry_after = now()` и `NOTIFY webhook_work_available`, запуская инкрементальный анализ коммит-дельты (T1-INC, `diff_base_commit = sha_1`) либо полное ревью (при отсутствии опубликованных квитанций). Ожидание длится до перехода предшествующего Run в терминальное состояние (гарантированного дедлайнами RunGuard) без искусственного часового потолка ([WEBHOOK_WORKER.md](WEBHOOK_WORKER.md), Superseded heads) [техлид] |
| `unlabeled`, `label.name == "ai-review"`, не от нашего бота | `false`, если лейбла на PR больше нет (флаг сверяется с текущими лейблами PR) | новые Run не создаются; активный Run доработает |
| `labeled` / `unlabeled` от самого бота (`sender.type == "Bot"`, логин `GITHUB_APP_BOT_LOGIN`) | не меняется | игнорируется (Р-9) |
| `pull_request.closed` | сверяется с текущими лейблами PR: лейбл остался — флаг остаётся [техлид, #56] | активный Run отменяется (`pr_closed`); новые Run не создаются, пока PR закрыт: кандидаты триггера и sweep фильтруют `state = open` |
| `reopened` | сверяется с текущими лейблами PR | если PR открыт с заголовком без стоп-слов (либо с `ai-review`) и на текущем `head_sha` был `skipped/title_keyword_matched` без более позднего/активного Run — создаётся `rerun` (#447); иначе `try_enqueue`; окно sweep отсчитывается заново, только если флаг стал `true` (§8.3) [техлид]; если лейбл стоял всё время, `ai_review_labeled_at` и `ci_status` того же `head_sha` сохраняются [техлид, #56] |

Бота нельзя запросить ревьюером: `POST /repos/{owner}/{repo}/pulls/{pull_number}/requested_reviewers` с `<slug>[bot]` отвечает 201 с пустым `requested_reviewers`, событие `review_requested` не приходит, а GraphQL `requestReviews` принимает только `User` (проверено на staging App, [#37](https://github.com/larchanka-training/dmc-268-api-t6/issues/37#issuecomment-5874776355)). Поэтому триггер — лейбл `ai-review`. Ставить и снимать лейблы может только участник с правом triage и выше ([GitHub Docs](https://docs.github.com/en/issues/using-labels-and-milestones-to-track-work/managing-labels)): внешний автор PR не запустит ревью и не потратит бюджет LLM. События `labeled` / `unlabeled` приходят в подписке `pull_request`, новых прав App не нужно; сам лейбл App создаёт при подключении репозитория (SD §6.9, OQ-8).

### 8.3 Sweep «2 мин без CI»

- **Где:** #34 реализует leader-цикл worker (лидер через `pg_advisory_lock`) с периодом 30 с [дефолт] и вызывает предоставленный #38 `SweepNoCi`. У worker уже есть ключ App (SD §8.3), поэтому REST-проверка не требует новых секретов. Реконсилер portal-api с периодом 5 мин sweep не заменяет.
- **Кандидаты:** #38 выбирает короткой транзакцией PR: открыт ∧ `ai_review_labeled` ∧ репозиторий включён (`enabled`) ∧ `installation_available` ∧ `wait_for_ci = auto` ∧ `ci_status` пуст (исключённый кандидат получает маркер `{"sweep":"excluded"}`) ∧ нет активного Run по PR ∧ нет Run с `trigger = webhook` для `(PR, head_sha)` ∧ прошло ≥ 2 мин с более позднего из `ai_review_labeled_at` и `head_first_seen_at`. `check_suite` и `status` текущего `head_sha` обновляют `ci_status` как кэш; изменение head или состояния лейбла очищает его.
- **Действие:** после завершения транзакции #38 вызывает обычный `try_enqueue(pr)` без `allow_no_ci`; окончательное решение всё так же принимает GitHub REST в `DetermineCiEligibility`. Результат `DEFERRED` (активен Run другого head с запрошенной отменой) кандидата не исключает: sweep повторит его на следующем проходе, в который PR снова попадёт в выборку. Выборка не берёт PR с активным Run, поэтому `DEFERRED` sweep получает, только если такой Run стал активным после выборки; пока он активен, проходы пропускают PR без REST-запроса. При любом другом результате, кроме `ENQUEUED`, #38 помечает кандидата исключённым до изменения head или состояния лейбла, чтобы sweep не повторял REST-запрос каждые 30 с. #34 владеет только лидер-циклом и его расписанием.

---

### 8.4 GitLab MR intake (#169)

MR open/update/reopen проецируются из текущего provider state под отдельным MR lock,
потом проходят provider-specific eligibility и общий enqueue/outbox. Нужны исходный
active connection, неизменный bound target project/head, open MR, enabled/available
repository, active rules/prompt и `wait_for_ci=never`. GitHub `ai-review` label и CI
условия §8.1 к GitLab не применяются. `auto`/`always` не поддерживаются; no-CI sweep,
CI deliveries и code index остаются GitHub-only; deep/RAG для GitLab не поддерживаются.
Close/merge и новый head отменяют прежнюю работу; duplicate receipt/run не создаёт
повторного Run. Admission и selective activation default-off; настройка и live acceptance gate —
[SECRETS](SECRETS.md), транспорт receipts — [WEBHOOK_WORKER](WEBHOOK_WORKER.md).

GitLab attempt использует original stored credential + generation и immutable MR refs.
Policy/conventions: TARGET/START; context: SOURCE/HEAD; old diff: merge-base. Bounded
version/diff/tree/blob readers проверяют полноту и fork/route identities до анализа;
overflow/несовпадение/недоступность не превращаются в complete scope. Mandatory policy,
ignore и context stage выполняются и с provider hook, sources изолированы по attempt.
Shared LLM, usage/cost, postprocess и installed publisher сохраняют общий lifecycle.
При пропуске `title_keyword_matched` (#447 Ч.3) воркер публикует в MR одну заметку
(`POST /projects/:id/merge_requests/:iid/discussions` с маркером `ai-review-skip:title_keyword_matched:<hash>`
по `keyword.casefold()`): текст берётся только из настроенного стоп-слова (через общий
`failure_reason`), никогда не из заголовка MR; повторный пропуск с тем же словом новую заметку
не создаёт, а сбой публикации не меняет Run.
Неподдержанный GitLab/deep завершается через существующий ограниченный retry
`diff_fetch_failed`, без Graph capability. Rotate/revoke retire активные Runs с
`credential_rotated`/`installation_revoked`; новые calls старого credential запрещены.

---

## 9. Выход LLM: `ReviewOutput`

Целевой **ReviewOutput v2** по CONTEXT_AND_VERIFICATION_SPEC §6.1 сохраняет `{findings: [≤10], summary: {problem, done_well, effort}}`, координаты `path/start_line/line` без `side` (внутренне RIGHT) и остальные существующие поля, добавляя каждой finding обязательные **1–8 `evidence_refs`** вида `{block_id,start_line,end_line}`. Все поля обязательны, nullable-поля сохраняют ключ, лишние поля запрещены. SHA и source roles модель не генерирует: backend разрешает их по manifest принятого call. Каждый evidence range должен целиком присутствовать в допустимом кодовом блоке; candidate/previous_output/модельные конвенции доказательством не являются.

Атрибуция v2: `rule_name = ".review/rules.md" | "AGENTS.md" | "service-defaults:<ID>" | null`, где ID — stable check из закреплённого набора; значение задаётся реальным основанием, не случайным именем файла. Обязательного custom-prefix в body нет; backend строит отображение на основании разрешённых `requirement_refs` verifier (RULES_FORMAT_SPEC §8.2). Нельзя чинить ложную атрибуцию приписыванием префикса. Модельное summary сохраняется только как diagnostic output; все публичные поверхности используют backend summary (§11).

**Ссылка на правило в GitHub-комментарии (#465).** Формат и условия — RULES_FORMAT_SPEC §8.2. URL собирается при сохранении findings и хранится в `findings.rule_link` (NULL — без ссылки, у GitLab и Bitbucket всегда), поэтому повторная публикация и T17 сравнивают комментарий с текстом, который ушёл в GitHub. Без совпадения тела находка записывается перенесённой в тело ревью и остаётся без строки `comments`, хотя комментарий на GitHub есть. `findings_hash` включает `rule_link`, когда он есть: маркер ищется по всему PR, и при той же сумме прогон с другой ссылкой принял бы чужое ревью за своё. Находка без ссылки считается как раньше, ключа в JSON нет, поэтому указатель прогона, ушедшего в `publishing` до выката, остаётся действительным. Цена решения: прогон с теми же находками и другой ссылкой публикует новое ревью.

Новая версия схемы, Pydantic, prompt profile, fixtures/eval и storage вводятся согласованно. Будущая v3 добавляет явный `side` сквозь API/storage/hash/eval; для LEFT `suggestion=null`. Старому ответу v1 не приписываются evidence или успешный verifier.

Обязательный отдельный verifier для непустого набора имеет собственную strict-схему из [CONTEXT_AND_VERIFICATION_SPEC §7.2](CONTEXT_AND_VERIFICATION_SPEC.md#72-ответ): ровно одно решение `supported|contradicted|insufficient_context` на каждый входной candidate ID, без новых/дублированных ID, валидные evidence refs своего manifest и requirement refs. Невалидна вся выдача, а не только неудобные решения. Verifier оценивает исходный текст, severity, якорь и suggestion; он не переписывает их и не создаёт findings. Только supported поступает в финальный результат. Предел inline применяется после verifier, излишек supported переносится в тело, не теряя counts.

**Состояние verifier после #133 и #628.** Схемы `review-output.schema.v2.json` и
`verifier-output.schema.v1.json`, исторический prompt `review.verifier.v1.md`
(#133), `review.verifier.v2.md` (#219, fallback `"v2"` для старых snapshots),
текущий активный seed `review.verifier.v3.md` (#628) и unit-сценарии
уже существуют. `ExecuteReviewRun` принимает опциональный `reflection_pass`: при
его передаче вместе с policy snapshot проверка выполняется до публикации.
Snapshot без `reflection_pass` даёт `internal_error` — ошибку серверной сборки
(#216), до генерации и публикации. Это меняет прежний terminal fail без retry
с кодом `policy_snapshot_integrity_error`: теперь действуют повторы прогона по §6
до трёх попыток суммарно, после третьей — `failed` и копия в `reviews.dlq`.
Неготовый snapshot по-прежнему даёт `policy_snapshot_integrity_error` без retry;
`reflection_pass` без snapshot пропускается молча, без предупреждения в логе.
Main #130 F1 передаёт lazy Reflection Pass
через production attempt provider в `app/worker.py`; legacy-версия reviewer сохраняет
прежний путь; F2 seed активировал v4, а после #350 новые runs закрепляют v5, после #498 — v7, после #318 — v8, после #498 Ч.4 — v10;
`SqlAlchemyReviewOutputRepository.get_post_processing_input` в `run_repository.py`
передаёт `allowed_v2_rules=None` inline: у legacy-адаптера нет проверенного manifest.
Явно собранный snapshot-путь передаёт отдельный allowlist в `VerifiedReviewOutput`;
одно наличие строки snapshot не разрешает атрибуцию v2.
Reflection Pass — название реализации обязательного verifier из CVS §7;
наличие компонентов само по себе не выбирает snapshot-путь: в F1 его определяет
закреплённая версия reviewer. F2 seed активировал v4, а после #350 новые runs закрепляют v5, после #498 — v7, после #318 — v8, после #498 Ч.4 — v10;
это не означает внедрение полного lifecycle #107.
GitHub, GitLab и Bitbucket Cloud runs закрепляют общую активную версию
`review.system`; после #350 это v5, после #498 — v7, после #318 — v8, после #498 Ч.4 — v10. Retry существующего Run сохраняет
закреплённый v4, если он был выбран при создании. Ручной rerun из UI создаёт
новый Run и закрепляет текущую активную версию (или версию, выбранную для
репозитория); он не наследует prompt pin старого Run.

**Текущая реализация / legacy v1.** `review/schemas/review-output.schema.json` (draft 2020-12) и Pydantic `ReviewOutput` (`app/modules/reviews/application/review_output.py`) задают существующую форму без evidence; её проверяет `tests/test_review_output_schema.py`. Нынешние prompts в боевом legacy-пути — `review/prompts/review.system.v3.md` (#178/#233) и `review.conventions.v2.md`; это не признак внедрённого ReviewOutput v2. Метки v2 по умолчанию в `PromptBindings` и тестовых fixtures не задают runtime-выбор: при создании Run закрепляются ID активных DB-строк conventions/verifier, а при восстановлении snapshot читаются версии и checksums этих закреплённых строк. Отсутствующие у исторического/частично закреплённого Run pins остаются отсутствующими, bindings — неполными. Существующая семантика ниже описывает legacy-путь и корпус `tests/fixtures/review_output/`; строка о custom-prefix не переносится в новый профиль:

| Правило | Нормализуется в шлюзе (после JSON Schema) | Pydantic напрямую | `validate_findings.py` (eval, #30) |
|---|---|---|---|
| `start_line == line` | заменяет `start_line` на `null` для однострочной находки | отвергает сырой ответ | отвергает сырой ответ |
| `start_line > line` | отвергает | отвергает | отвергает |
| `title` — одна строка без точки в конце | отвергает нарушение | отвергает | отвергает |
| порядок: severity по убыванию, затем confidence по убыванию | стабильно сортирует находки | отвергает сырой ответ | отвергает сырой ответ |
| `summary.problem` — 1 предложение, `done_well` — 1–2 | отвергает нарушение | отвергает | отвергает |
| `rule_name` ↔ префикс `body` «According to custom instructions in '<rule_name>' (» | не проверяет — постпроцессор чинит (lint-filter, шаг 7) | не проверяет | отвергает |

В legacy-пути нормализация выполняется только после проверки JSON Schema: находки проверяются с исходным индексом, затем стабильно сортируются; сырой ответ остаётся в `llm.call`. Прямой `parse_review_output`/Pydantic и `review/scripts/validate_findings.py` строги к сырому ответу. `LLM live run` проверяет нормализованное `.output` и потому не измеряет исходные нарушения порядка или равенства строк. В v2 безопасная нормализация `start_line==line` в null и порядка возможна до freeze candidate IDs; принятый reviewer output далее проходит координаты/evidence/фильтры/verifier, а не сразу публикацию. Invalid output не равен успешному пустому review.

**Порог severity репозитория [техлид, 14.10.2026, #149].** `Repository.severityThreshold` (`all | warning | critical`, значения — §11) задаёт нижнюю публикуемую группу severity. В текущем пути постобработки порог применяет `FindingsPostProcessor.process`: после отбрасывания по lint-шаблонам и дедупликации, до маршрутизации каждой находки по confidence, пути и hunk, до сортировки и предела inline `max_comments`. Предел inline поэтому считается только по находкам, прошедшим порог. В реализованном после PR #133 опциональном пути `ExecuteReviewRun` с `reflection_pass` и policy snapshot Reflection Pass выполняется раньше, и порог применяется к его результату. После #130 F1 worker собирает этот путь; F2 seed активировал v4, а после #350 новые runs закрепляют общий v5, после #498 — v7, после #318 — v8, после #498 Ч.4 — v10; закреплённые v4, v5, v7 и v8 остаются на snapshot-пути, v3 или ниже сохраняет legacy (выше). Находки ниже порога сохраняются с `drop_reason = severity_threshold` и не публикуются ни inline, ни в теле ревью. Их число показывается отдельно и только при N > 0: строкой `**Below severity threshold (<value>):** N` в overview тела ревью и строкой `ниже порога severity: N` в summary check-run (§7). В очереди `StoreReviewOutput` (#213) после фильтрации детерминированно пересобирает summary из оставшихся findings и coverage; отсечённая находка не переносится из raw model summary в API, тело ревью или check-run. Inline legacy `PublishReviewOutput` также учитывает доверенный sent-context; без coverage использует unavailable/partial и backend summary, не clean из пустых findings. Предупреждение о неотфильтрованном model summary относится только к историческому поведению до исправления #213. С #212 порог и `max_comments` читаются из Repository в транзакции создания Run и сохраняются в Run и его policy snapshot; текущий legacy-путь использует эту закреплённую пару даже до подготовки snapshot. Retry того же Run сохраняет настройки, новые runs и rerun получают текущую пару. Исторические Run с обоими полями NULL продолжают читать оба значения из Repository при каждой обработке, включая retry; snapshot таких Run сохраняет NULL. Миграция не выполняет backfill: исходные настройки восстановить нельзя. Legacy-счётчик `below_threshold_count` не меняется. Значение `all` (по умолчанию) поведение не меняет.

**Настройки публикации целевого профиля #107 [техлид, #175]:** порог применяется после обязательного verifier (CVS §7) к supported candidates, до сортировки и `max_comments` (CVS §6.2). `severity_threshold` и `max_comments` фиксируются из Repository в транзакции создания run, входят в неизменяемые привязки и policy snapshot (RFS §7), но не в policy_digest/conventions key; result_digest включает обе настройки. Retry использует те же значения, изменение Repository действует на новые runs/rerun. Закреплённую пару из Run читают оба пути (#212): legacy (≤ v3) и snapshot/verifier (v4 и новее). Чтение Repository во время обработки остаётся только для исторической NULL-пары, на обоих путях — при каждой обработке, включая retry. `policy_digest`, его `schema_version=1` и conventions key не меняются. `FinalReviewResult`, его счётчик и `result_digest` остаются целевой работой #107/#130. Отсечённые supported candidates сохраняются с `drop_reason=severity_threshold`; их число — `FinalReviewResult.below_severity_threshold_count`, а counts/verdict/summary строятся по final findings после порога. Raw model summary не публикуется: backend строит текст из того же final result (CVS §8), поэтому отсечённые находки не просачиваются через summary.

**`suggestion`:**

- Это готовая замена ровно строк `start_line..line` новой версии файла; при `start_line = null` — одной строки `line`. Код должен встать на место этих строк без правок: без прозы, без маркеров диффа (`+`, `-`, `@@`) и без ограждения ```` ``` ````. Блок ```` ```suggestion ```` добавляет публикатор (SD §8.3).
- `null`, если готовой замены нет.
- Применяемый блок публикуется только у supported inline-находки, **все** строки которой существуют, показаны и лежат в одном полном hunk на RIGHT. Пустая строка — удаление диапазона, `null` — отсутствие замены. General finding не получает применяемый suggestion; исходный кандидат остаётся в диагностике.
- Неверный диапазон нельзя обрезать до последней/соседней строки с прежним suggestion. При невозможности корректного rendering подтверждённое замечание публикуется без применяемой замены с `suggestion_unrenderable` (CONTEXT_AND_VERIFICATION_SPEC §9.3).
- Сторону LEFT модель v2 не производит; будущая v3 требует для неё `suggestion=null`.
- **Валидация синтаксиса и структуры предложения (AST validation, #444):** До этапа постобработки `FindingsPostProcessor.process()` все непустые `suggestion` валидируются через изолированный воркер `ast_worker` (`validate_review_suggestions` через порт `SuggestionParser`). Текст замены подставляется в полный исходный файл (`head` blob заранее загружается из `blob_cache` внутри открытой UoW-сессии) строго с разделением по `\n` без искажения CRLF. Если применение предложения вносит синтаксические ошибки (`syntax_error`), дублирует условие (и `initializer` для Go) непосредственно охватывающего `if`/`elif` (`duplicate_condition`, когда число таких вложенных `if` в файле после применения строго больше, чем до) либо завершается с ошибкой применения диапазона (`application_failed`), поле `suggestion` обнуляется в `null`, а сама находка и её комментарий `body` полностью сохраняются (`INFO`-запись с `run_id`, `path`, `line`, `reason`). Если проверка не может быть выполнена (`unsupported_language`, `file_unavailable`, `non_utf8`, превышение `MAX_SOURCE_BYTES` = 262 144 байта `file_too_large`, таймаут разбора 1.0 с CPU / 2.0 с wall slack на файл и 5.0 с CPU на попытку `ast_timeout`, сбой воркера `worker_error`), предложение сохраняется с `INFO`-записью в лог и тем же `reason`. При прохождении проверки запись в лог не создаётся.

**Structured output: текущая schema v1 и исторические прогоны #46.** Строгий режим требует, чтобы все ключи были обязательными, а `additionalProperties` — `false`. Текущая v1 schema этому соответствует: nullable-поля заданы типом `[..., "null"]`. Условие для `start_line` и остальная семантика схемой не выражаются. После ответа шлюз применяет legacy-нормализацию из таблицы выше, затем проверяет Pydantic; остальные нарушения относятся к классу «невалидный JSON» (§5.1). Поддержку ключевых слов существующей схемы проверял ручной workflow `LLM live run` (`.github/workflows/llm-live-run.yml`) в рамках OQ-2; исторический результат — SD §15. Шлюз отправляет схему без `$`-аннотаций на любом уровне, без отдельной вручную написанной копии provider schema. Единственная правка регулярных выражений: Python-only конечный якорь `(?![\s\S])` в конце `pattern` (`rule_name` схемы v2) провайдер получает как `$` — в [ECMA-262](https://tc39.es/ecma262/#sec-compileassertion), диалекте регулярных выражений JSON Schema, `$` без флага `m` совпадает только с концом ввода; локальная проверка остаётся на исходном файле, где этот якорь отвергает завершающий `\n` (#130). Итог #46: strict `json_schema` приняли маршруты Mistral AI (`mistral-small-4`), OVHcloud и Scaleway (`mistral-small-3.2-24b`, `qwen3-coder`, `qwen3.6`), Lyceum (`deepseek-v4-flash`) и Infercom (`gemma-4`); `minimax-m3` отвечал HTTP 400 «does not support JSON schema mode», несмотря на `response_format` в каталоге EUrouter. Strict подтверждён только для маршрута обслуженного вызова; шлюз не отправляет `require_parameters`. В этих прогонах v1 схема принимала `start_line == line`, неверный порядок и два предложения в `summary.problem`: legacy gateway нормализует первые два случая, последнее направляет на repair либо отвергает у fallback. Эти исторические результаты не подтверждают поддержку ReviewOutput v2 или verifier schema на закреплённых маршрутах: после #133 их схемы и Pydantic-модели существуют, F2 активировал v4 через seed, а после #350 новые runs закрепляют v5, после #498 — v7, после #318 — v8, после #498 Ч.4 — v10; поддержка этих контрактов на маршрутах требует отдельной проверки.

---

## 10. Якорь находки (D6)

Канон v2 — `path`, `start_line`, `line`; внутренняя сторона RIGHT, обе стороны сохраняются в DiffMap заранее. Формулы ниже сохраняют проекцию БД/API, но новая реализация обязана проверить каждый элемент диапазона в **одном файле, ревизии, стороне и полном hunk**, разрешение policy и фактическую видимость по manifest. Канонические формулы обхода unified diff, identity rename/copy, нулевых hunks, CRLF/EOF и адаптеров GitHub/GitLab — CONTEXT_AND_VERIFICATION_SPEC §9. Проверки только концов диапазона недостаточно. Поля БД и Zod не переименовываются; поддержка LEFT требует отдельной v3 миграции.

| Слой | Поля | Правило |
|---|---|---|
| LLM (`ReviewOutput`), датасет #30 | `path`, `start_line`, `line` | `start_line = null` — одна строка, иначе `start_line < line`; стороны нет |
| БД `findings` | `file_path`, `line_start`, `line_end`, `side` | `file_path = path`; `line_start = start_line ?? line`; `line_end = start_line != null ? line : null`; `side = RIGHT` (постпроцессор) |
| API / Zod (`ReviewComment`, `FindingView`) | `file`, `oldLine`, `newLine`, `endLine` (+ `side` в `FindingView`) | `file = file_path`; `newLine = side == RIGHT ? line_start : null`; `oldLine = side == LEFT ? line_start : null`; `endLine = line_end` |
| GitHub `POST /pulls/{n}/reviews` | `path`, `line`, `side`, `start_line?`, `start_side?` | `commit_id = Run.head_sha`; `path` из provider filename; `line = line_end ?? line_start`; start-поля только для диапазона, `start_side=side`; `position` не используется |

| Случай | LLM | БД (`line_start, line_end, side`) | API |
|---|---|---|---|
| одна строка 42 | `start_line: null, line: 42` | `42, null, RIGHT` | `newLine: 42, oldLine: null, endLine: null` |
| диапазон 10–14 | `start_line: 10, line: 14` | `10, 14, RIGHT` | `newLine: 10, oldLine: null, endLine: 14` |

UI рисует диапазон `[newLine ?? oldLine, endLine ?? newLine ?? oldLine]`; у однострочной находки `endLine = null`.

Полностью показанный существующий RIGHT-диапазон вне hunk/через несколько hunks может получить `general_only` и пройти verifier для общего текста. Несуществующая/непоказанная строка либо неизвестный путь отбрасываются; evidence из другого файла ложный якорь не исправляют. Нельзя переносить координаты на ближайшую строку или другую сторону. Deletion-only finding без реального RIGHT-якоря в v2 получает `left_anchor_unsupported` и partial coverage; удалённый код при этом может быть evidence. Сторона LEFT, ключи операций §10 и отдельные receipts остаются целевыми. Публикация discussions новой стороны (#97, #171: `position` с `old_line`/`old_path`/`line_range`/`line_code` из DiffMap, маркеры `findings_hash`) уже есть: фаза `gitlab.publish_review`, SD §8.4.

---

## 11. Вердикт и бейджи (D3)

Текущая bounded projection, девять полных текстов причин с квалификаторами,
public-state gate и trusted recovery описаны один раз в §2. Для coverage none
тело review и check-run используют «нет доступных для анализа изменений».

- **Правило #107.** Только итоговые supported findings, inline и general, определяют counts/verdict: critical/high → `blocking`; иначе medium/low → `attention`, включая partial coverage. Только info/пусто дают `clean` лишь при `coverage.status=complete`; partial/none дают `null`. API для ещё не succeeded, failed/cancelled/skipped всегда отдаёт `null`. Summary-only для полного ревью всегда partial/null. Полнота относится к разрешённому scope, исключённые строки не включаются в reviewed; неизвестный счётчик — null, не 0. Технические drops и insufficient context отражаются в coverage (CONTEXT_AND_VERIFICATION_SPEC §8). Для инкрементального ревью (`is_incremental = true`) вердикт PR и итоговые счетчики вычисляются над объединенным множеством активных находок: $F_{\text{active}} = (F_{\text{persisting}} \setminus F_{\text{resolved}}) \cup F_{\text{new}}$, где $F_{\text{resolved}}$ вычисляется по исходам Pass 6b текущего прогона (`RESOLVED_BY_FIX`, `RESOLVED_BY_DELETION`, `RESOLVED_MUTATED`) ([`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md) §6.8). Инкрементальный прогон категорически не может получить вердикт `clean`, если в PR сохраняются незакрытые замечания уровней critical/high, даже при нуле новых замечаний в дельте; при унаследованном partial coverage вердикт становится `null` только если среди активных находок нет замечаний выше `info` (при наличии medium/low сохраняется `attention`, при critical/high — `blocking`). При срабатывании summary-only по дельте (#365) унаследованные активные замечания базы удерживают вердикт PR (`blocking` / `attention`), а при отсутствии сохраняющихся замечаний вердикт остаётся `null`/`neutral`.
- **Где считается в целевом #107.** Backend сохраняет единый immutable `FinalReviewResult` до T8: supported findings, coverage, verdict/counts, детерминированный summary, result digest и publication plan. API, VCS body и check-run используют один result_id и выбранный вариант размещения; чтение не пересчитывает «пусто → clean». Модель verdict не назначает. Прежняя функция по `drop_reason/published` остаётся только legacy-проекцией и не заменяет новый итог.
- **Run detail.** Существующие поля `verdict`, `severityCounts`, `summary {problem, doneWell, effort}` и findings сохраняются. Целевые дополнительные coverage/result bindings требуют обновления OpenAPI/Zod до активации нового профиля. Summary backend описывает только подтверждённые замечания и фактический scope/неполноту; исходный model summary остаётся raw diagnostic output без публичного fallback. Старые runs получают `verification_mode=legacy`, compatibility `coverage=null` («неизвестно»), без выдуманной проверки. В списке PR `latestRun.verdict` берётся из того же сохранённого итога.
- **Бейдж в описании PR (#455).** При включённом `prDescriptionBadge` и подтверждённо публичном GitHub-репозитории (SD §8.2) после успешной публикации в начало описания ставится один помеченный блок с картинкой `GET /api/badges/github/{owner}/{repo}/pulls/{number}.svg`. Картинка — вердикт последнего `succeeded`-прогона этого PR (`clean` → passed, `attention`, `blocking`; иначе нейтральный «no data»), не последнего прогона репозитория. Повтор заменяет блок на месте. Совпадающий блок не записывается. Отказ GitHub не меняет Run. README-бейдж репозитория (#454) остаётся отдельным.
- **Бейджи** ([решение техлида ui#127](https://github.com/larchanka-training/dmc-268-ui-t6/issues/127#issuecomment-6291809919)): подпись бейджа находки в UI — её точный уровень (Critical / High / Medium / Low / Info). Цвет и вариант выбираются отдельно: critical — critical/solid (red), high — critical/dot (red), medium — high/dot (orange), low — warning/dot (yellow), info — info/dot (blue); заливка только у critical. Фильтр «Критичность» сохраняет три группы D3: Critical = `critical` + `high`, Warning = `medium` + `low`, Info = `info`. API по-прежнему отдаёт пять уровней; counts и verdict этим UI-оформлением не меняются.
- **Порог severity репозитория** [техлид, 14.10.2026, #149]: `severityThreshold` называет нижнюю публикуемую группу теми же именами, что группы фильтра UI (`SEVERITY_BADGE_GROUPS`): `all` (по умолчанию) — все пять уровней, `warning` — `critical`, `high`, `medium`, `low`, `critical` — `critical`, `high`. Severity counts, verdict, check-run и UI считаются по набору после порога (§9): они уже читают только находки с `drop_reason IS NULL`, отдельный фильтр не нужен. Поэтому при `critical` ревью, где были только medium/low, получает `clean` вместо `attention` (в ограниченной проекции #213 и целевом профиле #107 `clean` требует complete coverage). `blocking` и `REQUEST_CHANGES` порог не затрагивает: critical/high проходят любой порог.
- **`review_event`** [дефолт + #463]: `COMMENT` (по умолчанию, D8) — всегда `COMMENT`; `REQUEST_CHANGES` — `REQUEST_CHANGES` при `verdict = blocking`, иначе `COMMENT`; `APPROVE` (#463) — `APPROVE` при `verdict = clean` (только при `coverage.status = complete`: неполная проверка даёт `verdict = null` и событие `COMMENT`), `REQUEST_CHANGES` при `verdict = blocking`, иначе `COMMENT` (`attention` или `verdict = null`). По умолчанию `reviewEvent = COMMENT` (включая защиту ветки с обязательными approve: включение `APPROVE` может засчитывать одобрение от бота как review approval, настройка остаётся opt-in).
  - **Последовательные ревью одного GitHub App:** в GitHub у одного ревьюера на PR действует одно состояние решения (`APPROVED` / `CHANGES_REQUESTED`), поэтому новое `APPROVE` заменяет прежний `REQUEST_CHANGES`, а `REQUEST_CHANGES` заменяет прежний `APPROVE`; отправка же `COMMENT` прежнее решение **не снимает**. Если после `APPROVE` в PR пришёл коммит с `attention` или неполным покрытием (`COMMENT`), прежний `APPROVE` бота останется активным, пока в настройках branch protection не включён сброс устаревших одобрений (*Dismiss stale pull request approvals when new commits are pushed*) либо пока не придёт `REQUEST_CHANGES` / ручной dismiss. Точно так же `COMMENT` после `REQUEST_CHANGES` не снимает запрос изменений до `clean` (`APPROVE`) или ручного dismiss.
  - **Взаимодействие с `severityThreshold`:** вердикт считается по находкам уже после фильтрации по `severityThreshold`: при `severityThreshold = critical` (или `warning`) отброшенные находки `medium`/`low` не препятствуют вердикту `clean`, и при полном покрытии бот всё равно опубликует `APPROVE`.
  - **Провайдеры:** GitLab принимает и хранит `reviewEvent = APPROVE`, но на этапе публикации (как и `REQUEST_CHANGES`) шлёт обычные MR comments/discussions без provider-approve; Bitbucket Cloud отклоняет `APPROVE` на API-уровне кодом `bitbucket_review_event_unsupported` (§11, §6.1).
- **Risk Score** (#316): вердикт, прочитанный вместе с полнотой проверки, в блоке Executive summary в начале тела ревью (CONTEXT_AND_VERIFICATION_SPEC §8.2). Это не второе правило вердикта: модель его не назначает, а verdict, counts, `review_event` и `findings_hash` от него не зависят. Полноту определяет coverage, поэтому binary и исключённые политикой файлы оценку не повышают. Skipped и failed прогоны тела не публикуют, блока у них нет.

| Условие | Risk Score |
| --- | --- |
| `blocking` | High |
| `attention` | Medium |
| Summary-only | Medium |
| `clean`: coverage complete, все разрешённые файлы проверены | Low |
| `verdict = null`, coverage неполна: `status=partial` или любая причина в `coverage.reason_counts`, в том числе непроверенный разрешённый файл, `unsupported_path`, `identity_unresolved`, `classification_unavailable`, `unknown_path` и неполный список файлов | Medium |
| `verdict = null`, причин нет: только binary и исключённые политикой файлы | Low |

---

## 12. Сообщения очереди

Топология и общие правила — SD §7.1–§7.2, маршрут retry — §4.3. Таблица фиксирует существующий wire v1. Для нового профиля consumer читает закреплённую версию поведения и publication plan по `run_id`; поля legacy message не заменяют snapshot/result/operation identity. Пока очередь остаётся v1, её schema и диагностический findings_hash могут сохраняться: новый payload/ключ доставки берётся из журнала, не вычисляется из этого hash. Расширение wire-полей требует отдельной версии схемы и согласованного обновления consumer; документационный PR очередь не меняет.

| Сообщение | JSON Schema | Фикстура | Кто → кому |
|---|---|---|---|
| `review.run/v1` | `contracts/schemas/review.run.v1.schema.json` | `contracts/examples/review.run.v1.json` | webhook-worker (T1, T6), worker (sweep, T2), portal-api (T3, T6, реконсилер) → worker |
| `review.publish/v1` | `contracts/schemas/review.publish.v1.schema.json` | `contracts/examples/review.publish.v1.json` | worker (T8), реконсилер (T17) → publisher (MVP — consumer `review.publish` в процессе worker) |
| `index.repo/v1` | `contracts/schemas/index.repo.v1.schema.json` | `contracts/examples/index.repo.v1.json` | worker (`AmqpIndexWakeups`: повторное пробуждение задания и рассылка пробуждений leader-задачей) → индексатор графа в worker (#142) |

При приёме `review.run/v1` consumer переносит immutable provider/workspace/repository/
project/installation/PR/head/base/engine/rule/prompt/trigger claims в обязательный
persisted-origin guard до UUID lifecycle handler. Постоянный mismatch отправляется
сразу в DLQ; отсутствующая/неактивная работа ACK; недоступность reader использует
существующий bounded retry. `attempt`, время, `full_name`, `base_ref` не являются
identity checks. Текущий head/state CodeChange не отбрасывает законный поздний cancel:
mutable lifecycle guards выполняются позже. Paused repository также доходит до обычного
SKIPPED/terminal handling. Schema v1 не меняется; guard transport admission не выдаёт
request credential authority. Все provider HTTP и LLM calls — вне DB transaction.

В `index.repo/v1` `message_id` — UUIDv5 от `repository_id:generation:requested_at` в пространстве имён `MESSAGE_ID_NAMESPACE` ([amqp.py](../app/modules/code_index/infrastructure/amqp.py)); схемой это не выражается (указано в `description`), consumer отвергает в DLQ сообщение с другим id. Фикстура несёт выведенный так id.

Фикстуры — строгий JSON вместо jsonc из SD §7.2. Что изменилось по сравнению с SD §7.2:

| Поле | SD §7.2 | Контракт |
|---|---|---|
| `message_id`, `run_id`, `workspace_id`, `repo.id`, `rule_version_id`, `prompt_version_id` | `"b3c1…"`, `"ws_…"`, `"r_…"`, `"rv_7"` | UUID без префиксов, как в БД; в `review.run/v1` `message_id = run_id` (схемой не выражается — указано в `description`) |
| `message_id` в `review.publish/v1` | `"pub_b3c1…"` | UUID, детерминированно выводится из `run_id`, `head_sha` и `findings_hash` |
| `findings_hash` | `"sha256:…"` | 64 hex в нижнем регистре без префикса, как `comments.findings_hash CHAR(64)` |
| `head_sha`, `base_sha` | `"a3f9…"` | 40 hex |
| `attempt` | попытки считает `x-death` | номер попытки с 1, которую ожидает отправитель: `runs.attempt + 1` на момент публикации, в том числе повторной; поле информационное: при расхождении прав `runs.attempt` (§4.1) |
| `trigger` | `webhook \| manual \| rerun \| dry_run` | enum тот же; sweep и реконсилер сохраняют исходный `trigger`; `manual` и `dry_run` зарезервированы, эндпоинтов для них нет |
| приоритет | «priority 9» у rerun (SD §12) | свойство AMQP, а не поле: rerun и сигнал закрытия T6 — 9, остальные — 0 |

---

## 13. Термин куратора → канон

Имена куратора встречаются только в этой таблице. В коде, схемах и остальных документах — только канон.

| Термин куратора (карточки спринта 2) | Канон | Где в каноне | Задача |
|---|---|---|---|
| `ReviewJob` | сущность `Run`, API-представление `RunSession` | SD §11, §12; `contracts/openapi.yaml` | #34, ui#57, #30 |
| стадии `FETCHING_DIFF` / `PARSING_CONTEXT` / `LLM_PROCESSING` | фазы внутри `running`: `vcs.fetch_diff` / `context.build` / `llm.call` в `run_actions.tool`; новых состояний нет | §2 (D5) | #11, #33, #34, ui#57 |
| `COMPLETED` | `succeeded` (Р-14); `completed` — только статусы GitHub | SD §1, §6.4; §1 | ui#50, ui#57 |
| очередь на Redis с DLQ | RabbitMQ (Р-1): `review.run.*`, `reviews.retry`, `reviews.dlq`; Redis — только кэш (SD §10) | SD §7; §4 | #34, #35 |
| `GET /api/v1/reviews/{id}` | `GET /api/runs/{id}` → `RunDetail`; префикс `/api` без версии (D9) | `contracts/openapi.yaml`, SD §12 | #34, ui#57 |
| список PR | `GET /api/repos/{id}/pulls` → `{items: PullRequestSummary[], nextCursor}` (D11) | `contracts/openapi.yaml` | #34 |
| бейджи Critical / Warning / Info | пять уровней severity — подпись, цвет и вариант бейджа находки; три группы (Critical / Warning / Info) — фильтр в UI | §11, решение ui#127 | ui#57, ui#121, ui#127 |
| «общий скор / вердикт» | `verdict: blocking \| attention \| clean \| null`, сохраняется backend вместе с coverage; скора нет | §11 (D3, #107) | #34, ui#57, #30 (`expected_verdict`) |
| Diff Suggestion; предлагаемый diff-fix (карточка техлида) | `suggestion` находки: замена строк `start_line..line`; `null` — замены нет | §9 | #33, ui#57 |
| запуск по `opened` / `synchronize` | конъюнкция Р-10: стоит лейбл `ai-review` ∧ CI зелёный; `synchronize` отменяет Run в очереди `queued` (T6), а уже выполняющийся после сохранения diff доводит до публикации (T14; до сохранения diff `running` отменяется по T11 как `superseded`) с последующим инкрементальным анализом дельты (T1-INC, SD §6.3, [`INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`](INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md) §6.4) | §8 (D2) | #11 |
| «GitHub / GitLab / Bitbucket» (карточки Инженера 1 и Инженера 3) | GitHub и installed GitLab intake/fast/publication реализованы; GitLab default-off и live acceptance gate сохраняются. Bitbucket Cloud #333 использует отдельные signed receipts, UUID-bound PR/head projection, pinned diff/context, inline comments и commit status; live PR evidence ещё требуется | SD §8.1, §8.4; [задача #333](https://github.com/larchanka-training/dmc-268-api-t6/issues/333) | #97, #333 |
| LLM Gateway с провайдерами и fallback | LLM Gateway (SD §5): ротация ключей внутри шлюза, fallback-модель по §5.1, strict structured output (D7) | §4.5, §5 | #33 |
| хранилище секретов | env из CI; перечень и правила — `docs/SECRETS.md` (роль 3) | SD §13, `docs/SECRETS.md` | #35 |
| инфраструктура DevOps: PostgreSQL и Redis | PostgreSQL 17 + RabbitMQ + Redis (D1) | §14, SD §10, §14 | #35 |
| «Применить Terraform» (карточка DevOps) | окружение staging — курсовой VPS вне Terraform; стеки `terraform/` остаются задокументированной альтернативой, CI продолжает их проверять, apply не требуется | `docs/INFRASTRUCTURE.md` | #35 |
| «по пушу в main/develop» (карточка DevOps) | ветки `develop` нет, базовая ветка — `main`; `main` выкатывается на staging, prod вне спринта | `docs/CICD.md` | #35 |
| «Docker-образы бэкенда, воркеров» (карточка DevOps) | образ один: воркер запускается из того же образа, что `api`, своей командой (#34); per-service образы — вместе с разделением на сервисы (#16), не в этом спринте | SD §14 | #34, #35 |
| Finding «от Теклида» (карточка LLM Gateway) | Обёртка `ReviewOutput`, не `Finding[]`: worker с закреплённым v3 или ниже использует legacy v1; схемы v2 с evidence и verifier, prompt и unit-сценарии существуют после #133, опциональный путь `ExecuteReviewRun` реализован; композиция verifier подключена #130 F1 для закреплённого v4, v5, v7, v8 или v10; F2 seed активировал v4, после #350 новые runs закрепляют общий v5, после #498 — v7, после #318 — v8, после #498 Ч.4 — v10 | §9 | #33, #30, #107 |

---

## 14. Решения

| Вопрос | Решение | Источник |
|---|---|---|
| Р-10 / OQ-1 — триггер и повторное ревью | **закрыт**: конъюнкция Р-10 подтверждена; триггер — лейбл `ai-review`, потому что бота нельзя запросить ревьюером ([#37](https://github.com/larchanka-training/dmc-268-api-t6/issues/37#issuecomment-5874776355)); после пуша — авто-повтор, пока PR открыт и стоит лейбл (флаг `ai_review_labeled`, §8). #38 владеет портом выбора и `SweepNoCi`, #34 — advisory-lock leader-циклом и периодом 30 с. | D2 [техлид]; лейбл вместо запроса ревьюера — [техлид] по #37; определение «зелёного CI» (check suites без своего и combined status `success` или пусто) — REST в `try_enqueue`; guard включает отсутствие webhook Run на `(PR, head_sha)` |
| OQ-2 — модель и бюджет | **закрыт** (#33, пара переназначена в #46): основная `mistral-small-4`, fallback `mistral-small-3.2-24b`; контекст ≥ 60 000 токенов и стоимость fast ≤ $0.50 проверены по каталогу EUrouter, strict `json_schema` у обеих подтверждён на обслуживших маршрутах прогонами workflow `LLM live run` (#46). Первый ответ валиден у `mistral-small-4` в 2 из 3 на ветке #46 (4 из 7 всего), у `mistral-small-3.2-24b` — в 2 из 3 (2 из 4); причина repair в артефактах ветки не сохраняется, в пробах с сырым ответом это была только семантика §9. Подробности — SD §15 | D7 [техлид]; выбор — #33 |
| OQ-3 — `review_event` по умолчанию | **закрыт**: `COMMENT`; поле `reviewEvent` (`COMMENT`, `REQUEST_CHANGES`, `APPROVE`) в `Repository` (§11) | D8, D3 [дефолт], #463 |
| Инфраструктура MVP | PostgreSQL 17 + RabbitMQ + Redis, S3 отложено. В legacy PG хранит summary ContextPayload и большие тела trace отдельно; webhook payload — JSONB, крупные кэш-блобы — `cached_file_blobs`. Для #107 PG дополнительно сохраняет полный policy snapshot, manifests с точными evidence excerpts, candidates/decisions, immutable final result и publication plan (§2); прежнее «только summary» не распространяется на новые доказательства | D1 [техлид, пересмотрено 27.09.2026]; #107 |
| Политика/контекст/проверка/доставка #107 | Целевые §2, §4.5, §5, §9–§11; канон деталей — RULES_FORMAT_SPEC и CONTEXT_AND_VERIFICATION_SPEC. Новые профили включаются после миграций, schema/API/UI и требуемых проверок; legacy runs не получают synthetic verified status | Согласовано пользователем 09.10.2026; реализация отдельно |
| Контракт авторизации | GitHub App user authorization без OAuth scopes; `state` генерирует и хранит SPA. `POST /api/auth/github/callback {code}` → access JWT (15 мин, Bearer) и refresh в httpOnly-cookie (30 дней, ротация, `Path=/api/auth`). Дальше — `POST /api/auth/refresh`, `GET /api/auth/me`, `POST /api/auth/logout`; SSE — fetch-стрим с Bearer. Полный контракт — SD §12 и `contracts/openapi.yaml`, реализация — #11 | D4 [техлид]; access-токен в памяти, подпись в auth-api и проверка публичным ключом в portal-api, граница Workspace по Р-7 — [дефолт] |
| Стадии, вердикт, якорь, retry | §2, §11, §10, §4 | D5, D3 [техлид]; имена `run_actions.tool` в стиле main — [дефолт]; D6 [техлид, формулы — дефолт]; D13 [дефолт] |
| Rerun (T3) | `POST /api/runs/{id}/rerun` создаёт новый Run на текущий `head_sha`; флаг и CI не проверяются. Причины `409`: активный Run, закрытый PR, пауза ревью репозитория, недоступная App; общий `detail` без кода причины и порядок `409`/`422` — [§6.1](#61-http-отказы-rerun) | `409` при активном Run и при закрытом PR — исходный [дефолт]; пауза/недоступность добавлены в [#132](https://github.com/larchanka-training/dmc-268-api-t6/pull/132), контракт настроек уточнён в [#149](https://github.com/larchanka-training/dmc-268-api-t6/issues/149) |
| Происхождение Run в API | `RunSession` отдаёт `trigger` и `createdAt` (§1.1); `delivery_id` не добавляется, решение отложено до отдельной задачи | #112, #106 часть 7 |
| Автоматическое ревью репозитория | Переключатель — существующее `enabled`, новой колонки нет. PATCH `enabled` хранит только предпочтение, `GET` отдаёт `enabled AND installation_available`; новое обязательное поле только для чтения `installationAvailable` отличает паузу от недоступной установки. Лейбл `ai-review` нужен на каждом PR; при `enabled=false` поведение прежнее: проекция PR, precheck, replay, sweep и RunGuard останавливаются; HTTP-отказы rerun — [§6.1](#61-http-отказы-rerun) (SD §6.9) | [техлид, 14.10.2026, #149] |
| Фильтр веток репозитория | `branchFilter: string[]` сверяется с целевой веткой `run.base_ref or pr.target_branch`: `*` — любые символы, кроме `/`, `**` — любые символы, включая `/`, остальные буквальны; пустой список — все ветки; до 20 шаблонов без повторов, правила `422` — SD §12. Проверяет RunGuard при каждом claim, включая rerun: несовпадение → `skipped/rule_not_matched`, check-run `completed/skipped` с причиной (T5, §6). При смене целевой ветки до сохранения diff (на GitLab — при любом чтении MR до публикации) поставленный Run завершается `failed/pr_base_changed` без повтора на GitHub, GitLab и Bitbucket, а пропущенный с `rule_not_matched` head сам в ревью не возвращается — новую ветку проверяет ручной rerun (`#237`). | [техлид, 14.10.2026, #149; решение 01.01.2027, #237] |
| Порог severity репозитория | `severityThreshold: all \| warning \| critical` — нижняя публикуемая группа (§11). Находки ниже порога сохраняются с `drop_reason = severity_threshold` и не публикуются; counts, verdict, check-run и UI считаются после порога, число отсечённых — отдельной строкой только при N > 0 (§7, §9). В legacy применяется после lint/дедупликации, до маршрутизации/сортировки/inline cap; порог и cap закреплены при создании Run (#212), retry сохраняет их, rerun получает текущие; только историческая NULL-пара читает Repository при обработке. Целевой #107 — после verifier (§9, CVS §6.2) | Legacy: [техлид, 14.10.2026, #149]; целевой профиль: [техлид, #175] |

---

## 15. Открытые вопросы

| # | Вопрос | Предложение | Кто решает |
|---|---|---|---|
| 1 | Где работает sweep (§8.3): для REST-проверки нужен installation-токен, а ключ App по SD §8.3 есть только у webhook-worker, worker и publisher | **закрыт**: leader-цикл worker, тот же `try_enqueue` (§8.3) [дефолт] | #34 |
| 2 | REST-вызов check-suites внутри обработчика вебхука может не уложиться в ack p95 < 500 мс (SD §13) | **закрыт**: обработчик REST не вызывает — ack = проверка HMAC и одна вставка квитанции в `webhook_events` (`ON CONFLICT (delivery_id) DO NOTHING`); проекция и `try_enqueue` выполняются в `webhook-worker` после ответа 202 — это и есть запасной вариант строки (SD §6.1; `try_enqueue` из доставки подключён в #52). Замер 04.10.2026 (локальный контейнер на Ryzen 7 PRO 4750U, Docker 29.8.1; `scripts/webhook_smoke.py --count 100`, запросы последовательно, новое TCP-соединение на каждый): p50 5,6–5,8 мс, p95 6,5–7,0 мс, max ≤ 8 мс в трёх прогонах; это не staging, но запас до 500 мс — два порядка | #11; замер — #56 |
| 3 | Статусы коммитов (`status`, SD §8.2) в условии «CI зелёный» | **закрыт**: combined status `success` или статусов нет (§8.1) [дефолт] | #11 |
| 4 | Приходит ли `review_request_removed` после ревью бота (§8.2) | **закрыт**: не применимо — бота нельзя запросить ревьюером, флаг снимает `unlabeled` (§8.2, #37) | #11 |
| 5 | Владелец таблицы тел ответов > 64 КБ и её миграции (§2) | **закрыт**: #34 [дефолт] | #34 |

---

## 16. Проверки

Ниже сохранены команды и ожидаемые результаты существующих проверок контрактов; их выполнение в документационной работе #107 не заявлялось. Команды запускаются из корня репозитория; contract tests без БД входят в required check `Python lint / type / test` (`uv run pytest`). Текущие схемы/тесты покрывают legacy и реализованный snapshot-путь, включая `review.finalize` и `review.publish_start`; остальные требования полного #107 потребуют согласованного обновления схем/корпуса и сценариев [TEST_PLAN.md](TEST_PLAN.md), RULES_FORMAT_SPEC §11 и CONTEXT_AND_VERIFICATION_SPEC §11.

| Контракт | Команда | Что проверяет |
|---|---|---|
| Выход LLM, одна выдача | `uv run python review/scripts/validate_findings.py review/examples/findings.sample.json` | форма по схеме и семантика §9: `OK ReviewOutput 5 items`, при нарушении — exit 1 |
| `ReviewOutput`: схема ↔ Pydantic ↔ скрипт | `uv run pytest tests/test_review_output_schema.py` | одинаковый вердикт трёх проверок на корпусе `tests/fixtures/review_output/` |
| Схема правил и примеры `review/` | `uv run pytest tests/test_review_artifacts.py` | `review/rules/schema.json`; примеры прогоняются через скрипт |
| Сообщения очереди | `uv run pytest tests/test_contract_schemas.py` | фикстуры проходят схемы, мутации (id с префиксом, `sha256:`, лишние ключи) отвергаются |
| HTTP API | `uv run pytest tests/test_openapi_*.py` | валидность OAS 3.1; пути FastAPI есть в спеке; ответы соответствуют схемам; enum `RunStatus` совпадает с Zod. Линт — `npx --yes @redocly/cli@2.57.0 lint contracts/openapi.yaml`, тот же вызов локально и в CI (job `OpenAPI lint`, входит в `needs` у `push-image`): 0 проблем; правила — `redocly.yaml` (`extends: recommended-strict` превращает предупреждения в ошибки), осознанные исключения — `.redocly.lint-ignore.yaml` |
| Спека и ответы API ↔ Zod UI | `uv run pytest tests/test_ui_zod_contracts.py tests/test_openapi_*.py` | ответы API проходят JSON Schema Zod-контракта; 25 общих DTO из `UI_ZOD_COMPONENTS` совпадают со снимком поле в поле, вместе с вложенными: ключи, `required`, `additionalProperties`, тип, nullable, границы, `format`, `enum`; порча спеки валит тест |
| Имена канона | `git grep -nE 'ReviewJob\|COMPLETED\|/api/v1' -- contracts review/schemas` | вывод пустой |

Снимок `tests/fixtures/ui_zod_contracts.json` — JSON Schema 25 Zod-схем ui (`z.toJSONSchema`, режим output). CI сверяет закоммиченный снимок и ui не клонирует, поэтому снимок перегенерируют после каждой правки контракта в ui: в чистом чекауте ui `main` выполнить `pnpm install`, затем из корня api — `DMC_268_UI_DIR=<ui checkout after pnpm install> node tests/generate_ui_zod_contracts.mjs` и перенести sha из `provenance.commit` в `UI_CONTRACT_COMMIT` (`tests/test_ui_zod_contracts.py`). Генератор отказывается работать, если в чекауте есть незакоммиченные правки отслеживаемых файлов (неотслеживаемые на снимок не влияют); `OUTPUT_PATH` задаёт другой файл вывода. Node ≥ 22.22, как `engines` ui, в сборке с type stripping: официальная сборка Node подходит, у дистрибутивной проверить `node -p process.features.typescript` (нужно `strip` или `transform`). Новый общий DTO добавляют в `sources` генератора и `UI_ZOD_COMPONENTS` (`test_ui_zod_snapshot_covers_the_shared_dtos` падает, если они разошлись).

Чего сверка не видит:
- `.refine` / `.superRefine` не выгружаются в JSON Schema, поэтому не сверяются `RepositoryUpdate.minProperties: 1` (в ui — refine в `UpdateRepositorySchema`) и правило «задан `oldLine` или `newLine`» у `ReviewComment` и `FindingView`;
- `pattern` не сравнивается: в снимке это выгрузка `format` (`uuid`, `date-time`), а `format` сравнивается;
- тип значений record (`additionalProperties: {…}`) и `additionalProperties` объекта без `properties` (`RunAction.request`) не сравниваются;
- схема без типа («любой JSON», `RunAction.response`; в Zod — `anyOf: [{}, null]`) считается nullable, её содержимое не сравнивается; объединение из нескольких не-null схем не сравнивается и считается расхождением;
- в снимок не входят query-схемы (`RunListQuerySchema`, `FileSliceQuerySchema`) и `RefreshResponseSchema` (ответ `POST /api/auth/refresh`).

## Bitbucket Cloud path (#333)

Для каждого активного repository binding Bitbucket URL webhook содержит installation ID и portal repository ID; отдельный секрет подписывает `X-Hub-Signature` по исходным байтам. Контракт и коды ошибок — [`BITBUCKET_WEBHOOK.md`](BITBUCKET_WEBHOOK.md). Durable receipt связывает webhook с immutable Bitbucket repository UUID и portal workspace; текущий PR/head перепроверяется перед Run, stale head отменяет старый Run, а точный повтор доставки возвращает `duplicate`. Ключ `(PR, head)` не создаёт второй webhook Run на том же head. Worker читает pinned diff/source/policy; при включённом RAG, доступном индексе и подходящей закреплённой версии промпта добавляет индексный контекст того же tenant/repository/head. До внешнего write publisher проверяет origin и head; маркеры находки и сводки позволяют восстановить уже опубликованное после сбоя. Bitbucket commit status имеет отдельный детерминированный ключ, ledger и reconciler (§7.1). Невозможность полного чтения diff/fork не превращается в clean review. Suggestion пока текстовый inline patch для ручного применения; native REST capability и полный live path остаются приёмочным gate #333.
