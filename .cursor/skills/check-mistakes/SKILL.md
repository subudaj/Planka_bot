---
name: check-mistakes
description: Diagnoses Telegram bot issues by reading the latest debug logs (pipeline + LLM request logs), matching the user’s dialog fragment, stating whether the visible reply came from the main LLM, the Planka executor, or the secondary board-diff LLM, listing model→executor actions in exact API order with full per-tool arguments as the model sent (not only command names), answering any question in the invocation, and when needed drafting a ВАЖНО block for the system prompt. Use when tests fail, the bot misbehaves, or the user asks to run /check mistakes.
---

# Check Mistakes

## Purpose

Use this skill when a bot test fails or behavior is wrong.  
Goal: for the **concrete moment in the dialog** the user cares about, open the **latest relevant logs**, show **who produced the text in Telegram**, show **exactly which actions the model sent to the executor** — **not only names of commands, but the full concrete payload each time** (order + wording as logged: e.g. for `create_card` the exact title, column, etc., as **arguments_raw** / **arguments_parsed** in the log for **that** user message), and **answer any question** the user asked in the same message.

## Кратко: как устроен поток (без кода)

1. Пользователь пишет в Telegram.
2. Бот подгружает доску, собирает контекст и отправляет запрос в **основную модель (LLM)** с инструментами (tools).
3. Модель отвечает: либо **текстом** (`reply` / частично `message.content`), либо **набором вызовов инструментов** (действия на доске и служебные `reply` / `ask_user`).
4. **Исполнитель** выполняет команды к Planka (не генерирует «мысль» модели — он применяет уже разобранные команды).
5. Пользователю показывается итог. Здесь важны **два режима отчёта** (оба могут быть в одном сценарии по очереди):
   - **Отчёт исполнителя** — сформированный текст результата работы исполнителя по факту выполнения (что сделано / ошибки / уточнения), когда не подменяется второй моделью.
   - **Второй запрос к LLM (сравнение ДО и ПОСЛЕ)** — если для этого сообщения включена цепочка «снимок доски до изменений → выполнение → снимок после → отдельный запрос без tools», модель получает оба снимка и **комментарий исполнителя** и может **сформировать пользовательский отчёт по разнице**. В логе пайплайна это отдельный шаг (см. ниже). Отдельный `.md` в `llm_requests` для этого второго вызова **может не создаваться** — опора на шаг пайплайна и итог в чате.

Имеет смысл держать в голове базовую цепочку из `LLM_REQUEST_FLOW.md` (загрузка доски → снимок → запрос к LLM → разбор → исполнение → ответ → история).

## Где лежат логи (корень проекта = папка репозитория)

Все пути ниже — от **корня проекта** (там же, где лежит код бота).

| Что нужно | Каталог | Имя файла |
|-----------|---------|-----------|
| Полный запрос к **основной** LLM и ответ API | `debug_logs/llm_requests/` | `YYYYMMDD_HHMMSS_microseconds_<8 hex>.md` — сортировать по **времени в имени** или по дате изменения файла; брать **самые свежие** при разборе последнего сбоя |
| Пошаговый след **одного** пользовательского сообщения (Telegram → … → исход) | `debug_logs/pipeline/` | `<trace_id>.md` — тот же формат времени + суффикс; внутри есть превью текста пользователя и список шагов |

Подсказки для поиска в терминале: в stdout процесса бота встречаются строки `LLM_TRACE_FILE=` и `PIPELINE_FILE=` с **полным путём** к только что записанному файлу — их можно использовать, если смотришь вывод последнего запуска.

**Что читать в первую очередь:** для ответа «кто сказал в чате» и «какие actions» по основному запросу — файл из `debug_logs/llm_requests/`. Для «на каком шаге остановилось» и «был ли второй LLM (ДО/ПОСЛЕ)» — соответствующий файл из `debug_logs/pipeline/`.

## Что смотреть внутри файла LLM (`debug_logs/llm_requests/*.md`)

- **`mode:`** в шапке — режим (`general` / `card` и т.д.).
- Блок **`## Тело HTTP-запроса`** — в `messages` найти последнюю реплику пользователя (обычно последнее `role: user`) и убедиться, что это **тот же** фрагмент диалога.
- Блок **`## Response`** (краткая сводка) — строки `response.message.tool_calls.names`, **`response.message.tool_calls.order (как в ответе API, сверху вниз)`** — порядок вызовов **как в ответе API**.
- Блок **`## Response — assistant (...)`** — JSON с массивом `tool_calls`: для каждого элемента есть **`function_name`**, **`arguments_raw`** (как строка, в том виде, как пришло) и **`arguments_parsed`**. Это **главный источник** для перечисления действий **в том же порядке и написании**, что ушло к исполнителю. Для отчёта пользователю нужны **и имя инструмента, и все переданные поля/значения** (например для `create_card` — какие именно название карточки, колонка, описание, лейблы и т.д., **ровно как в логе** для этого ответа модели на **реплику из запроса**).
- Блок **`## Routing`**:
  - **`routing.text_source`** — откуда взят текст пользователю (`tool.reply`, `message.content`, `none`, и т.д.).
  - **`routing.actions`** — краткий список имён действий (порядок должен совпадать с последовательностью tool calls).
  - **`routing.llm_tool_calls_sequence_json`** — порядок и имена в виде JSON-массива (удобно копировать как есть).

Если модель вернула только текст без инструментов — в чат ушёл **текст основной LLM** (смотри `routing.text_source` и содержимое ответа).

## Что смотреть внутри файла pipeline (`debug_logs/pipeline/*.md`)

- Поля в шапке: **`user_text`**, **`mode`**, при необходимости **`chat`**.
- Раздел **`## Steps`** — последовательность шагов с пометками OK/FAIL. Типичные имена:
  - **`02a_llm_payload_ready`**, **`02b_yandex_http`**, **`02c_yandex_response_received`**, **`02d_parse_llm_response`** — основной запрос к модели и разбор (если вместо них на шаге 2 стоит **`02_llm_yandex_and_parse` с FAIL** — сбой запроса/разбора до исполнителя);
  - **`07_executor`** — исполнитель Planka;
  - **`07b_board_diff_llm`** — **второй** запрос к LLM (отчёт по снимкам ДО/ПОСЛЕ), отдельного `.md` в `llm_requests` для него может не быть.

Сопоставление файлов: по **времени** и по **точному совпадению текста пользователя** (`user_text` в pipeline и последняя реплика `user` в теле запроса в `llm_requests`).

## User-Friendly Response Rules

1. Explain in simple language for non-developers.
2. Do not reference code in explanations.
3. Для **каждого** вызова скилла сначала выполни блок **«Обязательный порядок действий»** и **«Обязательный ответ по сути»** ниже.
4. Если нужен короткий итог «где сломалось» — дополнительно можно использовать шаблон из Step F (4 строки), не дублируя длинные выгрузки в основном тексте.

## Обязательный порядок действий (каждый вызов)

Выполняй **в таком порядке**, без пропусков:

1. Определить маркеры кейса: **текст реплики пользователя** (главный ключ) и при необходимости текст ошибки/ответа бота.
2. Открыть **самые новые** логи: сначала `debug_logs/pipeline/` (последние 1–3 файла по времени), найти файл, где в **`user_text`** есть нужная фраза **дословно** (или по согласованному фрагменту).
3. Для того же момента времени открыть соответствующий файл из **`debug_logs/llm_requests/`** (подтвердить ту же реплику в теле запроса).
4. Заполнить **«Обязательный ответ по сути»** (следующий раздел).
5. При необходимости — консоль последнего запуска (ошибки, строки `PIPELINE_FILE=` / `LLM_TRACE_FILE=`).
6. Если маркер пользователя в свежих логах **не найден** — явно написать, что искали и чего нет; не выдавать выдуманную причину.

### Обязательный ответ по сути

Сформируй ответ так:

1. **Чей это ответ в Telegram** — однозначно:
   - **Основная LLM** — если пользователю ушёл прямой текст из `reply` / `ask_user` или из `message.content` (сверь `routing.text_source` и ответ в логе).
   - **Исполнитель (сводка выполнения)** — если были только action-tool calls, а итог в чате — отформатированный результат работы исполнителя **и** в пайплайне **нет** успешного сценария с телом от второй модели, **или** включён обход без подмены текста второй моделью.
   - **Вторая LLM (отчёт ДО/ПОСЛЕ)** — если в pipeline есть шаг **`07b_board_diff_llm`** и итоговое сообщение пользователю строится из сравнения снимков (пользовательский текст отчёта может совпадать с этим сценарием; при сбое второй модели пользователь может увидеть запасной текст ошибки — укажи это отдельно).

2. **Какие actions передавались исполнителю и с каким заполнением** — для **каждого** вызова в порядке из лога:
   - **имя команды** (как в `function_name`);
   - **полный набор аргументов**, как модель их передала на **этот** запрос пользователя: не ограничивайся списком имён вроде `routing.actions` — нужно **конкретное содержимое** (для `create_card` — какое название карточки, в какую колонку, какие поля; для `reply` / `ask_user` — полный текст сообщения и т.п.). Опирайся на **`arguments_raw`** и при необходимости **`arguments_parsed`** в блоке **`## Response — assistant`**; при необходимости сверь порядок с **`response.message.tool_calls.order`**. Не переставляй, не сокращай и не переименовывай от себя. Если действий не было (только текст пользователю без tool calls) — явно напиши «действий к исполнителю не передавалось».

3. **Вопрос из запроса пользователя** — если в сообщении с вызовом скилла был вопрос (например «почему бот так ответил?»), **ответь на него прямо**, опираясь на найденные логи.

4. Кратко укажи **файлы-доказательства** (пути к прочитанным `.md`), чтобы пользователь мог открыть их сам.

Дальше — при необходимости — узкий фрагмент лога в чат (без простыней).

## Required First Actions (legacy checklist)

Оставь для себя контрольный список:

```markdown
Diagnostic progress:
- [ ] Найден pipeline-файл по user_text
- [ ] Найден согласованный llm_requests-файл
- [ ] Заполнены пункты «Обязательный ответ по сути» (в т.ч. **полные аргументы** каждой команды, не только имена)
- [ ] При необходимости проверена консоль
```

## Process Steps (source of truth)

Используй `LLM_REQUEST_FLOW.md` как каноническую последовательность шагов при привязке к номерам этапов.

## Freshness and Match Validation

1. Фокус на **сегодняшних** событиях и **самых новых** файлах.
2. Сопоставление: **сначала** точная фраза пользователя из диалога.
3. Если несколько кандидатов — брать **новейший** подходящий по смыслу и времени.
4. Если совпадение слабое — не утверждать корневую причину; перечислить, что найдено и чего нет.

### Step A - Console

- Посмотреть последние ошибки и строки `PIPELINE_FILE=` / `LLM_TRACE_FILE=`.

### Step B–C - Request Log File and Excerpt

- Основной технический след основного запроса: `debug_logs/llm_requests/`.
- Минимальный отрывок: timestamp, ключевые строки Routing, порядок tool calls и **для каждого вызова — аргументы** (или отсылка к тому, что полный набор уже вынесен в основной ответ).

### Step D - Trace Telegram Message Path

- Pipeline-файл: до какого шага дошла обработка; был ли `07b_board_diff_llm`.

### Step E - Identify Stuck Step

- `Last successful step` / `Failed at` по pipeline и `LLM_REQUEST_FLOW.md`.

### Step F - Final User Report Template (краткий итог поломки)

```markdown
- Шаг с проблемой: <номер + короткое название шага>
- Файл лога: <путь к файлу>
- Причина: <простое и чёткое объяснение сути проблемы>
- Как исправить: <конкретные действия по шагам, коротко>
```

Если данных мало:

- `Причина: недостаточно данных`
- `Как исправить: сначала получить <что именно не хватает>`

**Когда причина — дрейф LLM от контракта** (JSON / tools / имена полей): после четырёх строк добавь блок из раздела **«LLM: свободная интерпретация JSON / actions»**.

## LLM: свободная интерпретация JSON / actions

**When to use:** Evidence points to step **4** (parse JSON), **5** (resolve IDs), or **6** (execute actions) because the model output does not match the **exact** shape, names, and allowed values described in the system prompt — so the executor cannot interpret commands reliably.

**What to deliver for the user (no file edits):** Output a single copy-paste fragment for their system prompt. The user adds it themselves; do **not** modify `prompts/*.md` unless they explicitly ask.

**Requirements for the fragment:**

1. Wrap the whole addition in a heading line exactly: `## ВАЖНО` (so it stands out in the prompt).
2. **Широкая формулировка:** state rules that cover **this** failure and **similar** ones: only valid JSON; no keys/fields other than those specified; exact spelling of keys and action types; no natural-language command text where a structured value is required; no «похожие» synonyms; if structure is uncertain, prefer `need_confirmation: true`, empty `actions`, and a clarifying `reply` instead of guessing.
3. **Пример:** include one compact **неверно / верно** pair that illustrates the **class** of mistake (not only the one token from the log), using placeholder names where needed so the rule generalizes.
4. Keep the ВАЖНО block itself **tight** (roughly one short paragraph of rules + one example pair); avoid repeating the full system prompt.

**Template shape (fill in specifics from the case):**

```markdown
## ВАЖНО

<2–5 предложений: жёсткие правила формата ответа для исполнителя — JSON целиком, только разрешённые поля и значения, без вольных переименований и без текста вместо структуры; если форма неоднозначна — не выдумывать, а спросить через reply и need_confirmation.>

**Пример ошибки (так делать нельзя):** <краткий фрагмент неверного варианта>

**Правильно:** <краткий фрагмент верного варианта в той же схеме>
```

In the **«Как исправить»** bullet (Step F), say clearly: вставить блок «ВАЖНО» в системный промпт (или попросить вас вставить) — без правок файлов с вашей стороны без отдельного согласия.

## Constraints

- Do not change LLM-core instruction files without explicit user confirmation. **Draft** ВАЖНО text in chat only unless the user explicitly asks to apply it to files.
- If the evidence is incomplete, say exactly what data is missing.
- Avoid assumptions; mark uncertain conclusions clearly.
