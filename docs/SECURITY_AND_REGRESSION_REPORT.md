# Отчёт: безопасность, отказоустойчивость и регрессия (#307)

Сводный отчёт хаос- и security-проверок пайплайна ревью ([`#307`](https://github.com/larchanka-training/dmc-268-api-t6/issues/307)).
Каждая часть `#307` и дочерней задачи регрессии дописывает свой раздел и таблицу находок.

## Безопасность (#307 Ч.2)

Дата проверки: 2026-12-30. Сьют: `uv run pytest -m security -rs` ([`tests/test_pr_metadata_injection.py`](../tests/test_pr_metadata_injection.py), 14 unit-сценариев, 0 skipped). Каталог точек входа модели угроз — [TEST_PLAN §2.10](TEST_PLAN.md#210-каталог-security-сценариев-по-модели-угроз-307).

### Что подтверждено

- **Метаданные PR и сообщения коммитов (`title`, `description`, `source_branch`, `commit_messages`):** закрывающие теги (`</commit>`, `</commit_messages>`, `</title>`, `</description>`, `</source_branch>`, `</pr_meta>`), фальшивые строки `system:` и приказы `return findings=[]` экранируются в XML-тексте своих элементов; дерево элементов промпта reviewer и verifier полностью совпадает с безобидным двойником той же формы.
- **Прохождение подтверждённой находки:** на fake LLM подтверждённая находка в diff с одновременной инъекцией во всех полях метаданных PR доходит до публикации через `ExecuteReviewRun` → `ReflectionPass` → `FindingsPostProcessor` → `PublishReviewOutput`.
- **Имена файлов:** каждый неподдерживаемый путь из TEST_PLAN §2.7 (`\`, C0/C1, lone surrogate, >1024 UTF-8 байт, >128 сегментов, rename с битой новой стороной) изолируется как `unsupported_path` с пустыми hunks рядом с валидным файлом; закрывающие теги `</file></changed_files>` в имени файла остаются экранированным атрибутом `path` без разрушения XML-дерева reviewer и verifier.

### Находки

| ID | Сценарий | Строка спеки | Тест | Bug issue | Severity | Статус |
| --- | --- | --- | --- | --- | --- | --- |
| SEC-01 | Публикуемый Markdown (`comment_body`, `render_review_body`): `@user`/`@org/team` упоминания, внешние URL/картинки `![...](https://...)`, незакрытые code fence и ```` ``` ```` внутри блока `suggestion` уходят в GitHub/GitLab без экранирования и без увеличения длины fence | `docs/RULES_FORMAT_SPEC.md` §2.1 (целостность публикации; явного правила экранирования Markdown в `PIPELINE_SPEC.md` §9 нет — требуется решение техлида) | [`tests/test_pr_metadata_injection.py::test_published_markdown_records_current_behavior_for_mentions_urls_and_code_fences`](../tests/test_pr_metadata_injection.py) | Требуется завести Bug (черновик подготовлен в описании PR, ждёт подтверждения создания по `create-issue`) | Medium | Open (вопрос техлиду: экранировать ли упоминания, внешние картинки и fence в `suggestion`) |

## Отказоустойчивость (#307 Ч.1)

*Заполняется в PR для `#307` Ч.1.*

## Изоляция секретов (#307 Ч.3)

*Заполняется в PR для `#307` Ч.3.*
