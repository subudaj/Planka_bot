def normalize_name(value: str | None) -> str:
    if value is None:
        return ""
    return " ".join(str(value).strip().lower().split())
