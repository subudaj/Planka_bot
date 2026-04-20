"""Текст замечаний исполнителя для промпта сравнения снимков доски."""

from src.executor.action_executor import ActionOutcome, ReportEvent


def format_executor_notes_for_board_diff(outcome: ActionOutcome) -> str:
    """Собирает служебный текст и ошибки для передачи во вторую модель."""
    parts: list[str] = []
    t = str(outcome.text or "").strip()
    if t:
        parts.append(t)

    for ev in outcome.report_events or []:
        if not isinstance(ev, ReportEvent):
            continue
        if not ev.success and ev.error:
            parts.append(str(ev.error).strip())
        for ln in ev.lines or []:
            s = str(ln or "").strip()
            if s and "ошиб" in s.lower():
                parts.append(s)

    if not outcome.success:
        parts.append("Итог выполнения: неуспех (success=false).")

    deduped: list[str] = []
    seen: set[str] = set()
    for p in parts:
        s = p.strip()
        if s and s not in seen:
            seen.add(s)
            deduped.append(s)
    out = "\n".join(deduped)
    return out.strip() or "нет"
