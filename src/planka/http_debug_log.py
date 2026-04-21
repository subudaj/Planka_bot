"""
Сырые ответы Planka HTTP в файлы: debug_logs/planka_http/<timestamp>_<id>.md
Чтобы разбирать формат без поиска по консоли.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import uuid4

import httpx

_MAX_BODY_CHARS = 512 * 1024


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def planka_http_debug_dir() -> Path:
    return _project_root() / "debug_logs" / "planka_http"


def _redact_headers(headers: httpx.Headers) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in headers.items():
        lk = key.lower()
        if lk in ("authorization", "x-api-key"):
            out[key] = "***"
        else:
            out[key] = value
    return out


def is_get_list_cards_path(path: str) -> bool:
    p = path.rstrip("/")
    return "/api/lists/" in p and p.endswith("/cards")


def write_planka_http_dump(
    *,
    method: str,
    path: str,
    url: str,
    response: httpx.Response,
    body_text: str,
    note: str = "",
) -> Path | None:
    """Сохранить ответ в markdown. Возвращает путь или None при ошибке записи."""
    planka_http_debug_dir().mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    short = uuid4().hex[:8]
    out_path = planka_http_debug_dir() / f"{stamp}_{short}.md"

    truncated = False
    raw = body_text
    if len(raw) > _MAX_BODY_CHARS:
        raw = raw[:_MAX_BODY_CHARS]
        truncated = True

    lines: list[str] = [
        "# Planka HTTP dump",
        "",
        f"- time: {datetime.now().isoformat(timespec='seconds')}",
        f"- note: {note or '—'}",
        f"- method: `{method}`",
        f"- path: `{path}`",
        f"- url: `{url}`",
        f"- status_code: {response.status_code}",
        f"- content_length_header: {response.headers.get('content-length', '—')!r}",
        f"- content_type: {response.headers.get('content-type', '—')!r}",
        "",
        "## Response headers (чувствительные значения скрыты)",
        "",
        "```",
    ]
    for k, v in sorted(_redact_headers(response.headers).items()):
        lines.append(f"{k}: {v}")
    lines.extend(["```", "", "## Response body (raw text)", ""])
    if truncated:
        lines.append(f"(обрезано после {_MAX_BODY_CHARS} символов)")
        lines.append("")
    lines.append("```")
    lines.append(raw)
    lines.append("```")
    lines.append("")

    try:
        out_path.write_text("\n".join(lines), encoding="utf-8")
    except OSError:
        return None
    return out_path
