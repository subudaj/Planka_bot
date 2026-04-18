---
name: check-mistakes
description: Diagnoses Telegram bot test failures by checking console output, finding request log files, sharing the log content with the user, tracing where user message sending leaves evidence, reporting the exact process step where execution stopped, and when the LLM drifts from strict JSON or actions format, drafting a broad ВАЖНО block for the system prompt with an example. Use when tests fail, when the bot returns errors, or when the user asks to run /check mistakes.
---

# Check Mistakes

## Purpose

Use this skill when a bot test fails or the bot behaves incorrectly.  
Goal: quickly find where the process stopped and show clear evidence to the user.

## User-Friendly Response Rules

1. Explain in simple language for non-developers.
2. Do not reference code in explanations.
3. Keep the main answer short: exactly 4 bullets (see Step F).
4. If the cause is **LLM loose structure** (JSON / `actions` / command shape not matching the system prompt), add **after** those 4 bullets one extra block: **«ВАЖНО (вставить в системный промпт)»** with a broad rule plus example (see section below). Do not paste long log dumps into the main 4 bullets.

## Required First Actions

Always do these actions in this exact order:

1. Check console output first.
2. Find the request log file and share key log content in chat so the user can also inspect it.
3. Check other places where sending a user message to Telegram leaves traces.
4. Determine and report the exact step where the process got stuck.

## Process Steps (source of truth)

Use `LLM_REQUEST_FLOW.md` as the canonical sequence:

1. Load board state from Planka
2. Build snapshot and labels
3. Build LLM request
4. Parse LLM JSON response
5. Resolve names to IDs
6. Execute Planka API actions
7. Send reply to user and save dialog history

## Diagnostic Workflow

Copy this checklist and complete it:

```markdown
Diagnostic progress:
- [ ] Step A: Console checked
- [ ] Step B: Request log found
- [ ] Step C: Log excerpt shared with user
- [ ] Step D: Telegram trace points reviewed
- [ ] Step E: Stuck process step identified
- [ ] Step F: Clear user report written
```

## Freshness and Match Validation (always after a fresh failure)

Use this block every time the skill is run right after a failed test/error.

1. Time relevance first:
   - Focus on **today's** events.
   - Prefer the **latest** terminal output and the **latest** generated log files.
   - If multiple files exist, pick the newest one; if needed, also check 1-2 files right before it.
2. Near-last event rule:
   - The failure evidence should be in the last (or near-last) events of the current day.
   - If a chosen log looks old or unrelated, skip it and move to a newer candidate.
3. User-text match rule:
   - Split user-provided case into two parts:
     - user message text (primary marker, highest priority),
     - system error reply text (secondary marker, low priority).
   - Always search **first** by user message text and require exact phrase match when possible.
   - Use system error reply text only as additional confirmation, because it can repeat across many incidents.
4. Search order for exact case matching:
   - First: find the exact user phrase in newest logs/traces (request payloads, message history traces, Telegram handling traces).
   - Second: in the same time window, verify nearby terminal error lines.
   - Third: confirm that timeline is consistent (same run window, latest events).
   - Example interpretation:
     - If case includes `> Andrej Smirnov: привет, что ты умеешь?`, this phrase is the main key.
     - Phrase like `Ошибка на этапе LLM: ...` is common and must not be the only evidence.
5. If match is weak or missing:
   - Do not claim final root cause.
   - If only generic system error was found (but no user-phrase match), state that clearly.
   - Report exactly what was found vs not found:
     - found: <e.g. terminal error text / generic LLM stage failure line>,
     - not found: <exact user message phrase in latest logs>.
   - Then request the specific missing latest artifact needed to confirm the case.
6. In final report:
   - Briefly confirm that evidence is from the latest relevant logs/events and that phrase matching was checked.

### Step A - Console

- Review recent error output from the latest run/test.
- Capture the main error message and immediate context.

### Step B - Request Log File

- Locate the latest request-related log file.
- Prefer newest file by modification time.
- If multiple candidates exist, choose the one that matches the failing run timestamp.

### Step C - Share Log Excerpt

- In chat, provide only a minimal excerpt that confirms the failure.
- Include:
  - timestamp,
  - error line,
  - nearby lines that show what happened before the failure.

### Step D - Trace Telegram Message Path

Inspect all observable trace points related to user-message handling and outgoing Telegram replies (logs, debug files, runtime traces, history writes, queue/event traces if present).

Goal: confirm how far the message traveled before failure.

### Step E - Identify Stuck Step

Map collected evidence to `LLM_REQUEST_FLOW.md` and determine the last successful step.

Output format:

- `Last successful step: <number + short name>`
- `Failed/blocked at: <number + short name>`
- `Evidence: <1-3 short bullets>`

### Step F - Final User Report Template

Use this exact structure for the **first part** (always these 4 lines, nothing else before the optional block):

```markdown
- Шаг с проблемой: <номер + короткое название шага>
- Файл лога: <путь к файлу>
- Причина: <простое и чёткое объяснение сути проблемы>
- Как исправить: <конкретные действия по шагам, коротко>
```

If data is incomplete, keep same format and write:
- `Причина: недостаточно данных`
- `Как исправить: сначала получить <что именно не хватает>`

**When the cause is LLM drifting from the executor contract** (wrong or invented field names, extra nesting, text instead of structured commands, ambiguous action types, partial JSON, mixing human explanation inside `actions`, etc.): **after** the 4 lines, append the block from section **«LLM: свободная интерпретация JSON / actions»** below. If the failure is not of that kind, do **not** add that block.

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
