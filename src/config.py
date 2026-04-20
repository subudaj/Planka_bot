import logging
import os
from pathlib import Path
from dataclasses import dataclass

from dotenv import load_dotenv

logger = logging.getLogger(__name__)


load_dotenv()


def parse_allowed_telegram_user_ids(raw: str) -> frozenset[int]:
    """Comma- or semicolon-separated Telegram user ids, e.g. \"123456\" or \"111,222\"."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return frozenset()
    parts = [p.strip() for p in cleaned.replace(";", ",").split(",") if p.strip()]
    return frozenset(int(p) for p in parts)


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    allowed_telegram_user_ids: frozenset[int]
    planka_base_url: str
    planka_auth_mode: str
    planka_api_key: str
    planka_bearer_token: str
    planka_project_id: str
    planka_board_id: str
    planka_default_list_id: str
    nlp_provider: str
    nlp_fallback_enabled: bool
    yandex_gpt_api_url: str
    yandex_gpt_folder_id: str
    yandex_gpt_api_key: str
    yandex_gpt_model_uri: str
    llm_general_prompt_path: str
    llm_general_tools_path: str
    llm_card_prompt_path: str
    llm_snapshot_structure_prompt_path: str
    board_llm_diff_report_enabled: bool
    llm_board_diff_report_prompt_path: str
    app_log_level: str
    state_db_path: str
    http_timeout_seconds: float


def _to_bool(value: str, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def load_settings() -> Settings:
    return Settings(
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        allowed_telegram_user_ids=parse_allowed_telegram_user_ids(os.getenv("ALLOWED_TELEGRAM_USER_ID", "")),
        planka_base_url=os.getenv("PLANKA_BASE_URL", "http://planka:1337").rstrip("/"),
        planka_auth_mode=os.getenv("PLANKA_AUTH_MODE", "api_key"),
        planka_api_key=os.getenv("PLANKA_API_KEY", ""),
        planka_bearer_token=os.getenv("PLANKA_BEARER_TOKEN", ""),
        planka_project_id=os.getenv("PLANKA_PROJECT_ID", ""),
        planka_board_id=os.getenv("PLANKA_BOARD_ID", ""),
        planka_default_list_id=os.getenv("PLANKA_DEFAULT_LIST_ID", ""),
        nlp_provider=os.getenv("NLP_PROVIDER", "yandex"),
        nlp_fallback_enabled=_to_bool(os.getenv("NLP_FALLBACK_ENABLED", "true"), True),
        yandex_gpt_api_url=os.getenv(
            "YANDEX_GPT_API_URL",
            "https://llm.api.cloud.yandex.net/v1/chat/completions",
        ),
        yandex_gpt_folder_id=os.getenv("YANDEX_GPT_FOLDER_ID", ""),
        yandex_gpt_api_key=os.getenv("YANDEX_GPT_API_KEY", ""),
        yandex_gpt_model_uri=os.getenv("YANDEX_GPT_MODEL_URI", ""),
        llm_general_prompt_path=os.getenv("LLM_GENERAL_PROMPT_PATH", "prompts/system_prompt_general_tools.md"),
        llm_general_tools_path=os.getenv("LLM_GENERAL_TOOLS_PATH", "prompts/tools_general.json"),
        llm_card_prompt_path=os.getenv("LLM_CARD_PROMPT_PATH", "prompts/system_prompt_card_context.md"),
        llm_snapshot_structure_prompt_path=os.getenv(
            "LLM_SNAPSHOT_STRUCTURE_PROMPT_PATH",
            "prompts/system_prompt_board_snapshot_structure.md",
        ),
        board_llm_diff_report_enabled=_to_bool(os.getenv("BOARD_LLM_DIFF_REPORT_ENABLED", "false"), False),
        llm_board_diff_report_prompt_path=os.getenv(
            "LLM_BOARD_DIFF_REPORT_PROMPT_PATH",
            "prompts/system_prompt_board_diff_report.md",
        ),
        app_log_level=os.getenv("APP_LOG_LEVEL", "INFO"),
        state_db_path=os.getenv("STATE_DB_PATH", "/app/data/state.db"),
        http_timeout_seconds=float(os.getenv("HTTP_TIMEOUT_SECONDS", "20")),
    )


def validate_settings(settings: Settings) -> None:
    missing = []
    if not settings.telegram_bot_token:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not settings.allowed_telegram_user_ids:
        missing.append("ALLOWED_TELEGRAM_USER_ID (at least one numeric id)")
    if not settings.planka_base_url:
        missing.append("PLANKA_BASE_URL")
    if settings.planka_auth_mode == "api_key" and not settings.planka_api_key:
        missing.append("PLANKA_API_KEY")
    if settings.planka_auth_mode == "bearer" and not settings.planka_bearer_token:
        missing.append("PLANKA_BEARER_TOKEN")
    if not settings.planka_board_id:
        missing.append("PLANKA_BOARD_ID")
    if not settings.planka_default_list_id:
        missing.append("PLANKA_DEFAULT_LIST_ID")
    if settings.nlp_provider == "yandex":
        if not settings.yandex_gpt_api_key:
            missing.append("YANDEX_GPT_API_KEY")
        if not settings.yandex_gpt_model_uri:
            missing.append("YANDEX_GPT_MODEL_URI")
        if not Path(settings.llm_general_prompt_path).exists():
            missing.append("LLM_GENERAL_PROMPT_PATH(file not found)")
        if not Path(settings.llm_general_tools_path).exists():
            missing.append("LLM_GENERAL_TOOLS_PATH(file not found)")
        if not Path(settings.llm_card_prompt_path).exists():
            missing.append("LLM_CARD_PROMPT_PATH(file not found)")
        if not Path(settings.llm_snapshot_structure_prompt_path).exists():
            missing.append("LLM_SNAPSHOT_STRUCTURE_PROMPT_PATH(file not found)")
        if not Path(settings.llm_board_diff_report_prompt_path).exists():
            missing.append("LLM_BOARD_DIFF_REPORT_PROMPT_PATH(file not found)")
        url = (settings.yandex_gpt_api_url or "").strip()
        if url and "chat/completions" not in url:
            logger.warning(
                "YANDEX_GPT_API_URL не похож на OpenAI-совместимый chat/completions "
                "(в URL нет «chat/completions»). Запросы с полями messages/tools в формате OpenAI "
                "на эндпоинт foundationModels/.../completion часто дают HTTP 400. "
                "Рекомендуется: https://llm.api.cloud.yandex.net/v1/chat/completions"
            )
    if missing:
        raise ValueError("Missing required settings: " + ", ".join(missing))
