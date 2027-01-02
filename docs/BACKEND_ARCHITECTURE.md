# Backend architecture

## Назначение и границы

Этот документ фиксирует границы Clean Architecture, организацию процессов,
правила зависимостей и работу с PostgreSQL. Поля, типы, FK, ограничения и индексы
определены в SQLAlchemy-моделях; дублировать полную схему таблиц в Markdown не нужно.

Артефакты задачи:

- ORM: **SQLAlchemy 2**, типизированный Declarative (`Mapped`, `mapped_column`).
- Миграции: **Alembic**, [первичная ревизия](../alembic/versions/20260913_0001_initial_schema.py).
- Схема: [реестр моделей](../app/bootstrap/db_metadata.py) и ссылки на модули ниже.
- ERD: [Mermaid-исходник](erd/erd.mmd) и [SVG](erd/erd.svg).

[SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) — источник правды о процессах, входных точках,
очередях, потоках данных, retry/lease, безопасности и развёртывании. Здесь описано,
как эти решения отражаются в исходном коде.

### Что реализовано, а что является планом

Реализован путь ревью целиком: приём вебхука и проекция PR, создание Run (`try_enqueue`),
очередь RabbitMQ, worker с LLM Gateway (#33) и GitHub-адаптерами, публикация ревью и
check-run, REST для UI. Дерево слоёв и пять entrypoints ниже описывают целевую организацию
приложения; payment gateway и отдельные сервисы ещё предстоит реализовать. Весь код пока живёт в
одном пакете `app/`; разнесение по сервисам `services/<name>/` (Р-12) реализуется в
PR #10. Текущий Compose поднимает не весь целевой runtime, а backend, worker, разовый
`bootstrap` (миграции и сид промптов), PostgreSQL, RabbitMQ и Redis, в профиле `webhooks` ещё
`webhook-worker` (разбор квитанций вебхуков и
создание Run, [WEBHOOK_WORKER.md](WEBHOOK_WORKER.md)); worker и очередь описаны в разделе
«Worker и очередь (#34)».

## Принципы

- Зависимости направлены внутрь: transport и infrastructure зависят от
  application/domain, но не наоборот.
- Use case не знает о FastAPI, AMQP, SQLAlchemy или SDK провайдера.
- Каждый процесс владеет своей точкой входа, а бизнес-логика сгруппирована по
  модулям, а не по общему техническому слою.
- Внешние зависимости представлены интерфейсами application/domain. Реализации для GitHub, LLM, Stripe, RabbitMQ, Redis и S3
  можно заменить без переписывания use case.

## Слои Clean Architecture

Выбранный стиль — **Clean Architecture**. Бизнес-правила и use cases не зависят от
FastAPI, SQLAlchemy, RabbitMQ или SDK внешних сервисов. Каждый бизнес-модуль делится
на `domain`, `application` и `infrastructure`; entrypoint остаётся отдельным
транспортным слоем.

Зависимости направлены только внутрь: `entrypoints → application → domain` и
`infrastructure → application/domain`. Поэтому use case получает нужную зависимость
как интерфейс, а конкретная реализация выбирается при запуске приложения.

```text
entrypoint / delivery mechanism
  FastAPI route | GitHub webhook | RabbitMQ consumer | scheduled reconciler
                         │
                         ▼
                   application use case
                         │
                         ▼
                 domain interfaces
                         │
                         ▼
infrastructure implementations
  SQLAlchemy | GitHub client | LLM Gateway | RabbitMQ | Redis | S3 | Stripe
```

| Слой | Содержимое | Зависимости |
| --- | --- | --- |
| `<module>/domain` | value objects, правила, доменные ошибки, интерфейсы модуля | только stdlib / небольшие абстракции |
| `<module>/application` | use cases, DTO команд и результатов | domain своего модуля и явно нужные публичные контракты других модулей |
| `<module>/infrastructure` | repositories и реализации внешних зависимостей конкретного модуля | application/domain модуля, внешние библиотеки; исключение — unit of work может построить на своей сессии адаптер `infrastructure` другого модуля (`installation_repository_unit_of_work.py` берёт `workspaces.infrastructure.github_installation_locks`, а `index_purger` обоих UoW модуля `repositories` — `SqlAlchemyCodeIndexPurger`, `index_enabler` UoW настроек — `SqlAlchemyCodeIndexEnabler`, #143) |
| `entrypoints` | FastAPI routers, webhook endpoint, consumers, scheduler, dependency wiring | application-модули и bootstrap |

Для статуса `.review/rules.md` есть узкое инфраструктурное исключение к строке выше:
`repositories.infrastructure.rules_status` собирает read model из таблиц
`integrations.bitbucket.infrastructure` и проверяет поколение credential/binding перед
сохранением результата. `integrations.bitbucket.infrastructure.connection_store` вызывает
`request_rules_refresh` модуля `repositories` в той же короткой транзакции подключения.
`workspaces.infrastructure.github_repository_rebinding` тоже вызывает
`request_rules_refresh` в короткой транзакции перепривязки репозитория после
повторной установки GitHub App.
Владение таблицами остаётся у соответствующих модулей; внешние HTTP-запросы выполняются
между транзакциями claim и save. Application использует свои порты и публичные
application-контракты других модулей (`BoundBitbucketTarget`, `BranchHead`, ошибки VCS),
как описано в таблице слоёв.

HTTP DTO и сообщения RabbitMQ — транспортные модели Pydantic. ORM-модели — детали
persistence-слоя. Ни те, ни другие не пересекают границу application.

Формулировка задания `Router → Service → Repository → LLM Gateway` отражает набор
компонентов, но не обязательную линейную цепочку. В выбранной архитектуре Service
(use case) отдельно обращается к Repository и к LLM Gateway. Репозиторий отвечает
за БД и не вызывает LLM; orchestration остаётся в application.

## Entrypoints

Согласно Р-12 из [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) (утверждён в редакции PR #10),
backend — один monorepo и пять независимо собираемых сервисов: `services/portal-api`,
`services/auth-api`, `services/webhook-api`, `services/worker`, `services/publisher`.
Каждый собирается своим Dockerfile и запускается отдельным контейнером; PostgreSQL,
RabbitMQ и Redis — общая инфраструктура на переходном этапе. Отдельного Event Collector
нет: `usage_events` пишет worker (LLM Gateway), метрики строятся по ним. Схему применяет
одноразовый job `migrator`, а не шестой сервис.

Import path един для всех сервисов: процесс стартует из `services/<name>/app/main.py` —
HTTP-сервисы командой `uvicorn app.main:app`, consumers `worker` и `publisher` командой
`python -m app.main`; `app.main` только импортирует тонкий entrypoint
`app.entrypoints.<entry>` (`portal`, `auth`, `webhook`, `worker`, `publisher`). Entrypoint
декодирует транспортный контракт, получает use case из container и преобразует результат
обратно в HTTP/AMQP. Бизнес-решения в entrypoint не допускаются.

Эта раскладка реализуется в PR #10. До его слияния код — один пакет `app/`
(структура ниже), а `docker-compose.yml` поднимает только `backend` и PostgreSQL.

Сервисы собираются и выпускаются независимо, но это не полностью автономные
микросервисы: на переходном этапе они разделяют схему БД и миграции. Бизнес-модуль не
равен контейнеру. Модели принадлежат модулям; чужие таблицы не изменяются напрямую из
use cases — доступ идёт через публичные интерфейсы. Между сервисами передаются
версионированные сообщения с идентификаторами, не ORM-объекты и не Python-вызовы.

## Интерфейсы и инфраструктурные реализации

Application зависит от узких интерфейсов, сгруппированных по задаче, а не от одного
«god repository».

| Интерфейс | Владелец | Назначение |
| --- | --- | --- |
| `RunRepository`, `ReviewRepository` | `reviews` | состояние прогона и результаты review |
| `RepositoryReader` | `repositories` | настройки репозитория для use cases |
| `VcsProvider` | использующий модуль | минимальные операции конкретного VCS-сценария |
| `ContextProvider` | `reviews` | собирает ограниченный и трассируемый `ContextPayload` для конкретного `head_sha` |
| `LlmGateway` | `reviews` | structured результат анализа неизменяемого контекста |
| `GraphRetriever` | `reviews` | кандидаты графа символов RAG v1 по `repository_id`; реализация — в `code_index.infrastructure` |
| `CodeIndexPurger` | `repositories` | логическая очистка индекса репозитория при снятии доступа и выключении RAG на сессии и в транзакции вызывающего use case; реализация — в `code_index.infrastructure` |
| `CodeIndexEnabler` | `repositories` | запрос полной сборки индекса (создание строки состояния или новое поколение очищенного индекса, с маркером пробуждения) при включении RAG на сессии и в транзакции вызывающего use case; реализация — в `code_index.infrastructure` |
| `CodeIndexStore`, `CodeIndexUnitOfWork` | `code_index` | индекс графа RAG v1 по `repository_id` (fenced-запись, публикация, чтение, очистка, сборка мусора) и граница транзакции модуля; реализация — в `code_index.infrastructure` |
| `CodeIndexMaintenance`, `CodeIndexMaintenanceUnitOfWork` | `code_index` | кандидаты leader-задач индекса без `repository_id` (TTL-очистка, сборка мусора, запросы пробуждения, сверка с HEAD, кандидаты повторного включения и очистки для сходимости, #143); каждый шаг по репозиторию идёт через `CodeIndexStore`; реализация — в `code_index.infrastructure` |
| `PaymentGateway` | `billing` | вызовы Stripe (Customer, Checkout, подписка, счета, возвраты, сверка, проверка вебхуков) вне транзакции БД с `Idempotency-Key`; баланс в `credit_ledger`, а не в Stripe ([ADR 0002 §10](adr/0002-billing-monetization.md#10-stripe)) |
| `UnitOfWork` | общий контракт; расширение в использующем модуле | граница транзакции и доступ к интерфейсам repositories |
| `Clock`, `IdGenerator` | `common` | детерминированные тесты и технические значения |

`LlmGateway` принимает неизменяемый контекст, prompt/rule snapshots и выбранный engine;
возвращает typed findings, usage и нормализованную ошибку. Он не публикует комментарии,
не меняет состояние run и не знает о GitHub.

`ContextProvider` также не знает о публикации или состоянии Run. В MVP container
подставляет `DeterministicContextProvider`: diff, ограниченное окружение, целые файлы
по бюджету и AST/imports (L0–L4 из SYSTEM_DESIGN). `RagContextProvider` — реализация
того же порта для RAG v1 ([ADR 0001](adr/0001-graph-rag-v1.md#5-модуль-индексатор-и-порты)):
через `GraphRetriever` он получает кандидатов графа символов, ставит их в слот
`BudgetAllocator` после L4 и возвращает тот же `ContextPayload`; LLM gateway,
постобработка и публикация не меняются. В коде провайдер реализован слотом RAG сборки
`BuildReviewContext`, кандидатов которого выбирает `ReverseEdgeSelector`.

Прежнее утверждение «RAG не требует новой ORM-модели и миграции» больше не
действует: индекс хранится в PostgreSQL. Таблицами индекса (`code_index_states` —
одна строка на репозиторий, файлы, символы, рёбра, записи импортов;
`repository_id NOT NULL` и `generation` на каждой строке, методов repositories без
`repository_id` нет) и индексатором
владеет новый модуль `code_index`; DDL и миграция (ревизия `20261015_0032`) — #141,
колонки индексатора в `code_index_states` (ревизия `20261017_0034`: ветка и digest
исключений публикации, оценки `stored_bytes` и `pending_bytes` для квот хранения) — #142.
Захват lease, пакетная запись и публикация берут транзакционный advisory lock первым;
захват и пакет читают под ним суммы по строкам состояния других репозиториев (живые
lease, байты Workspace), но не их строки графа.
Процесс индексатора —
отдельный потребитель очереди `index.repo` (exchange `code_index`) со своим каналом
и prefetch в процессе `worker`, не в `webhook-worker` и не в потребителе
`review.run`; вынос в отдельный сервис того же образа контракт не меняет. Сверку с
HEAD default branch, TTL-очистку и физическое удаление строк порциями (сборку
мусора) выполняют leader-задачи `WorkerProcess.leader_tick`.
Порты принадлежат потребителям: `GraphRetriever` — `reviews`, `CodeIndexPurger` и
`CodeIndexEnabler` — `repositories`, `CodeIndexStore` — `code_index`; экстрактор и резолвер AST v1 переиспользуются, а не дублируются.

## LLM Gateway (#33)

Порт — `ReviewModel.draft_review(*, context: ReviewContext)` в
`modules/reviews/application/execute_review.py` и `ConventionsModel.draft_conventions`
в `conventions.py`: use case передаёт неизменяемый контекст, а не отрендеренную строку.
Контракты вызова, общие для application и шлюза, — `modules/reviews/application/llm.py`:
`RunCallContext` (run, attempt, engine, дедлайн попытки, версии промпта и правил —
их передаёт воркер при claim, #34), `LlmCallFailed` с `error_code` из PIPELINE_SPEC §6,
порты `UsageLedger` и `LlmCallTrace`. Подгонка L1-контекста под токен-бюджет —
чистая функция `application/prompt_budget.py`.

| Файл | Что делает |
| --- | --- |
| `infrastructure/llm/settings.py` | профили моделей из env (`LLM_*`), политика PIPELINE_SPEC §3, §4.5, §5.1 |
| `infrastructure/llm/transport.py` | один адаптер OpenAI-совместимого `/chat/completions`, ротация ключей, классы HTTP-сбоев |
| `infrastructure/llm/gateway.py` | `LlmGateway`: дедлайн, переполнение, бюджет до каждого вызова; retry, repair, fallback; ≤ 4 вызовов на попытку |
| `infrastructure/llm/answers.py` | путь разбора ответа: `review-output.schema.json`, затем `parse_review_output`; тексты ошибок для repair |
| `infrastructure/llm/models.py` | `GatewayReviewModel`, `GatewayConventionsModel` — реализации портов |
| `infrastructure/llm_call_trace.py`, `analytics/infrastructure/usage_ledger.py` | `llm.call` — через общий порт `RunTrace` (`add_action` блокирует строку Run и кладёт ответ > 64 KB в `run_action_responses`); `usage_events` — вставкой. Каждая запись — своей короткой транзакцией после вызова; сбой записи трейса логируется и не теряет оплаченный ответ. Расход симуляции песочницы (#311) — в `usage_events` с `rules_simulation_id`, без `llm.call` (PIPELINE_SPEC §4.5) |
| `bootstrap/llm_gateway.py` | сборка шлюза для worker и точка входа `review_case` без БД (eval #30, живой прогон) |
| `application/review_rules_simulation.py`, `application/pasted_change.py`, `infrastructure/simulation_pins.py`, `bootstrap/rules_simulation.py` | ревью вставленного кода песочницы без Run (#311): вставка → строки диффа и DiffMap из одного патча, адаптеры для `ExecuteReviewRun`, версии нового прогона, сборка с `build_simulation_gateway` (PIPELINE_SPEC §4.5) |
| `application/execute_rules_simulation.py`, `infrastructure/rules_simulation_jobs.py` | выполнение симуляции в worker (#311): claim `queued`, дедлайн от `created_at`, результат или код сбоя; UoW без пользователя в отличие от `rules_simulation_store.py` у API |

**Структурный вывод: `response_format` с JSON Schema (`strict: true`).** Выбран потому,
что форма ответа уже задана одним файлом `review/schemas/review-output.schema.json`, и
он соответствует требованиям строгого режима (все ключи обязательны, `additionalProperties:
false`, nullable — `[..., "null"]`, PIPELINE_SPEC §9): шлюз отправляет его как есть, без
корневых `$`-аннотаций, и второй копии схемы не появляется. Tool calling дал бы ту же
схему, но с обёрткой `tool_calls` и лишним рендером аргументов; Instructor — новая
зависимость, которая дублирует наш repair-цикл (PIPELINE_SPEC §5.1 требует ровно один
repair и затем fallback, а не собственные ретраи библиотеки). Путь «JSON по промпту»
(`LLM_STRUCTURED_OUTPUT=prompt_json`, только с `LLM_ALLOW_PROMPT_JSON=1`) — для локальных
и self-hosted моделей в dev и eval: `response_format` не отправляется, ответ проходит тот
же путь разбора. Любой путь заканчивается JSON Schema и Pydantic: семантику, которую
схема не выражает, провайдер не проверяет.

**Подсчёт токенов.** Точные токенизаторы моделей за роутером офлайн недоступны, поэтому
до отправки шлюз оценивает промпт консервативно (`символы / 3`); фактические
`prompt_tokens` провайдера пишутся в `usage_events`, а HTTP 400 о длине контекста и 413
относятся к тому же классу `llm_context_overflow`. Известные ограничения оценки: она не
учитывает размер `response_format` и занижает CJK-текст примерно в 2,25 раза — страховка в
обоих случаях та же, ответ провайдера о длине контекста. Если провайдер не прислал `usage`,
в учёт идёт та же оценка, а не ноль. При возникновении `llm_context_overflow` на стадии
ревью прогон деградирует в `succeeded` по контракту PIPELINE_SPEC §2 (Refs #461).

**Лимит вызовов на попытку.** Шлюз — один объект на процесс; счётчик вызовов ведётся на
`(run_id, attempt)` и общий для `GatewayConventionsModel` и `GatewayReviewModel`, поэтому
конвенции и ревью одной попытки вместе делают не больше 4 вызовов, а `call_no` в `llm.call`
сквозной.

## Целевая модульная структура кода

Код организован **сначала по бизнес-модулю**, а уже внутри модуля — по слоям Clean
Architecture. Это не позволяет превратить `common` в свалку и сохраняет use case,
его интерфейс и реализацию рядом друг с другом.

Дерево описывает пакет `app/` до PR #10. После разнесения по Р-12 у каждого сервиса свой
`services/<name>/app/`, и в его `entrypoints/` остаётся только entrypoint этого сервиса.

```text
app/
  bootstrap/
    config.py                  # env / settings
    container.py               # composition root и DI wiring
    db_metadata.py             # реализован: сбор ORM metadata всех модулей
    logging.py
  common/
    application/
      unit_of_work.py           # реализован: интерфейс управления транзакцией
    domain/
      errors.py                # только базовые технические ошибки
      ids.py                   # UUID/value types, не доменные сущности
      events.py                # межмодульные event contracts
      run_enums.py             # общие значения статуса и движка Run
    infrastructure/
      db/                      # Base, session factory и DB helpers; не модели модулей
      messaging/               # RabbitMQ connection и consumer/publisher helpers
      storage/                 # Redis и S3 infrastructure implementations
  modules/
    workspaces/
      domain/
      application/
      infrastructure/          # Workspace model и repository
    reviews/
      domain/                  # Run, Finding, Comment, Review interfaces, ContextProvider
      application/             # create/execute/publish/cancel/rerun, context orchestration
      infrastructure/          # review models, repos, LLM gateway, deterministic context provider
    repositories/
      domain/
      application/
      infrastructure/
    code_index/                # RAG v1, ADR 0001: индекс графа символов
      domain/                  # логический ключ символа, виды рёбер, статусы индекса
      application/             # построение и обновление индекса, fencing по поколению, очистка
      infrastructure/          # модели индекса, repos, реализации GraphRetriever, CodeIndexPurger и CodeIndexEnabler
    integrations/
      github/                  # общая provider infrastructure: gateway, parser, tokens
      webhooks/
        domain/
        application/
        infrastructure/
    billing/
      domain/
      application/
      infrastructure/          # Payment/CreditLedger models, repos, Stripe implementation (ADR 0002)
    analytics/
      domain/
      application/
      infrastructure/
  entrypoints/
    portal/                    # portal-api: FastAPI routes и response schemas
    auth/                      # auth-api: GitHub OAuth, JWT и сессии
    webhook/                   # webhook-api: GitHub webhook FastAPI app
    worker/                    # worker: review.run, review.simulation и index.repo (RAG v1) AMQP consumers
    publisher/                 # publisher: review.publish AMQP consumer
```

`bootstrap/container.py` — единственное место, где создаются engine, session factory,
GitHub client, LLM gateway и RabbitMQ publisher. Entrypoint запрашивает у container
готовый use case и не собирает зависимости сам. Тесты application-слоя подменяют интерфейсы
fakes; интеграционные тесты проверяют реальные инфраструктурные реализации отдельно.

Engine и сетевые клиенты живут в течение lifespan процесса и закрываются при shutdown
(`await engine.dispose()` и закрытие клиентов). Session и Unit of Work создаются
заново для каждой короткой транзакции, не переиспользуются между запросами, сообщениями
или параллельными asyncio tasks. `bootstrap/db_metadata.py` собирает только описания
таблиц для Alembic и не открывает соединение с БД.

### Что допустимо выносить в `common`

В `common` разрешён только код, который одновременно не содержит бизнес-правил и нужен
минимум двум модулям: настройки, логирование, соединения с инфраструктурой, базовые
идентификаторы, общие ошибки и стабильные event contracts. Нельзя выносить туда
`Run`, `Repository`, `Finding`, review-правила, SQLAlchemy repositories или use cases
«на будущее». Если код используется только одним модулем, он остаётся в нём.

Интерфейс принадлежит модулю, который его **использует**: например `LlmGateway` определён в
`modules/reviews/domain/ports.py`, а реализация лежит в
`modules/reviews/infrastructure/llm_gateway.py`. GitHub implementation живёт отдельно, потому
что его используют reviews, repositories и webhooks, но каждый модуль определяет свой
узкий интерфейс, а не зависит от полного GitHub SDK.

## Транзакции и выполнение review

Application управляет транзакцией через [UnitOfWork](../app/common/application/unit_of_work.py).
[SqlAlchemyUnitOfWork](../app/common/infrastructure/db/unit_of_work.py) создаёт одну
`AsyncSession`, требует явного `commit()` и при выходе откатывает незавершённую
транзакцию и закрывает session, в том числе при исключении.

Конкретный UoW модуля предоставляет application интерфейсы repositories; инфраструктурная
сборка передаёт всем этим repositories одну session. Репозитории могут делать `flush`,
но не `commit`. Application не обращается к `uow.session` — это свойство предназначено
только для инфраструктурной сборки и её тестов.

Узкое исключение —
[`SqlAlchemyUsageLedger.record`](../app/modules/analytics/infrastructure/usage_ledger.py):
после завершения вызова провайдера он записывает `usage_events` в собственной короткой
транзакции (`session_factory.begin()`), чтобы оплаченная стоимость сохранилась при
rollback основного run. Второе узкое исключение (#371,
[ADR 0002 §3.3](adr/0002-billing-monetization.md#33-момент-и-формула-списания)):
[`SqlAlchemyBillingLedgerStore.record_call_debit`](../app/modules/billing/infrastructure/ledger_store.py)
и [`SqlAlchemyBillingLedgerStore.settle_run`](../app/modules/billing/infrastructure/ledger_store.py)
пишут только строки списаний run, их сторно и возвраты по итогу run (`credit_ledger`)
и снятие его удержания, своей короткой транзакцией сразу после `usage_events`, после
commit конечного состояния run или позже из leader-задачи досписания, идемпотентно;
строки, ключи и механика удержаний в #371. Удержание, которое пишется при claim
(гейт 1), поднимается или снимается на гейте 2, пересчитывается при деградации движка
и снимается при выключении `billing_enforcement`, пишет обычный use case (claim,
гейт 2, деградация движка, выключение флага) в собственной транзакции этого use case
через порт модуля `billing`; истечение грантов тоже пишет обычный use case (отдельная
транзакция на каждый workspace). В исключение они не входят. Исключения не
распространяются на обычные repositories и не разрешают сетевых вызовов внутри
транзакции БД.
<!-- SYNC: то же исключение в AGENTS.md, .agents/rules/backend.md §3 п. 3 (авторитетный), здесь и в ADR 0002 §3.3; менять все четыре места вместе -->

План выполнения worker:

1. Короткая транзакция: атомарно захватить доступный Run, проверить state/lease,
   записать владельца и зафиксировать переход. Проверка и изменение не разделяются
   на независимые операции; используются блокировка или условный UPDATE.
2. Вне DB-транзакции: получить контекст и вызвать LLM через gateway. Не удерживать
   транзакцию и блокировки на время сетевых вызовов.
3. Новая короткая транзакция: проверить актуальность lease/state/cancellation,
   сохранить результаты и usage, изменить состояние Run, сделать commit.
4. Только после commit отправить следующее сообщение и подтвердить обработанное.
   Повторная доставка должна быть безопасной. Разрыв между commit и публикацией
   восстанавливается reconciler по состоянию БД согласно SYSTEM_DESIGN; одна
   PostgreSQL-транзакция сама по себе не гарантирует доставку в RabbitMQ.

Вызовы GitHub и Stripe также не включаются в длительную DB-транзакцию. Их retries,
idempotency и reconciliation — часть соответствующего use case, не repository.

Модуль `billing` (план, [ADR 0002](adr/0002-billing-monetization.md)): правила
списаний, гейтов, удержаний и порога расхода, флаг `billing_enforcement` и порядок
внедрения, роли и запись об исключении участника задаёт ADR 0002 (§3.3, §5.2, §8,
§11, §16), механику журнала задаёт #371; здесь они не пересказываются. Этот документ
добавляет к ним только порт `PaymentGateway` (таблица интерфейсов выше) и второе
исключение короткой транзакции выше.

### Worker и очередь (#34)

До разнесения по сервисам (#16) worker является отдельным процессом из того же образа,
что `backend`. Запуск одной командой:

```bash
uv run python -m app.worker        # локально
docker compose up -d worker        # сервис worker в docker-compose.yml
```

Переменные: `DATABASE_URL` и `RABBITMQ_URL` обязательны; `LLM_*` (модель, ключи, при
необходимости base URL) включают ревью через LLM Gateway: шлюз создаётся один раз на процесс,
модели на каждую попытку. Без `LLM_MODEL` worker стартует с предупреждением, а Run проходит
все три попытки (`llm_unavailable` ретраится) и завершается `failed` с сообщением о
ненастроенном шлюзе; `GITHUB_APP_ID` и
`GITHUB_APP_PRIVATE_KEY` необязательны: без них процесс стартует, пишет предупреждение,
а sweep «2 мин без CI», публикация в GitHub (ревью и check-run), consumer `index.repo`
и сверка индекса с HEAD выключены; без consumer выключена и рассылка пробуждений индекса.
Публикацию discussions GitLab включает настроенный runtime (`GITLAB_CREDENTIAL_KEYS`,
`GITLAB_ACTIVE_KEY_ID`, `GITLAB_ALLOWED_ORIGINS`): токен — сохранённый credential
connection, origin HTTP — его `instance_origin`, код добавляет `/api/v4`. Без runtime
шлюз публикаций не собирается, GitLab-прогон остаётся в `publishing` и HTTP к GitLab
нет. Отзыв connection переводит queued, running и publishing в `cancelled` с
`installation_revoked` и стирает сохранённый токен; публикация при неактивном origin
завершается `cancelled` / `installation_unavailable` без нового HTTP. `WORKER_ID`
(по умолчанию `hostname:pid`) пишется в `runs.worker_id`, `PORTAL_URL` даёт ссылку на
прогон в check-run. Некорректный непустой `PORTAL_URL` не даёт worker стартовать;
[проверка и восстановление](SECRETS.md#portal_url) описаны в операторской документации.
`CODE_INDEX_*` (#142) настраивают индексатор графа, а
`CODE_INDEX_TTL_DAYS`, `CODE_INDEX_TTL_INTERVAL_SECONDS`, `CODE_INDEX_GC_INTERVAL_SECONDS`,
`CODE_INDEX_GC_BATCH_ROWS`, `CODE_INDEX_RECONCILE_INTERVAL_SECONDS` и
`CODE_INDEX_RECONCILE_BATCH` (#143, SD §10) — его leader-задачи: все необязательны,
значения по умолчанию — в коде (`.env.example`), недопустимое значение не даёт процессу
стартовать. Их видит worker, запущенный через `uv run --env-file .env`; у `worker` в
`docker-compose.yml` и `deploy/compose/staging.yml` фиксированный список `environment:`,
и значение туда нужно добавить. Так же устроен `RUN_DATA_RETENTION_DAYS` (#457, SD §10): срок
хранения текста диффов и контекстов завершённых прогонов, 90 дней по умолчанию, от 1 до 3650.

При старте worker объявляет топологию SD §7.1 целиком — ревью
([amqp.py](../app/modules/reviews/infrastructure/amqp.py)) и, на своём confirm-канале,
`code_index` ([amqp.py](../app/modules/code_index/infrastructure/amqp.py),
[code_index_worker.py](../app/bootstrap/code_index_worker.py)) — и запускает пять задач:

| Задача | Что делает | Use case |
|---|---|---|
| consumer `review.run.fast` (prefetch 1) | RunGuard, claim по lease, попытка под watchdog, retry и DLQ | [HandleReviewRun](../app/modules/reviews/application/handle_review_run.py) |
| consumer `review.publish` (prefetch 1) | T14–T16: `github.publish_review`, `gitlab.publish_review` или `bitbucket.publish_review` (#333); check-run только для GitHub, Bitbucket commit status обслуживается отдельно | [PublishRunReview](../app/modules/reviews/application/publish_run_review.py) |
| consumer `review.simulation` (prefetch 1, #311) | симуляция песочницы правил: одна попытка, без публикации и Run; свой канал, поэтому симуляция и ревью PR не ждут друг друга. Без `LLM_MODEL` симуляция завершается `failed` с `llm_unavailable` | [ExecuteRulesSimulation](../app/modules/reviews/application/execute_rules_simulation.py) |
| consumer `index.repo` (prefetch 1, #142) | задание графа RAG: claim lease, HEAD default branch, архив, публикация; retry и DLQ по исходу (SD §7.4). Свой `SubprocessSourceParser` и HTTP-клиент; для GitHub нужен GitHub App, для Bitbucket Cloud — keyring и snapshot source. Consumer запускается, если настроен хотя бы один из этих провайдеров | [BuildRepositoryIndex](../app/modules/code_index/application/build_index.py) |
| лидер-цикл (`pg_advisory_lock`, 30 с) | sweep «2 мин без CI» и повторная отправка outbox (`message_published_at IS NULL`, сигналы отмены T6); после них в общем планировщике `LeaderTasks` с единым бюджетом 10 с на тик (#556) по порядку идут leader-задачи индекса графа (#143: `converge`, `dispatch`, `gc`, `ttl`), раз в час очистка устаревших данных прогонов (#457, SD §10) и последней — `reconcile` (где `dispatch` и `reconcile` включаются при наличии настроенного GitHub App или Bitbucket keyring и consumer; `reconcile` берёт остаток бюджета тика, а при наличии бэклога очистки с `remains=True` задержка сверки ограничивается временем догона бэклога). Затем с собственным бюджетом идёт `BitbucketStatusReconciler` | `SweepNoCi`, `TryEnqueueWebhookRun.replay_pending_publications`, [`LeaderTasks`](../app/common/application/leader_tasks.py), [`PurgeExpiredRunData`](../app/modules/reviews/application/run_data_retention.py) |

Consumer `review.run.deep` не запускается, очередь только объявляется. Реконсилер
(T12, T13, T17, T18) работает лидер-циклом процесса API (`app/main.py`, раз в 5 минут,
[reconciler.py](../app/bootstrap/reconciler.py)); без `RABBITMQ_URL` он выключен.

Транзакции попытки: claim (`queued` → `running`, `attempt + 1`, lease 5 мин,
`NOTIFY run_updated`) идёт одной короткой транзакцией; diff, конвенции и вызов модели идут
вне транзакций; heartbeat раз в 60 с продлевает lease только до дедлайна попытки
(8 мин для fast); принятый `llm.review_output` с candidate `review.postprocess`, а затем
`llm.verify` с итоговым `review.finalize` и планом публикации сохраняются в `running`
короткими транзакциями. T8 атомарно пишет `review.publish_start`, переводит Run в
`publishing`, продлевает lease и шлёт `NOTIFY run_updated`; после commit публикуется
`review.publish/v1` с publisher confirms; ack
входящего сообщения отправляется после commit. Каждая смена `state` отправляет
`NOTIFY run_updated` в той же транзакции. Каждая вставка `run_actions` шлёт `NOTIFY run_step`
в той же транзакции; portal-api слушает канал (`run_step_listener`), парсит payload в
`RunStep` и кладёт в in-memory hub; `/api/stream` мультиплексирует `run.updated` и `run.step`
(`iter_visible_run_events`), отбрасывая события по невидимым Run так же, как статус.

Процесс API (`app/main.py`) тоже публикует в RabbitMQ: `POST /api/runs/{id}/rerun`
(новый Run с `trigger = rerun`, AMQP priority 9) и сигнал закрытия check-run T6 при
`POST /api/runs/{id}/cancel` для Run с `attempt ≥ 1`. Подключение ленивое
(`LazyAmqpPublisher`): API стартует и без доступного брокера, а неотправленное
сообщение подбирают replay в лидер-цикле worker (сигналы T6) или реконсилер (T18).
Процесс `webhook-worker` слушает канал `webhook_work_available` (`LISTEN` на отдельном
autocommit-соединении, [webhook_work_listener.py](../app/bootstrap/webhook_work_listener.py)):
уведомление отправляют сохранение новой квитанции, повторная активация отложенных квитанций
при OAuth и запрос статуса правил (#150), а обход раз в 30 с остаётся резервным
([WEBHOOK_WORKER.md](WEBHOOK_WORKER.md#how-the-worker-handles-deliveries)).
Для статуса правил GitHub запрашивает чтение при подключении, перепривязке после
повторной установки App и `push` в default branch,
Bitbucket — при создании или повторной активации binding. У обоих GET запрашивает чтение,
если результата ещё нет, он старше 10 минут или пора повторить retryable-сбой. Bitbucket
`repo:push` пока не запрашивает немедленное чтение правил. `webhook-worker` берёт только
запросы провайдеров, для которых настроен reader, читает закреплённый SHA вне транзакции
и сохраняет `present`, `missing`, `invalid` или `unavailable`; первый GET до сохранения
показывает `pending`.
Статусы из worker доходят до `/api/stream` через PostgreSQL: API слушает канал
`run_updated` (`LISTEN` на отдельном autocommit-соединении,
[run_update_listener.py](../app/bootstrap/run_update_listener.py)) и передаёт события в
статусный хаб, который держит последний статус каждого Run. Отдельный хаб шагов
(`run_step_listener`) держит каждый `run.step`. Оба буферизуют события для медленного
подписчика, пока клиент не успевает читать SSE (см. `test_slow_subscriber_keeps_the_latest_status_and_every_step`).

Хаб ничего не хранит после отключения клиента, поэтому события `/api/stream` несут `id:`, а
переподключение с `Last-Event-ID` повторяет пропущенное (ui#74, AC 2.16). `id` — это
`runs.updated_at` в целых микросекундах от эпохи Unix (десятичная строка, целочисленная
арифметика, не `float`). Для живого события значение читает один запрос в области видимости
пользователя (`SqlAlchemyRunRepository.run_updated_at`): `None` означает, что Run ему
недоступен, и событие отбрасывается. Порядок при переподключении: подписка на хаб, затем
повтор, затем живые события. Повтор — это `run.updated` с `id:` по каждому Run пользователя
с `updated_at > id − 30 с` (`runs_updated_after`), от старых к новым; не более 500 Run
(`REPLAY_LIMIT`), при переполнении остаются самые свежие. Нет заголовка или он не десятичное
число — повтора нет, ошибки тоже. Контракт — `contracts/openapi.yaml`, `/api/stream`.

Выбор `updated_at`, а не новой колонки или последовательности: он не требует миграции и не
конфликтует с миграцией `0026` из #69; изменения Run идут через SQLAlchemy Core `update(Run)`
и ORM flush (сырого SQL по `runs` в `app/` нет), поэтому `onupdate=now()` срабатывает везде.
Ограничения этого выбора:

- `now()` — время начала транзакции, а не коммита, поэтому коммиты могут лечь не по порядку
  `updated_at`. Для этого повтор отступает на 30 с (`REPLAY_OVERLAP_SECONDS`); события,
  которые клиент уже получил, могут прийти снова, это безвредно: UI только инвалидирует запросы.
- Heartbeat lease (`extend_lease` в `run_lifecycle_store.py`) сдвигает `updated_at` без смены
  статуса, поэтому повтор содержит лишние `run.updated`.
- Индекса на `runs.updated_at` нет, запрос повтора читает таблицу последовательно. При
  текущем размере таблицы это допустимо; при росте нужен индекс.

## PostgreSQL и владение моделями

PostgreSQL 17, драйвер `psycopg` v3. Runtime использует `AsyncSession`, Alembic —
синхронное соединение того же драйвера. URL: `postgresql+psycopg://...`.
SQLModel не используется: ORM отделена от transport DTO и доменных контрактов.

| Модуль / код схемы | Модели |
| --- | --- |
| [workspaces](../app/modules/workspaces/infrastructure/models.py) | Workspace |
| [repositories](../app/modules/repositories/infrastructure/models.py) | ProviderInstallation, Repository, RuleVersion, RepoConventions, RepositoryRulesStatus (статус `.review/rules.md`, #150) |
| [reviews](../app/modules/reviews/infrastructure/models.py) | PromptVersion, CodeChange, CodeChangeDiff, CachedFileBlob, Run, RunPolicyDocument, RunPolicySnapshot, ContextPayload, Finding, Comment, RunAction, RunActionResponseBody, ContextManifest |
| [webhooks](../app/modules/integrations/webhooks/infrastructure/models.py) | WebhookEvent |
| [billing](../app/modules/billing/infrastructure/models.py) | Payment, CreditLedger |
| [analytics](../app/modules/analytics/infrastructure/models.py) | UsageEvent |
| [code_index](../app/modules/code_index/infrastructure/models.py) | CodeIndexState, CodeIndexFile, CodeIndexSymbol, CodeIndexEdge, CodeIndexImport |

Названия из задания сопоставляются так: `MergeRequest → CodeChange`,
`ReviewJob → Run`. Это согласованные переименования, а не отсутствующие сущности.
`CodeChange` хранит обновляемое состояние PR/MR; `Run` фиксирует SHA, engine и ссылки
на версии prompt/rules конкретного запуска. `ContextPayload` появляется при сборке
контекста: связь с Run — `0..1`, а не обязательная строка сразу после webhook.
Finding содержит результат анализа, включая `side` (`LEFT`/`RIGHT`), `severity`,
`category` и необязательный `suggestion`; `side`, `severity` и `category` хранятся
как PostgreSQL enum. Comment — сведения о публикации Finding. `RunAction` хранит
запрос инструмента и либо малый JSON-ответ inline в `response`, либо ссылку
`response_ref` на внешний payload; DB check constraint запрещает заполнять оба
поля одновременно. `UsageEvent` хранит выбранную модель и индексируется по
`(run_id, created_at)`, что позволяет выбрать последнее потребление конкретного
прогона. Поля SHA в Finding не дублируются.

`code_index` владеет таблицами индекса графа RAG v1 (#141, ADR 0001 §4).
`CodeIndexState` — одна строка на репозиторий: поколение, номера публикаций, статус,
lease и счётчики. `CodeIndexFile`, `CodeIndexSymbol`, `CodeIndexEdge` и
`CodeIndexImport` — версионные строки графа (`generation`, `valid_from`/`valid_to`) с
натуральными составными ключами без суррогатных id. Каждая строка несёт
`repository_id` с FK `ON DELETE CASCADE`; читает и пишет их только адаптер
`SqlAlchemyCodeIndexStore` порта `CodeIndexStore`, который делает только `flush()`.
ENUM видов символов и исходов импорта построены из `SymbolKind` и `ImportResolution`
модуля `reviews`, а не дублируют их.

Статус индекса для читателей (#145) — `RagIndexStatus` и `rag_index(...)` в
`code_index/domain`: чистая функция над тумблером `Repository.rag_enabled` и колонками
строки состояния, без хранения. Адаптер настроек репозитория
(`repositories/infrastructure/repository_settings.py`) читает `Repository` и восемь
колонок `CodeIndexState` одним запросом с outer join — без N+1; PATCH обновляет строку
и перечитывает её тем же запросом. Пишет в индекс модуль `repositories` только через
порты `CodeIndexPurger` и `CodeIndexEnabler` (`repositories/application/code_index.py`,
#143): `UpdateRepository` при `ragEnabled=false` и `SyncInstallationRepositories.disable`
при `removed`/`deleted` вызывают очистку в своей транзакции, а `UpdateRepository` при
`ragEnabled=true` и доступном репозитории — включение. Реализации —
`SqlAlchemyCodeIndexPurger` и `SqlAlchemyCodeIndexEnabler`
(`code_index/infrastructure/purger.py`) поверх `SqlAlchemyCodeIndexStore.purge` и
`enable`; их строят на своей сессии `SqlAlchemyRepositorySettingsUnitOfWork` (свойства
`index_purger` и `index_enabler`) и `SqlAlchemyInstallationRepositoriesUnitOfWork`
(свойство `index_purger`), то есть `repositories.infrastructure` конструирует адаптер
`code_index.infrastructure` — так же, как `installation_repository_unit_of_work.py`
импортирует `workspaces.infrastructure.github_installation_locks` (исключение в таблице
слоёв). UoW настроек, ограниченный `AuthScope`, отдаёт их через
`SqlAlchemyScopedCodeIndexPurger` и `SqlAlchemyScopedCodeIndexEnabler`: индекс
репозитория вне Workspace вызывающего не меняется (`repository_access_predicate`, fail
closed без scope); UoW снятия доступа — системный путь без scope. Импорт ORM-модели
`CodeIndexState` модуля `code_index` в адаптер настроек остаётся осознанным исключением
на стороне чтения из правила «infrastructure зависит только от своего модуля»
(§ «Слои Clean Architecture»): запись идёт через порт, чтение — этим outer join. Read
model `RepositorySettings` несёт `RagIndex` из домена `code_index` как публичный
контракт этого модуля.

ERD показывает связи и ключевые поля; он отражает актуальные поля состояния Run,
закрепления промптов и настроек публикации Run, enum Finding, inline response для
RunAction, модель UsageEvent, таблицы `code_index`, снимок политики run
(RunPolicyDocument, RunPolicySnapshot), `policy_key` в RepoConventions и manifest
фактически отправленного контекста (ContextManifest). Полный состав
колонок и ограничения следует смотреть в коде. Используются UUID, TIMESTAMPTZ,
JSONB, точный Numeric для денежных значений, native ENUM и частичные unique indexes.
Общая metadata нужна для FK между модулями и единой истории миграций; она не даёт
application права обходить интерфейсы.

## Миграции и проверка

[env.py](../alembic/env.py) собирает `target_metadata` через bootstrap. Ревизии Alembic
содержат фиксированные `op.create_table`, индексы и PostgreSQL enum types; они не
импортируют runtime-модели и не используют `Base.metadata.create_all/drop_all`.
После начальной схемы добавлены отдельные ревизии: успешный статус запуска `succeeded`, enum для `Finding.severity`, `Finding.category` и
`Finding.side`, индексы для списка runs и последнего UsageEvent, а также JSONB
`RunAction.response` с check constraint для гибридного хранения ответа. Ревизия
`20261015_0032` (#141) создаёт пять таблиц индекса графа `code_index_*` и пять их
ENUM; downgrade удаляет таблицы, затем типы. Ревизия `20261016_0033` (#145) добавляет
`repositories.rag_enabled BOOLEAN NOT NULL DEFAULT false`; downgrade удаляет колонку.
Ревизия `20261017_0034` (#142) добавляет в `code_index_states` колонки индексатора
(ветка, digest исключений, учёт байтов), четыре CHECK и частичный индекс живых lease;
downgrade удаляет их. Ревизия `20261019_0036` (#174) добавляет CHECK `ck_runs_trigger`,
который ограничивает `runs.trigger` четырьмя значениями `RunTrigger` из контракта;
downgrade удаляет его. Ревизия `20261020_0037` (#143) добавляет в `code_index_states`
маркер пробуждения `wake_requested_at` с CHECK `ck_code_index_states_wake_live` (маркер
только у живого индекса: без `purge_reason` и не `failed`) и частичным индексом
`ix_code_index_states_wake_requested`, а в `code_index_files` — частичный индекс
закрытых строк `ix_code_index_files_closed` для пробы сборки мусора; downgrade удаляет
индексы, CHECK и колонку. Ревизия `20261023_0038` (#144) добавляет в `code_index_states`
троттлинг full по запросу ревью — колонки `review_full_requested_at` и
`review_full_requested_sha` с CHECK `ck_code_index_states_review_full_sha_at` (sha только
вместе со временем); downgrade удаляет CHECK и колонки. Следующая ревизия
`20261024_0038` (#212) добавляет nullable `severity_threshold` (существующий native enum)
и `max_comments` (SMALLINT) в `runs` и `run_policy_snapshots`. CHECK
`ck_runs_publication_settings` и `ck_run_policy_snapshots_publication_settings`
разрешают полностью NULL историческую пару либо оба значения с положительным cap.
Нет server default и backfill. Downgrade удаляет четыре колонки и оба CHECK,
сохраняет enum Repository; повторный upgrade возвращает NULL-пары, поэтому эти
Run используют live fallback к Repository, включая retry. Ревизия `20261024_0039`
(#130 D) следует за `20261024_0038` и добавляет nullable FK-колонки
`runs.conventions_prompt_version_id` и `runs.verifier_prompt_version_id` на
`prompt_versions`. Downgrade удаляет обе FK и колонки; повторный upgrade оставляет
исторические Run prompt pins NULL без backfill; существующие snapshot bindings
сохраняются при обоих переходах. Execution profile пока фиксирует
первый policy snapshot, а не транзакция создания Run. Будущие изменения схемы
оформляются новой ревизией, а не правкой уже применённой.

Миграции запускаются один раз отдельным deployment-шагом до старта процессов, не
в lifespan каждого приложения. Из корня backend-проекта:

```bash
uv sync --dev
DATABASE_URL='postgresql+psycopg://user:password@localhost:5432/backend' uv run alembic upgrade head
uv run pytest -m 'not integration'
TEST_DATABASE_URL='postgresql+psycopg://user:password@localhost:5432/backend_test' uv run pytest -m integration
```

Для нового изменения: `uv run alembic revision --autogenerate -m "description"`
с настроенным `DATABASE_URL`; результат обязательно проверить вручную, особенно
ENUM, rename, partial indexes и data migrations. Перед применением к рабочей БД
проверить совместимость версий приложения и подготовить backup/rollback-план.

[Интеграционные тесты](../tests/test_initial_migration.py) создают случайную отдельную
схему в тестовой БД и удаляют только её. Проверяют два цикла upgrade/downgrade,
совпадение миграции с ORM metadata, удаление ENUM при downgrade и commit/rollback UoW.
Модели `code_index` попадают в эту проверку через `app/bootstrap/db_metadata.py`.
[`test_code_index_schema_postgres.py`](../tests/test_code_index_schema_postgres.py)
проверяет на PostgreSQL схему ревизии `20261015_0032` (колонки, натуральные PK,
каскад от `repositories`, CHECK, ENUM, downgrade/upgrade), а файлы
`tests/test_code_index_store_*_postgres.py` — поведение `SqlAlchemyCodeIndexStore`:
изоляцию по `repository_id`, отказ записи и публикации с устаревшим fence, purge и
сборку мусора, видимость публикаций, допуск и квоты, маркер пробуждения. Их фикстуры и
харнесс стора — в [`code_index_postgres.py`](../tests/code_index_postgres.py).
[`test_repository_rag_postgres.py`](../tests/test_repository_rag_postgres.py)
проверяет ревизию `20261016_0033`, онбординг без включения RAG и статус индекса в
`GET`/`PATCH /api/repos/{id}` по строкам `code_index_states`.
Пользователь тестовой БД должен иметь права CREATE SCHEMA и CREATEDB: остальные
integration-тесты получают свою копию мигрированной шаблонной БД
(`tests/template_database.py`). В Alembic передаётся
готовое соединение: переменная `DATABASE_URL` приложения не может перенаправить тест
в другую БД. Без `TEST_DATABASE_URL` интеграционные тесты пропускаются.

### Readiness: готовность схемы

`GET /healthcheck` — только liveness: отвечает `200`, пока жив процесс, и в БД не ходит.
Отдельного readiness-эндпоинта нет (решение по larchanka-training/dmc-268-ui-t6#66): готовность
схемы обеспечивает порядок старта, а не проверка во время работы.

- Миграции и сид промптов выполняет разовый сервис `bootstrap`
  (`alembic upgrade head && python -m app.bootstrap.seed_prompts`) — на staging
  (`deploy/compose/staging.yml`) и локально (`docker-compose.yml`). В локальном Compose
  `bootstrap` дополнительно запускает `python -m app.bootstrap.seed_demo` при явно
  заданном `DEMO_SEED_ENABLED=1` (нелокальные `DEPLOY_ENVIRONMENT` отвергаются;
  опциональный `DEMO_SEED_GITHUB_USER_ID` выдаёт demo-гранты пользователю).
- API и оба воркера зависят от него с условием `service_completed_successfully`. При
  ненулевом коде выхода `bootstrap` Compose их не запускает, а `docker compose up --wait`
  завершается ошибкой; на staging `deploy.sh` после этого откатывает выкат. Свежий стек с
  пустой схемой не поднимается и здоровым не выглядит.
- Повторный запуск безопасен: применённые ревизии Alembic пропускает, сид вставляет только
  новые версии промптов и падает, если содержимое уже сохранённой версии изменилось.

Почему не эндпоинт. Проверка БД в healthcheck контейнера делала бы API unhealthy при коротком
сбое PostgreSQL, и `up --wait` ронял бы выкат из-за сбоя, не связанного с релизом. Для воркеров
действует то же правило: heartbeat — liveness, а не прогресс ([CICD.md](CICD.md), §3).

Границы решения:

- Если `bootstrap` упал при повторном `up`, а контейнеры API и воркеров не пересоздавались,
  они продолжают работать на прежней схеме и остаются healthy: сигнал — только код выхода
  `up`. Локально так бывает после переключения ветки (`Can't locate revision`).
- Схему, сломанную уже после старта (ручной `DROP`, откат ревизии), healthcheck не видит: это
  видно по ошибкам запросов в логах.
- `docker compose up --no-deps backend` и запуск процессов через `uv run` обходят `bootstrap`:
  там миграции и сид применяются вручную ([README](../README.md), «Run»).
- Локально `backend` дополнительно ждёт здоровый RabbitMQ, а воркеры, как на staging, отдают
  состояние через heartbeat-файл (`WORKER_HEARTBEAT_FILE`): `docker compose up --wait` ждёт,
  пока `worker` подключит консьюмеры. На staging API от брокера намеренно не зависит
  (CICD.md, §3).
