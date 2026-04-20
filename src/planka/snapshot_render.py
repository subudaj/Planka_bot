"""
Единый текстовый формат карточки и чек-листов по prompts/system_prompt_board_snapshot_structure.md.
Используется снимком доски, просмотром карточки и отчётами исполнителя.
"""

from __future__ import annotations

from typing import Any


def build_task_lists_by_card(task_lists: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for task_list in task_lists:
        card_id = task_list.get("cardId")
        if card_id is None:
            continue
        out.setdefault(str(card_id), []).append(task_list)
    for bucket in out.values():
        bucket.sort(key=lambda x: x.get("position") or 0)
    return out


def build_tasks_index(
    tasks: list[dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    tasks_by_task_list: dict[str, list[dict[str, Any]]] = {}
    orphan_tasks_by_card: dict[str, list[dict[str, Any]]] = {}
    for task in tasks:
        task_list_id = task.get("taskListId")
        card_id = task.get("cardId")
        if task_list_id:
            tasks_by_task_list.setdefault(str(task_list_id), []).append(task)
            continue
        if not card_id:
            continue
        orphan_tasks_by_card.setdefault(str(card_id), []).append(task)
    for bucket in tasks_by_task_list.values():
        bucket.sort(key=lambda x: x.get("position") or 0)
    for bucket in orphan_tasks_by_card.values():
        bucket.sort(key=lambda x: x.get("position") or 0)
    return tasks_by_task_list, orphan_tasks_by_card


def append_card_inner_lines(
    lines: list[str],
    *,
    card_id: str,
    card: dict[str, Any],
    card_label_names: list[str],
    task_lists_by_card: dict[str, list[dict[str, Any]]],
    tasks_by_task_list: dict[str, list[dict[str, Any]]],
    orphan_tasks_by_card: dict[str, list[dict[str, Any]]],
    comments_rows: list[str],
) -> None:
    """Строки одной карточки внутри колонки (отступ два пробела), как в снимке доски."""
    title = str(card.get("name") or "Без названия")
    lines.append(f"  📋 КАРТОЧКА: {title}")
    description = str(card.get("description") or "").strip()
    if description:
        lines.append("  📝 Описание:")
        for raw_line in description.splitlines():
            clean_line = str(raw_line).strip()
            if clean_line:
                lines.append(f"  {clean_line}")

    if card_label_names:
        unique_labels = ", ".join(sorted(set(card_label_names), key=str.lower))
        lines.append(f"  🏷️ Лейблы: {unique_labels}")

    card_task_lists = task_lists_by_card.get(card_id, [])
    if card_task_lists:
        for task_list in card_task_lists:
            task_list_id = task_list.get("id")
            task_items = tasks_by_task_list.get(str(task_list_id), []) if task_list_id is not None else []
            if task_items:
                task_list_name = str(task_list.get("name") or "Без названия")
                lines.append(f"  🗂️ ЧЕК-ЛИСТ: {task_list_name}")
                for task in task_items:
                    mark = "✅" if task.get("isCompleted") else "☐"
                    task_name = str(task.get("name") or "Без названия")
                    lines.append(f"  - {mark} {task_name}")
    else:
        orphan_tasks = orphan_tasks_by_card.get(card_id, [])
        if orphan_tasks:
            lines.append("  🗂️ ЧЕК-ЛИСТ: Без названия")
            for task in orphan_tasks:
                mark = "✅" if task.get("isCompleted") else "☐"
                task_name = str(task.get("name") or "Без названия")
                lines.append(f"  - {mark} {task_name}")

    if comments_rows:
        lines.append("  💬 КОММЕНТАРИИ:")
        for text in comments_rows:
            lines.append(f"  - {text}")


def render_single_card_in_column(
    *,
    list_name: str,
    card: dict[str, Any],
    card_label_names: list[str],
    task_lists: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    comments_rows: list[str],
) -> str:
    """Одна колонка с одной карточкой (просмотр из Telegram / снимок карточки)."""
    card_id = str(card.get("id") or "")
    tls_by_card = build_task_lists_by_card(task_lists)
    tasks_by_tl, orphans = build_tasks_index(tasks)
    lines: list[str] = [
        f"📁 КОЛОНКА: {list_name or 'Без названия'}",
        "",
    ]
    append_card_inner_lines(
        lines,
        card_id=card_id,
        card=card,
        card_label_names=card_label_names,
        task_lists_by_card=tls_by_card,
        tasks_by_task_list=tasks_by_tl,
        orphan_tasks_by_card=orphans,
        comments_rows=comments_rows,
    )
    return "\n".join(lines).rstrip()


def format_checklist_block(checklist_name: str, items: list[str], *, completed: list[bool] | None = None) -> str:
    """Фрагмент снимка: один чек-лист с пунктами (для отчёта исполнителя)."""
    name = (checklist_name or "").strip() or "Без названия"
    out = [f"🗂️ ЧЕК-ЛИСТ: {name}"]
    for i, item_name in enumerate(items):
        done = bool(completed[i]) if completed and i < len(completed) else False
        mark = "✅" if done else "☐"
        out.append(f"  - {mark} {item_name}")
    return "\n".join(out)


def format_description_block(text: str) -> str:
    """Фрагмент снимка: описание карточки."""
    body = (text or "").strip()
    if not body:
        return ""
    lines = ["📝 Описание:"]
    for raw_line in body.splitlines():
        clean = str(raw_line).strip()
        if clean:
            lines.append(f"  {clean}")
    return "\n".join(lines)


def format_comments_block(lines_of_text: list[str]) -> str:
    """Фрагмент снимка: блок комментариев."""
    rows = [str(x).strip() for x in lines_of_text if str(x).strip()]
    if not rows:
        return ""
    out = ["💬 КОММЕНТАРИИ:"]
    for text in rows:
        out.append(f"  - {' '.join(text.split())}")
    return "\n".join(out)


def format_labels_on_card_line(label_names: list[str]) -> str:
    names = [str(x).strip() for x in label_names if str(x).strip()]
    if not names:
        return ""
    unique = ", ".join(sorted(set(names), key=str.lower))
    return f"🏷️ Лейблы: {unique}"


def format_update_card_labels_report_line(label_names: list[str]) -> str:
    """Итоговый список лейблов карточки после update_card (не дельта «добавлено/удалено»)."""
    names = [str(x).strip() for x in label_names if str(x).strip()]
    if not names:
        return ""
    unique = ", ".join(sorted(set(names), key=str.lower))
    return f"Изменённый список лейблов: {unique}"


def format_update_card_labels_delta_line(before: list[str], after: list[str]) -> str:
    """Лейблы карточки «было» → «стало»; если «до» неизвестно — как итоговый список."""
    bset = sorted({str(x).strip() for x in before if str(x).strip()}, key=str.lower)
    aset = sorted({str(x).strip() for x in after if str(x).strip()}, key=str.lower)
    bs = ", ".join(bset)
    as_ = ", ".join(aset)
    if not bs and not as_:
        return ""
    if not bs:
        return format_update_card_labels_report_line(list(aset))
    if bs != as_:
        return f"🏷️ Лейблы: «{bs}» → «{as_}»"
    return format_update_card_labels_report_line(list(aset))
