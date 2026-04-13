"""
Структурный режим: карточка из шаблона с эмодзи-метками (одно сообщение в Telegram).

Пример карточки:
📋 Заголовок
📁 Столбец: В работе
🏷️ Баг
📝 Описание (можно несколько строк)

Задачи:
  ✅ Сделано
  ☐ Осталось

💬 Последний комментарий:
  «Текст комментария»

Только новая колонка (список) на доске — одна строка:
📌 Название колонки
"""

import re

from src.nlp.contracts import ParsedCommand

# Карточка — первая значимая строка с 📋; только колонка — с 📌
_TITLE_PREFIX = "📋"
_LIST_PREFIX = "📌"


def is_structured_message(text: str) -> bool:
    for line in text.splitlines():
        s = line.strip()
        if s:
            return s.startswith(_TITLE_PREFIX) or s.startswith(_LIST_PREFIX)
    return False


def try_parse_structured(text: str) -> ParsedCommand | None:
    if not is_structured_message(text):
        return None
    lines = text.splitlines()
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines):
        return None
    first = lines[i].strip()
    if first.startswith(_LIST_PREFIX):
        return _parse_new_list_only(text)
    return _parse_body(text)


def _parse_new_list_only(text: str) -> ParsedCommand:
    lines = text.splitlines()
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines):
        return _fail(text, "Пустое сообщение.")
    first = lines[i].strip()
    m = re.match(r"^📌\s*(.+)$", first)
    if not m:
        return _fail(text, "Первая строка должна начинаться с 📌 и названия колонки.")
    name = m.group(1).strip()
    if not name:
        return _fail(text, "После 📌 укажите название колонки.")
    return ParsedCommand(
        action="create_list",
        list_name=name,
        raw_text=text.strip(),
        confidence=0.95,
    )


def _parse_body(text: str) -> ParsedCommand:
    lines = text.splitlines()
    title: str | None = None
    column: str | None = None
    labels: list[str] = []
    description: str | None = None
    checklist: list[str] = []
    checklist_completed: list[bool] = []
    comment: str | None = None

    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i >= len(lines):
        return _fail(text, "Пустое сообщение.")

    first = lines[i].strip()
    if not first.startswith(_TITLE_PREFIX):
        return _fail(text, "Первая строка должна начинаться с 📋 и заголовка.")
    title = first[len(_TITLE_PREFIX) :].strip()
    if not title:
        return _fail(text, "После 📋 укажите название карточки.")
    i += 1

    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if not stripped:
            i += 1
            continue

        if stripped.startswith("📁"):
            tail = stripped[len("📁") :].strip()
            m = re.match(r"(?i)^столбец\s*:\s*(.+)$", tail)
            column = (m.group(1).strip() if m else tail).strip() or None
            i += 1
            continue

        m_label = re.match(r"^🏷\uFE0F?\s*(.+)$", stripped)
        if m_label:
            tail = m_label.group(1).strip()
            if tail:
                labels.extend([x.strip() for x in tail.split(",") if x.strip()])
            i += 1
            continue

        m_note = re.match(r"^📝\s*(.*)$", stripped)
        if m_note:
            desc_first = m_note.group(1).strip()
            desc_lines: list[str] = []
            if desc_first:
                desc_lines.append(desc_first)
            i += 1
            while i < len(lines):
                st = lines[i].strip()
                if _is_section_break(st):
                    break
                desc_lines.append(lines[i].rstrip())
                i += 1
            description = "\n".join(desc_lines).strip() or None
            continue

        if re.match(r"(?i)^задачи\s*:", stripped):
            i += 1
            while i < len(lines):
                st = lines[i].strip()
                if not st:
                    i += 1
                    continue
                if st.startswith("💬") or _is_section_break(st):
                    break
                parsed = _parse_task_line(st)
                if parsed:
                    name, done = parsed
                    checklist.append(name)
                    checklist_completed.append(done)
                i += 1
            continue

        m_com = re.match(r"^💬\s*(.*)$", stripped)
        if m_com:
            tail = m_com.group(1).strip()
            tail = re.sub(r"(?i)^последний комментарий\s*:?\s*", "", tail)
            chunks: list[str] = []
            if tail:
                chunks.append(tail)
            i += 1
            while i < len(lines):
                chunks.append(lines[i])
                i += 1
            comment = _strip_outer_quotes("\n".join(chunks).strip()) or None
            break

        i += 1

    cmd = ParsedCommand(
        action="create_card",
        title=title,
        column=column,
        labels=labels,
        description=description,
        checklist=checklist,
        checklist_completed=checklist_completed,
        comment=comment,
        raw_text=text.strip(),
        confidence=0.95,
    )
    if not cmd.title:
        return _fail(text, "Не удалось определить заголовок.")
    return cmd


def _fail(raw: str, msg: str) -> ParsedCommand:
    return ParsedCommand(
        action="unknown",
        hint=msg,
        raw_text=raw.strip(),
        confidence=0.0,
    )


def _is_section_break(st: str) -> bool:
    if not st:
        return False
    if st.startswith(("📁", "🏷️", "📝", "💬")):
        return True
    if re.match(r"(?i)^задачи\s*:", st):
        return True
    return False


def _parse_task_line(line: str) -> tuple[str, bool] | None:
    s = line.strip()
    if not s:
        return None
    done = False
    if s.startswith("✅"):
        done = True
        s = s[1:].strip()
    elif s.startswith("☑"):
        done = True
        s = s[1:].strip()
    elif s.startswith("☐") or s.startswith("☒"):
        s = s[1:].strip()
    elif s.startswith("[x]") or s.startswith("[X]"):
        done = True
        s = s[3:].strip()
    elif s.startswith("[ ]"):
        s = s[3:].strip()
    else:
        return None
    if not s:
        return None
    return s, done


def _strip_outer_quotes(text: str) -> str:
    t = text.strip()
    for a, b in (("«", "»"), ('"', '"'), ("'", "'")):
        if len(t) >= 2 and t.startswith(a) and t.endswith(b):
            return t[1:-1].strip()
    return t
