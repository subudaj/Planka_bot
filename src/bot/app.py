from telegram import BotCommand
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters

from src.bot.handlers import BotHandlers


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
    app.add_handler(CallbackQueryHandler(handlers.handle_show_cards, pattern=r"^nav_show_cards:"))
    app.add_handler(CallbackQueryHandler(handlers.handle_open_card, pattern=r"^open_card:"))
    app.add_handler(CallbackQueryHandler(handlers.handle_show_card_snapshot, pattern=r"^show_card:"))
    app.add_handler(CallbackQueryHandler(handlers.handle_show_group_setup, pattern=r"^show_group_setup$"))
    app.add_handler(CallbackQueryHandler(handlers.handle_confirm_action_yes, pattern=r"^confirm_action_yes$"))
    app.add_handler(CallbackQueryHandler(handlers.handle_confirm_action_no, pattern=r"^confirm_action_no$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handlers.handle_text))
    return app
