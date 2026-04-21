"""Допустимые slug цветов лейбла Planka — синхронизировать с enum в prompts/tools_general.json."""

from __future__ import annotations

# Значения из tools_general.json (create_label / update_label → label_color).
ALLOWED_LABEL_COLOR_SLUGS: frozenset[str] = frozenset(
    {
        "berry-red",
        "pumpkin-orange",
        "lagoon-blue",
        "pink-tulip",
        "light-mud",
        "orange-peel",
        "bright-moss",
        "antique-blue",
        "dark-granite",
        "lagune-blue",
        "sunny-grass",
        "morning-sky",
        "light-orange",
        "midnight-blue",
        "tank-green",
        "gun-metal",
        "wet-moss",
        "red-burgundy",
        "light-concrete",
        "apricot-red",
        "desert-sand",
        "navy-blue",
        "egg-yellow",
        "coral-green",
        "light-cocoa",
    }
)

# В API Planka для «лагуны» обычно используется lagoon-blue; lagune-blue оставлен в tools для совместимости.
_SLUG_FOR_PLANKA_API: dict[str, str] = {
    "lagune-blue": "lagoon-blue",
}


def slug_for_planka_api(slug: str) -> str:
    """Тот JSON, что уходит в POST/PATCH лейбла."""
    s = (slug or "").strip()
    return _SLUG_FOR_PLANKA_API.get(s, s)


def is_allowed_label_color_slug(raw: str | None) -> bool:
    s = (raw or "").strip()
    return bool(s) and s in ALLOWED_LABEL_COLOR_SLUGS


def format_label_with_color_slug(name: str, color_slug: str | None) -> str:
    """Строка для снимка: «Имя (slug)» или только имя, если цвет неизвестен."""
    n = (name or "").strip() or "Без названия"
    c = (color_slug or "").strip()
    if c:
        return f"{n} ({c})"
    return n
