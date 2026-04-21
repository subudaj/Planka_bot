import logging

from telegram import BotCommand
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from src.bot.handlers import BotHandlers

logger = logging.getLogger(__name__)


async def _log_handler_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Логирует необработанные исключения в обработчиках (в консоль / логгер)."""
    err = context.error
    if err:
        logger.exception("Необработанная ошибка в обработчике Telegram: %s", err, exc_info=err)


async def _setup_bot_command_menu(application: Application) -> None:
    """Меню «/» в Telegram: только команды с обработчиками (убирает лишнее из BotFather)."""
    await application.bot.set_my_commands(
        [
            BotCommand("start", "Персональная доска и панель"),
            BotCommand("desk", "Показать доску"),
            BotCommand("lables", "Лейблы доски"),
            BotCommand(
                "reset_context",
                "Сбросить контекст истории чата — только в чате, где введена команда",
            ),
            BotCommand("add_user", "Добавить пользователя по Telegram ID"),
        ]
    )


def build_application(token: str, handlers: BotHandlers) -> Application:
    app = Application.builder().token(token).post_init(_setup_bot_command_menu).build()
    app.add_handler(CommandHandler("start", handlers.start))
    app.add_handler(CommandHandler("desk", handlers.handle_desk_command))
    app.add_handler(CommandHandler("lables", handlers.handle_lables_command))
    app.add_handler(CommandHandler("reset_context", handlers.handle_reset_context))
    app.add_handler(CommandHandler("add_user", handlers.handle_add_user))
    app.add_handler(CallbackQueryHandler(handlers.handle_show_cards, pattern=r"^(nl:\d+|nav_show_cards:.+)$"))
    app.add_handler(CallbackQueryHandler(handlers.handle_open_card, pattern=r"^(pc:\d+|open_card:.+)$"))
    app.add_handler(CallbackQueryHandler(handlers.handle_show_card_snapshot, pattern=r"^show_card:"))
    app.add_handler(CallbackQueryHandler(handlers.handle_show_group_setup, pattern=r"^show_group_setup$"))
    app.add_handler(CallbackQueryHandler(handlers.handle_confirm_action_yes, pattern=r"^confirm_action_yes$"))
    app.add_handler(CallbackQueryHandler(handlers.handle_confirm_action_no, pattern=r"^confirm_action_no$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.handle_text))
    app.add_error_handler(_log_handler_error)
    return app
