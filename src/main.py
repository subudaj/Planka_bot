from src.bot.app import build_application
from src.bot.handlers import BotHandlers
from src.config import load_settings, validate_settings
from src.dialog.manager import DialogManager
from src.dialog.state_store import StateStore
from src.executor.action_executor import ActionExecutor
from src.logging_setup import setup_logging
from src.nlp.service import NlpService
from src.planka.client import PlankaClient


def main() -> None:
    settings = load_settings()
    setup_logging(settings.app_log_level)
    validate_settings(settings)

    state_store = StateStore(settings.state_db_path)
    allowed_user_ids: set[int] = set(settings.allowed_telegram_user_ids) | set(state_store.list_extra_allowed_user_ids())
    nlp_service = NlpService(settings)
    dialog_manager = DialogManager()
    planka_client = PlankaClient(settings)
    executor = ActionExecutor(planka_client)

    handlers = BotHandlers(
        settings=settings,
        allowed_user_ids=allowed_user_ids,
        nlp_service=nlp_service,
        dialog_manager=dialog_manager,
        action_executor=executor,
        planka_client=planka_client,
        state_store=state_store,
    )
    app = build_application(settings.telegram_bot_token, handlers)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
