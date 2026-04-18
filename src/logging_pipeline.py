"""
Пошаговый лог одного пользовательского сообщения: где именно остановился поток.
Файлы: debug_logs/pipeline/<trace_id>.md рядом с корнем проекта.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

logger = logging.getLogger(__name__)


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def pipeline_debug_dir() -> Path:
    return _project_root() / "debug_logs" / "pipeline"


@dataclass
class PipelineTrace:
    """Один прогон: Telegram → … → ответ. Добавляйте шаги по мере прохождения."""

    trace_id: str
    user_id: int
    user_text_preview: str
    chat_hint: str
    mode: str = ""
    steps: list[tuple[str, bool, str]] = field(default_factory=list)
    outcome: str = ""
    error_short: str = ""

    def add(self, step_name: str, ok: bool, detail: str = "") -> None:
        safe = (detail or "").replace("\n", " ").strip()
        if len(safe) > 800:
            safe = safe[:797] + "…"
        self.steps.append((step_name, ok, safe))
        logger.info(
            "PIPELINE %s | %s | %s | %s",
            self.trace_id,
            "OK" if ok else "FAIL",
            step_name,
            safe[:400],
        )

    def set_outcome(self, text: str) -> None:
        self.outcome = text[:500]

    def set_error(self, text: str) -> None:
        self.error_short = (text or "")[:800]

    def write_file(self) -> Path | None:
        """Сохранить итог в markdown. Безопасно вызывать из finally."""
        pipeline_debug_dir().mkdir(parents=True, exist_ok=True)
        path = pipeline_debug_dir() / f"{self.trace_id}.md"
        lines = [
            "# Pipeline trace",
            "",
            f"- trace_id: `{self.trace_id}`",
            f"- time: {datetime.now().isoformat(timespec='seconds')}",
            f"- user_id: {self.user_id}",
            f"- chat: {self.chat_hint}",
            f"- mode: {self.mode or '—'}",
            f"- user_text: {self.user_text_preview!r}",
            "",
            "## Steps (порядок выполнения)",
            "",
        ]
        for i, (name, ok, det) in enumerate(self.steps, start=1):
            mark = "OK" if ok else "FAIL"
            lines.append(f"{i}. **{mark}** `{name}`")
            if det:
                lines.append(f"   - {det}")
            lines.append("")
        if self.error_short:
            lines.extend(["## Ошибка (кратко)", "", self.error_short, ""])
        if self.outcome:
            lines.extend(["## Итог", "", self.outcome, ""])
        try:
            path.write_text("\n".join(lines), encoding="utf-8")
            logger.info("PIPELINE_FILE=%s", path)
            return path
        except OSError:
            logger.exception("Failed to write pipeline trace file")
            return None


def new_pipeline_trace(
    *,
    user_id: int,
    user_text: str,
    source_is_dm: bool,
    chat_id: int | None,
) -> PipelineTrace:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    tid = f"{stamp}_{uuid4().hex[:8]}"
    chat_hint = f"dm" if source_is_dm else f"chat_id={chat_id}"
    preview = user_text.strip()[:500]
    return PipelineTrace(trace_id=tid, user_id=user_id, user_text_preview=preview, chat_hint=chat_hint)
