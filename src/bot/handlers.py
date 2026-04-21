from typing import Any
import logging
import re

from telegram import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import ContextTypes

from src.dialog.manager import DialogManager
from src.dialog.state_store import StateStore
from src.executor.action_executor import ActionExecutor, ActionOutcome, ReportEvent
from src.integrations.forum_topics import (
    backfill_missing_card_topics,
    build_group_setup_instruction_text,
    build_group_workflow_instruction_text,
    clear_forum_group_if_invalid,
    close_card_topic,
    delete_card_topic_routing,
    ensure_card_topic_routing,
    get_card_topic_routing,
    get_last_used_group_id,
    remember_forum_group_from_chat,
    send_to_card_topic,
    sync_topic_title_with_card,
)
from src.config import Settings
from src.logging_pipeline import new_pipeline_trace
from src.nlp.contracts import ParsedCommand
from src.nlp.service import NlpService
from src.reporting.command_mutations import command_mutates_planka_board
from src.reporting.executor_notes import format_executor_notes_for_board_diff
from src.planka.client import PlankaClient
from src.planka.label_colors import format_label_with_color_slug
from src.planka.mappers import normalize_name
from src.planka.snapshot_render import (
    append_card_inner_lines,
    build_task_lists_by_card,
    build_tasks_index,
    render_single_card_in_column,
)
from src.bot.telegram_text import TELEGRAM_MAX_MESSAGE_LENGTH, send_text_in_telegram_limit

MAIN_SELECT_BUTTON = "📋 Выбрать карточку"
GROUP_SETUP_BUTTON = "🏢 Как подключить рабочую группу?"
GROUP_SETUP_CALLBACK = "show_group_setup"
RESET_CONTEXT_TEXT = "сбросить контекст"
SHOW_BOARD_TEXT = "покажи доску"
SHOW_LABELS_TEXT = "покажи лейблы"
CONFIRM_ACTION_YES_CALLBACK = "confirm_action_yes"
CONFIRM_ACTION_NO_CALLBACK = "confirm_action_no"
HISTORY_LIMIT = 10
# Короткие callback_data: у Telegram лимит 64 байта UTF-8 на кнопку (иначе обрезание / несовпадение паттерна).
CALLBACK_NAV_LIST_PREFIX = "nl:"
CALLBACK_PICK_CARD_PREFIX = "pc:"
LEGACY_NAV_LIST_PREFIX = "nav_show_cards:"
LEGACY_OPEN_CARD_PREFIX = "open_card:"
STATE_NAV_BOARD_LIST_IDS = "nav_board_list_ids"
STATE_NAV_CARD_OPEN_IDS = "nav_card_open_ids"
logger = logging.getLogger(__name__)

BOARD_DIFF_LLM_FAILED_TEXT = (
    "Изменения на доске могли быть уже применены. "
    "Не удалось сформировать текст отчёта по снимкам (ошибка связи с моделью или пустой ответ). "
    "При необходимости посмотрите актуальное состояние доски командой «покажи доску»."
)


def resolve_list_display_name_from_board_lists(lists: list[Any], list_id: Any) -> str:
    """Имя колонки по included lists из get_board_context; id сравниваются как str."""
    if list_id is None or list_id == "":
        return ""
    sid = str(list_id)
    for item in lists:
        if not isinstance(item, dict):
            continue
        if str(item.get("id")) == sid:
            return str(item.get("name") or "").strip()
    return ""


UNAUTHORIZED_ONBOARDING_TEXT = (
    "Вы пока не подключены к рабочей команде этого бота.\n\n"
    "Чтобы поднять свою инфраструктуру:\n"
    "— разверните Planka (свой сервер или облако);\n"
    "— создайте доску и настройте доступ по API;\n"
    "— задайте переменные окружения бота (Telegram, Planka, LLM) по инструкции проекта.\n\n"
    "Если вас пригласил участник команды, пусть он выполнит команду /add_user и укажет ваш числовой "
    "Telegram ID (его можно посмотреть в профиле / настройках Telegram).\n\n"
    "Выдача готового архива проекта со скриптами для скачивания планируется отдельно."
)


def get_main_reply_keyboard(show_group_setup_button: bool = False) -> ReplyKeyboardMarkup:
    rows = [[MAIN_SELECT_BUTTON]]
    if show_group_setup_button:
        rows.append([GROUP_SETUP_BUTTON])
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        is_persistent=True,
    )


class BotHandlers:
    def __init__(
        self,
        settings: Settings,
        allowed_user_ids: set[int],
        nlp_service: NlpService,
        dialog_manager: DialogManager,
        action_executor: ActionExecutor,
        planka_client: PlankaClient,
        state_store: StateStore,
    ) -> None:
        self._settings = settings
        self._allowed_user_ids = allowed_user_ids
        self._nlp = nlp_service
        self._dialog = dialog_manager
        self._executor = action_executor
        self._planka = planka_client
        self._state_store = state_store
        self._memory_state: dict[int, dict[str, Any]] = {}

    async def _reply_text_chunked(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        text: str,
        reply_markup: Any = None,
        parse_mode: str | None = None,
        disable_web_page_preview: bool | None = None,
        reply_to_message: Message | None = None,
    ) -> None:
        """Ответ пользователю с учётом лимита Telegram на длину одного сообщения."""
        await send_text_in_telegram_limit(
            update=update,
            context=context,
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            disable_web_page_preview=disable_web_page_preview,
            reply_to_message=reply_to_message or update.effective_message,
        )

    async def _reply_unauthorized_onboarding(self, update: Update) -> None:
        msg = update.effective_message
        if not msg:
            return
        await msg.reply_text(UNAUTHORIZED_ONBOARDING_TEXT, reply_markup=ReplyKeyboardRemove())

    def _is_private_bot_dm(self, update: Update) -> bool:
        """Личный чат пользователя с ботом (не группа)."""
        chat = update.effective_chat
        user = update.effective_user
        if not chat or not user:
            return False
        return chat.type == Chat.PRIVATE and int(chat.id) == int(user.id)

    def _append_dm_preview_view_history(self, update: Update, state: dict[str, Any], text: str) -> None:
        """В ЛС: одна строка user в историю для LLM (просмотр карточки / лейблов)."""
        if not self._is_private_bot_dm(update):
            return
        cleaned = str(text or "").strip()
        if not cleaned:
            return
        uid = update.effective_user.id if update.effective_user else 0
        if not uid:
            return
        self._append_history(state, update, True, "user", cleaned)
        self._state_store.set(uid, state)

    def _planka_for_state(self, state: dict[str, Any]) -> PlankaClient:
        bid = state.get("personal_planka_board_id")
        lid = state.get("personal_planka_default_list_id")
        if bid:
            return self._planka.scoped(str(bid), str(lid) if lid else None)
        return self._planka

    def _bind_planka_to_state(self, state: dict[str, Any]) -> None:
        state["_planka"] = self._planka_for_state(state)

    async def _ensure_personal_board(self, user_id: int, state: dict[str, Any]) -> None:
        project_id = (self._settings.planka_project_id or "").strip()
        if not project_id:
            return
        if state.get("personal_planka_board_id"):
            return
        try:
            name = f"TG {user_id}"
            resp = await self._planka.create_board_in_project(project_id, name)
            item = resp.get("item") or {}
            bid = item.get("id")
            if not bid:
                logger.error("create_board_in_project returned no board id")
                return
            scoped = self._planka.scoped(str(bid), None)
            default_lid = await scoped.ensure_default_list_id()
            state["personal_planka_board_id"] = str(bid)
            if default_lid:
                state["personal_planka_default_list_id"] = str(default_lid)
            self._state_store.set(user_id, state)
        except Exception:
            logger.exception("Failed to create personal Planka board for user %s", user_id)

    def _show_group_setup_button(self, state: dict[str, Any]) -> bool:
        return bool(state.get("show_group_setup_button")) and get_last_used_group_id(state) is None

    def _main_keyboard(self, state: dict[str, Any]) -> ReplyKeyboardMarkup:
        return get_main_reply_keyboard(show_group_setup_button=self._show_group_setup_button(state))

    def _is_in_saved_card_topic(self, update: Update, state: dict[str, Any]) -> bool:
        """Сообщение в теме форума, привязанной к карточке (не general)."""
        chat = update.effective_chat
        msg = update.effective_message
        if not chat or not msg:
            return False
        if chat.type != Chat.SUPERGROUP or not getattr(chat, "is_forum", False):
            return False
        th = getattr(msg, "message_thread_id", None)
        if th is None:
            return False
        forum = state.get("forum_topics")
        if not isinstance(forum, dict):
            return False
        topics = forum.get("card_topics")
        if not isinstance(topics, dict):
            return False
        for row in topics.values():
            if isinstance(row, dict):
                try:
                    if int(row.get("topic_id") or 0) == int(th):
                        return True
                except (TypeError, ValueError):
                    continue
        return False

    def _effective_message_matches_forum_topic(
        self, update: Update, *, group_id: int, topic_id: int
    ) -> bool:
        """Текущее сообщение или сообщение с inline-кнопкой в той же ветке форума (группа + topic_id)."""
        chat = update.effective_chat
        msg = update.effective_message
        if not chat or not msg:
            return False
        try:
            if int(chat.id) != int(group_id):
                return False
        except (TypeError, ValueError):
            return False
        th = getattr(msg, "message_thread_id", None)
        if th is None:
            return False
        try:
            return int(th) == int(topic_id)
        except (TypeError, ValueError):
            return False

    def _card_id_for_topic_thread(self, update: Update, state: dict[str, Any]) -> str | None:
        """Если сообщение в теме форума, привязанной к карточке — вернуть её card_id."""
        chat = update.effective_chat
        msg = update.effective_message
        if not chat or not msg:
            return None
        if chat.type != Chat.SUPERGROUP or not getattr(chat, "is_forum", False):
            return None
        th = getattr(msg, "message_thread_id", None)
        if th is None:
            return None
        forum = state.get("forum_topics")
        if not isinstance(forum, dict):
            return None
        topics = forum.get("card_topics")
        if not isinstance(topics, dict):
            return None
        for card_id_str, row in topics.items():
            if not isinstance(row, dict):
                continue
            try:
                if int(row.get("topic_id") or 0) == int(th):
                    return str(card_id_str)
            except (TypeError, ValueError):
                continue
        return None

    async def _sync_state_from_card_topic(self, update: Update, state: dict[str, Any]) -> None:
        """В теме карточки подставляем current/last_card из маршрутизации темы."""
        cid = self._card_id_for_topic_thread(update, state)
        if not cid:
            return
        state["current_card_id"] = cid
        state["last_card_id"] = cid
        try:
            pl = self._planka_for_state(state)
            card_resp = await pl.get_card(cid)
            card = card_resp.get("item") or {}
            name = card.get("name")
            if name:
                state["last_card_title"] = str(name)
        except Exception:
            logger.exception("Failed to refresh card from forum topic")

    def _other_card_topic_refusal_message(self, current_title: str) -> str:
        title = current_title or "текущая карточка"
        return (
            f"Этот чат предназначен для работы только с картой «{title}». "
            "Для показа или изменения других карточек пишите в general или в тему этой карточки."
        )

    @staticmethod
    def _card_topic_allowed_actions() -> set[str]:
        return {
            "show_card",
            "update_card",
            "move_card",
            "delete_card",
            "add_comment",
            "update_comment",
            "delete_comment",
            "checklist_create",
            "checklist_rename",
            "checklist_remove",
            "checklist_add_item",
            "checklist_update",
            "checklist_delete",
            "checklist_complete",
            "checklist_uncomplete",
            "create_list",
            "create_label",
        }

    @staticmethod
    def _card_topic_blocked_board_actions() -> set[str]:
        return {
            "create_card",
            "update_list",
            "delete_list",
            "update_label",
            "delete_label",
        }

    def _card_topic_general_only_message(self) -> str:
        return "Это изменение касается не только текущей карточки. Для такого действия перейдите в general тему."

    def _normalize_card_topic_single_command(
        self,
        command: ParsedCommand,
        *,
        current_title: str,
    ) -> tuple[ParsedCommand | None, str | None]:
        action = str(command.action or "")
        allowed = self._card_topic_allowed_actions()
        blocked_board = self._card_topic_blocked_board_actions()
        current_norm = normalize_name(current_title)

        if action in blocked_board:
            return None, self._card_topic_general_only_message()
        if action not in allowed:
            if action == "unknown":
                return command, None
            return None, self._card_topic_general_only_message()

        explicit_titles = [str(t).strip() for t in list(command.card_titles or []) if str(t).strip()]
        if not explicit_titles and command.card_title:
            title = str(command.card_title).strip()
            if title:
                explicit_titles = [title]

        if explicit_titles:
            if len(explicit_titles) > 1:
                return None, self._other_card_topic_refusal_message(current_title)
            if normalize_name(explicit_titles[0]) != current_norm:
                return None, self._other_card_topic_refusal_message(current_title)

        # In card topic mode all card-scoped actions should explicitly target current card.
        if action != "show_card" or not explicit_titles:
            command.card_title = current_title
            command.card_titles = [current_title]
        else:
            command.card_title = current_title
            command.card_titles = [current_title]
        return command, None

    def _enforce_card_topic_policy(
        self,
        command: ParsedCommand,
        state: dict[str, Any],
    ) -> tuple[ParsedCommand | None, str | None]:
        current_title = str(state.get("last_card_title") or "").strip()
        if not current_title:
            return None, "Не удалось определить текущую карточку темы. Откройте карточку заново."

        work = command.model_copy(deep=True)
        if work.action == "multi_action" or work.operations:
            normalized_ops: list[dict[str, Any]] = []
            for raw_op in work.operations or []:
                try:
                    op = ParsedCommand.model_validate(raw_op)
                except Exception:
                    continue
                normalized_op, error = self._normalize_card_topic_single_command(
                    op,
                    current_title=current_title,
                )
                if error:
                    return None, error
                if normalized_op:
                    normalized_ops.append(normalized_op.model_dump(exclude_none=True))
            work.operations = normalized_ops
            if work.action not in {"multi_action", "unknown"}:
                normalized_root, error = self._normalize_card_topic_single_command(
                    work,
                    current_title=current_title,
                )
                if error:
                    return None, error
                if normalized_root:
                    normalized_root.operations = normalized_ops
                    work = normalized_root
            return work, None

        normalized, error = self._normalize_card_topic_single_command(
            work,
            current_title=current_title,
        )
        if error:
            return None, error
        return normalized, None

    def _reply_markup_for_chat(self, update: Update, state: dict[str, Any]) -> ReplyKeyboardMarkup | ReplyKeyboardRemove:
        if self._is_in_saved_card_topic(update, state):
            return ReplyKeyboardRemove()
        return self._main_keyboard(state)

    def _setup_inline_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([[InlineKeyboardButton(GROUP_SETUP_BUTTON, callback_data=GROUP_SETUP_CALLBACK)]])

    def _confirmation_inline_keyboard(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ Да", callback_data=CONFIRM_ACTION_YES_CALLBACK),
                    InlineKeyboardButton("❌ Нет", callback_data=CONFIRM_ACTION_NO_CALLBACK),
                ]
            ]
        )

    async def _send_group_workflow_intro(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        user_id: int,
        group_chat_id: int,
    ) -> None:
        if state.get("group_workflow_intro_sent"):
            return
        text = build_group_workflow_instruction_text()
        try:
            await context.bot.send_message(chat_id=group_chat_id, text=text)
        except Exception:
            pass
        if group_chat_id != user_id:
            try:
                await context.bot.send_message(chat_id=user_id, text=text)
            except Exception:
                pass
        state["group_workflow_intro_sent"] = True

    async def _invalidate_stale_forum_group(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
    ) -> None:
        await clear_forum_group_if_invalid(context.bot, state)

    async def _backfill_topics_after_first_group_connect(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        user_id: int,
        notify_chat_id: int | None = None,
    ) -> None:
        """При первом подключении рабочей группы создаёт темы для карточек, которые ещё без темы."""
        try:
            await self._ensure_personal_board(user_id, state)
            self._bind_planka_to_state(state)

            async def persist() -> None:
                self._state_store.set(user_id, state)

            created, skipped, failed, total_cards = await backfill_missing_card_topics(
                bot=context.bot,
                state=state,
                planka=self._planka_for_state(state),
                delay_between_topics=0.35,
                persist=persist,
            )
            await persist()
            notify_id = notify_chat_id if notify_chat_id is not None else user_id
            lines: list[str] = []
            if created:
                lines.append(f"Создано тем для карточек: {created}.")
            if failed:
                lines.append(
                    f"Не удалось создать тему для {failed} карточек — проверьте, что бот админ и может управлять темами."
                )
            if total_cards > 0 and created == 0 and failed == 0:
                lines.append(
                    f"Карточек на доске: {total_cards}. У всех уже есть привязка к теме — новые темы не создавались."
                )
            text = " ".join(lines).strip()
            if text:
                await context.bot.send_message(chat_id=notify_id, text=text)
        except Exception:
            logger.exception("backfill topics after group connect")

    async def _remember_forum_group(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        user_id: int,
    ) -> None:
        chat = update.effective_chat
        if not chat:
            return
        before_group = get_last_used_group_id(state)
        changed = await remember_forum_group_from_chat(context.bot, state, chat.id)
        after_group = get_last_used_group_id(state)
        if after_group is not None:
            state["show_group_setup_button"] = False
        if changed and before_group is None and after_group is not None:
            await self._send_group_workflow_intro(context, state, user_id, after_group)
            await self._backfill_topics_after_first_group_connect(
                context,
                state,
                user_id,
                notify_chat_id=chat.id,
            )

    async def _remember_forum_group_by_chat_id(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        chat_id: int | None,
        user_id: int,
    ) -> None:
        if chat_id is None:
            return
        before_group = get_last_used_group_id(state)
        changed = await remember_forum_group_from_chat(context.bot, state, chat_id)
        after_group = get_last_used_group_id(state)
        if after_group is not None:
            state["show_group_setup_button"] = False
        if changed and before_group is None and after_group is not None:
            await self._send_group_workflow_intro(context, state, user_id, after_group)
            await self._backfill_topics_after_first_group_connect(
                context,
                state,
                user_id,
                notify_chat_id=chat_id,
            )

    async def _on_card_created(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        outcome: ActionOutcome,
    ) -> None:
        if not (outcome.action == "create_card" and outcome.success):
            return
        current = state.get("cards_created_total", 0)
        try:
            current = int(current)
        except (TypeError, ValueError):
            current = 0
        state["cards_created_total"] = current + 1
        if get_last_used_group_id(state) is not None:
            state["show_group_setup_button"] = False
            return
        if state["cards_created_total"] >= 2:
            state["show_group_setup_button"] = True
            if not state.get("group_prompt_sent"):
                state["group_prompt_sent"] = True
                message = (
                    "Для удобной навигации по карточкам предлагаю создать группу, "
                    "это займет 2 минуты."
                )
                await update.effective_message.reply_text(message, reply_markup=self._setup_inline_keyboard())

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        if update.effective_user and update.effective_user.id in self._allowed_user_ids:
            state = self._state_store.get(update.effective_user.id)
            await self._invalidate_stale_forum_group(context, state)
            await self._remember_forum_group(update, context, state, update.effective_user.id)
            self._state_store.set(update.effective_user.id, state)
            keyboard = self._reply_markup_for_chat(update, state)
            await update.message.reply_text(
                "Бот активен. Пишите задачу обычным текстом, выбирайте карточки кнопкой или подключите рабочую группу.",
                reply_markup=keyboard,
            )
            return
        await update.message.reply_text(
            UNAUTHORIZED_ONBOARDING_TEXT,
            reply_markup=ReplyKeyboardRemove(),
        )

    def _ensure_memory(self, user_id: int) -> dict[str, Any]:
        state = self._memory_state.get(user_id)
        if state is None:
            state = {"lists_cache": {}, "cards_cache": {}}
            self._memory_state[user_id] = state
        state.setdefault("lists_cache", {})
        state.setdefault("cards_cache", {})
        return state

    async def _refresh_lists_cache(self, user_id: int, state: dict[str, Any]) -> dict[str, str]:
        memory = self._ensure_memory(user_id)
        pl = self._planka_for_state(state)
        lists = await pl.get_board_lists()
        lists.sort(key=lambda x: x.get("position") or 0)
        lists_cache: dict[str, str] = {}
        for item in lists:
            lid = item.get("id")
            name = item.get("name")
            if lid and name:
                lists_cache[str(lid)] = str(name)
        memory["lists_cache"] = lists_cache
        return lists_cache

    async def _handle_select_card_button(self, update: Update, user_id: int) -> None:
        state = self._state_store.get(user_id)
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        lists_cache = await self._refresh_lists_cache(user_id, state)
        if not lists_cache:
            await update.message.reply_text(
                "На доске пока нет списков.", reply_markup=self._reply_markup_for_chat(update, state)
            )
            return
        ordered = list(lists_cache.items())
        state[STATE_NAV_BOARD_LIST_IDS] = [str(lid) for lid, _ in ordered]
        self._state_store.set(user_id, state)
        keyboard = [
            [InlineKeyboardButton(name, callback_data=f"{CALLBACK_NAV_LIST_PREFIX}{i}")]
            for i, (_, name) in enumerate(ordered)
        ]
        await update.message.reply_text(
            "Выберите список:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    def _card_view_button(self, card_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("Покажи карточку", callback_data=f"show_card:{card_id}")]]
        )

    def _executor_success_reply_markup(
        self, update: Update, state: dict[str, Any], outcome: ActionOutcome
    ) -> ReplyKeyboardMarkup | ReplyKeyboardRemove | InlineKeyboardMarkup:
        """Клавиатура под итоговым отчётом после успешного исполнения (в теме карточки — кнопка «Покажи карточку»)."""
        if self._is_in_saved_card_topic(update, state):
            cid = str(outcome.card_id or "").strip()
            if not cid and outcome.affected_cards:
                cid = str(outcome.affected_cards[0][0] or "").strip()
            if cid:
                return self._card_view_button(cid)
            return ReplyKeyboardRemove()
        if outcome.action == "create_card" and len(outcome.affected_cards) == 1 and outcome.card_id:
            return self._card_view_button(outcome.card_id)
        return self._reply_markup_for_chat(update, state)

    async def _build_card_snapshot_text(self, card_id: str, state: dict[str, Any]) -> str:
        pl = self._planka_for_state(state)
        card_resp = await pl.get_card(card_id)
        card = card_resp.get("item", {})
        included_card = card_resp.get("included", {}) or {}
        task_lists_raw = included_card.get("taskLists", [])
        tasks_raw = included_card.get("tasks", [])
        task_lists = task_lists_raw if isinstance(task_lists_raw, list) else []
        tasks = tasks_raw if isinstance(tasks_raw, list) else []
        if not task_lists:
            task_lists = await pl.get_task_lists_for_card(str(card_id))
        if not tasks:
            tasks = await pl.get_card_tasks(str(card_id))

        board = await pl.get_board_context()
        included = board.get("included", {})
        lists = included.get("lists", []) if isinstance(included.get("lists", []), list) else []
        labels = included.get("labels", []) if isinstance(included.get("labels", []), list) else []
        card_labels = included.get("cardLabels", []) if isinstance(included.get("cardLabels", []), list) else []

        list_name = resolve_list_display_name_from_board_lists(lists, card.get("listId"))

        labels_by_id: dict[str, str] = {}
        for label in labels:
            lid = label.get("id")
            name = label.get("name")
            if lid and name:
                cslug = str(label.get("color") or "").strip()
                labels_by_id[str(lid)] = format_label_with_color_slug(str(name), cslug or None)
        card_label_names: list[str] = []
        cid_key = str(card_id)
        for pair in card_labels:
            if str(pair.get("cardId") or "") != cid_key:
                continue
            label_name = labels_by_id.get(str(pair.get("labelId") or ""))
            if label_name:
                card_label_names.append(label_name)

        actions = await pl.get_card_actions(card_id)
        comments = [a for a in actions if a.get("type") == "commentCard"][-3:]
        comment_rows: list[str] = []
        for row in comments:
            text = str((row.get("data") or {}).get("text") or "").strip()
            if text:
                comment_rows.append(" ".join(text.split()))

        return render_single_card_in_column(
            list_name=list_name,
            card=card if isinstance(card, dict) else {},
            card_label_names=card_label_names,
            task_lists=task_lists,
            tasks=tasks,
            comments_rows=comment_rows,
        )

    def _topic_report_text(self, outcome: ActionOutcome, card_title: str | None) -> str:
        return self._build_executor_report(
            state={},
            outcome=outcome,
            notify_status="skip",
            include_links=False,
            forced_card_title=card_title,
        )

    async def _try_board_diff_llm_report(
        self,
        *,
        snapshot_before: str,
        snapshot_after: str,
        outcome: ActionOutcome,
        pipeline_trace: Any | None,
    ) -> tuple[str | None, str | None]:
        """(текст_отчёта, None) при успехе; (None, текст_ошибки_для_пользователя) при сбое."""
        try:
            text = await self._nlp.board_diff_report(
                snapshot_before=snapshot_before,
                snapshot_after=snapshot_after,
                executor_notes=format_executor_notes_for_board_diff(outcome),
                pipeline_trace=pipeline_trace,
            )
            cleaned = str(text or "").strip()
            if not cleaned:
                return None, BOARD_DIFF_LLM_FAILED_TEXT
            return cleaned, None
        except Exception:
            logger.exception("Board diff LLM report failed")
            return None, BOARD_DIFF_LLM_FAILED_TEXT

    def _compose_override_executor_reply(
        self,
        *,
        state: dict[str, Any],
        outcome: ActionOutcome,
        notify_status: str,
        topic_notes: dict[str, list[str]] | None,
        include_links: bool,
        core_report: str,
    ) -> str:
        """Тело отчёта от LLM по снимкам + те же хвосты, что у классического отчёта (темы, ссылки)."""
        blocks: list[str] = [core_report.strip()]
        flat_notes: list[str] = []
        for vals in (topic_notes or {}).values():
            for v in vals or []:
                s = str(v).strip()
                if s:
                    flat_notes.append(s)
        if flat_notes:
            blocks.append("\n".join(flat_notes))
        body = "\n\n".join(blocks)
        suffix = self._notify_suffix(outcome, notify_status).strip()
        if suffix:
            body = f"{body}\n\n{suffix}"
        links = self._topic_links_for_outcome(state, outcome) if include_links and not topic_notes else []
        if links:
            body += "\n\n"
            if len(links) == 1:
                body += f"Тема карточки: {links[0]}"
            else:
                body += "Темы карточек:\n" + "\n".join(f"{i}. {u}" for i, u in enumerate(links, start=1))
        return body

    async def _build_board_context_for_delete(
        self,
        command: "ParsedCommand",
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Build board_context dict for DialogManager when handling destructive commands.
        Scans both the root command and all operations in a packet.
        """
        from src.dialog.manager import _collect_destructive_ops  # local import to avoid cycles

        destructive_ops = _collect_destructive_ops(command)
        if not destructive_ops:
            return {}

        pl = self._planka_for_state(state)
        ctx: dict[str, Any] = {}

        try:
            # Resolve board data once (used for label lookups)
            board_cache: dict | None = None

            for op in destructive_ops:
                if op.action == "delete_list":
                    col_name = (op.list_name or op.column or "").strip()
                    if col_name and "column_card_count" not in ctx:
                        list_id = await pl.resolve_list_id_by_name(col_name)
                        if list_id:
                            cards = await pl.get_cards_for_list(str(list_id))
                            ctx["column_card_count"] = len(cards)
                            ctx["column_card_names"] = [
                                str(c.get("name") or "") for c in cards if c.get("name")
                            ]

                elif op.action == "delete_label":
                    lbl_name = (op.label_name or op.title or "").strip()
                    if lbl_name and "cards_with_label" not in ctx:
                        found = await pl.find_label_by_name(lbl_name)
                        if found and found.get("id"):
                            label_id = str(found["id"])
                            if board_cache is None:
                                board_cache = await pl.get_board_context()
                            included = board_cache.get("included", {})
                            card_labels = included.get("cardLabels", [])
                            cards_map: dict[str, str] = {
                                str(c.get("id")): str(c.get("name") or "")
                                for c in included.get("cards", [])
                                if c.get("id")
                            }
                            affected: list[str] = []
                            seen_ids: set[str] = set()
                            for cl in card_labels:
                                if str(cl.get("labelId")) == label_id:
                                    cid = str(cl.get("cardId") or "")
                                    if cid and cid not in seen_ids:
                                        seen_ids.add(cid)
                                        name = cards_map.get(cid, "")
                                        if name:
                                            affected.append(name)
                            ctx["cards_with_label"] = affected
        except Exception:
            pass
        return ctx

    @staticmethod
    def _report_section_title(section: str) -> str:
        mapping = {
            "created": "🆕 Создано:",
            "added": "➕ Добавлено:",
            "removed": "➖ Удалено:",
            "renamed": "✏️ Переименовано:",
            "changed": "📝 Изменено:",
            "moved": "🧭 Перемещено:",
        }
        return mapping.get(section, "📝 Изменено:")

    @staticmethod
    def _section_order() -> list[str]:
        return ["created", "added", "removed", "renamed", "changed", "moved"]

    @staticmethod
    def _board_entity_rank(entity: str) -> int:
        if entity == "board_label":
            return 0
        if entity == "board_column":
            return 1
        return 9

    @staticmethod
    def _card_event_sort_key(ev: ReportEvent) -> tuple[int, str]:
        """Стабильный порядок строк внутри одной карточки (каркас сверху, комментарии ниже)."""
        sec = ev.section
        ent = ev.entity
        if sec == "changed":
            rank = {
                "card_title": 0,
                "card": 0,
                "card_list": 1,
                "card_column": 1,
                "card_move": 1,
                "description": 2,
                "card_labels": 3,
                "comments": 10,
                "checklist": 11,
            }.get(ent, 50)
            return (rank, ent)
        if sec == "moved":
            return (0 if ent in {"card_move", "card_column"} else 5, ent)
        return (0, ent)

    @staticmethod
    def _header_title_from_card_bucket(bucket: list[ReportEvent]) -> str:
        """Имя в шапке блока: после переименования — новое имя из строки «… → …», иначе из событий."""
        for ev in bucket:
            for ln in ev.lines:
                s = str(ln or "").strip()
                if s.startswith("📋 КАРТОЧКА:") and "→" in s:
                    tail = s.split("→", 1)[-1].strip()
                    if tail.startswith("«") and tail.endswith("»"):
                        inner = tail[1:-1].strip()
                        if inner:
                            return inner
                    t = tail.strip(" «»")
                    if t:
                        return t
        for ev in bucket:
            if ev.card_title and str(ev.card_title).strip():
                return str(ev.card_title).strip()
        return "Без названия"

    @staticmethod
    def _inner_card_title_line_redundant(header_title: str, line: str) -> bool:
        """Скрыть только дубль «📋 КАРТОЧКА: то же имя», не трогать строки с «→»."""
        s = str(line or "").strip()
        if not s.startswith("📋 КАРТОЧКА:") or "→" in s:
            return False

        def _plain(t: str) -> str:
            u = t.strip()
            if u.startswith("«") and u.endswith("»"):
                return u[1:-1].strip()
            return u

        rest = s.split(":", 1)[1].strip() if ":" in s else ""
        return _plain(rest) == _plain(header_title)

    @staticmethod
    def _card_key_for_event(event: ReportEvent) -> str:
        if event.card_id:
            return f"id:{event.card_id}"
        if event.card_title:
            return f"title:{event.card_title}"
        return "card:unknown"

    def _filtered_events_for_report(
        self,
        outcome: ActionOutcome,
        *,
        forced_card_title: str | None = None,
    ) -> list[ReportEvent]:
        events = list(outcome.report_events or [])
        if forced_card_title:
            filtered: list[ReportEvent] = []
            for ev in events:
                if ev.scope == "board":
                    filtered.append(ev)
                    continue
                title = str(ev.card_title or "").strip()
                if title == str(forced_card_title).strip():
                    filtered.append(ev)
            if filtered:
                return filtered
        return events

    @staticmethod
    def _merge_checklist_completions(bucket: list[ReportEvent]) -> list[ReportEvent]:
        """
        Задумка: если в одном запуске создали чек-лист и сразу отметили в нём пункты,
        не дублировать один и тот же чек-лист в «добавлено» и отдельно в «изменено» —
        показываем один блок «добавлено» с уже проставленными ✅.

        Если галочки относятся к другому чек-листу (другое имя в строке «🗂️ ЧЕК-ЛИСТ: …»),
        или среди отмеченных есть пункты, которых нет в только что добавленном списке,
        это разные объекты / неполное совпадение — события «изменено» не сливаем и не скрываем.
        """
        from dataclasses import replace as dc_replace

        def _checklist_title_from_lines(lines: list[str]) -> str | None:
            for raw in lines:
                s = str(raw or "").strip()
                if s.startswith("🗂️ ЧЕК-ЛИСТ:"):
                    return s.split(":", 1)[1].strip() or None
            return None

        def _completed_item_names(lines: list[str]) -> set[str]:
            out: set[str] = set()
            for raw in lines:
                s = str(raw or "").strip()
                if s.startswith("- ✅ "):
                    out.add(s[len("- ✅ "):].strip())
                elif s.startswith("✅ "):
                    out.add(s[len("✅ "):].strip())
            return out

        def _item_names_in_checklist_block(lines: list[str]) -> set[str]:
            names: set[str] = set()
            for raw in lines:
                s = str(raw or "").strip()
                for prefix in ("- ☐ ", "- ✅ "):
                    if s.startswith(prefix):
                        names.add(s[len(prefix):].strip())
            return names

        added_evs = [ev for ev in bucket if ev.section == "added" and ev.entity == "checklist"]
        if not added_evs:
            return bucket

        added_by_key: dict[str, ReportEvent] = {}
        for ev in added_evs:
            title = _checklist_title_from_lines(ev.lines)
            if not title:
                continue
            key = normalize_name(title)
            if key and key not in added_by_key:
                added_by_key[key] = ev

        if not added_by_key:
            return bucket

        changed_evs = [ev for ev in bucket if ev.section == "changed" and ev.entity == "checklist"]
        if not changed_evs:
            return bucket

        # Имена пунктов, которые можно «вплавить» в добавленный блок: только из changed,
        # у которых то же имя чек-листа (после normalize_name), и каждый такой пункт
        # есть среди строк добавленного блока; иначе changed оставляем целиком.
        items_to_merge: dict[str, set[str]] = {}
        drop_ids: set[int] = set()
        for ch in changed_evs:
            ch_title = _checklist_title_from_lines(ch.lines)
            if not ch_title:
                continue
            ck = normalize_name(ch_title)
            target_added = added_by_key.get(ck)
            if not target_added:
                continue
            completed = _completed_item_names(ch.lines)
            if not completed:
                continue
            allowed = _item_names_in_checklist_block(target_added.lines)
            if not completed <= allowed:
                continue
            items_to_merge.setdefault(ck, set()).update(completed)
            drop_ids.add(id(ch))

        if not drop_ids:
            return bucket

        result: list[ReportEvent] = []
        for ev in bucket:
            if id(ev) in drop_ids:
                continue
            if ev.section == "added" and ev.entity == "checklist":
                title = _checklist_title_from_lines(ev.lines)
                key = normalize_name(title or "")
                extra = items_to_merge.get(key) or set()
                if extra:
                    new_lines: list[str] = []
                    for line in ev.lines:
                        if line.startswith("- ☐ "):
                            item_name = line[len("- ☐ "):].strip()
                            new_lines.append(
                                f"- ✅ {item_name}" if item_name in extra else line
                            )
                        else:
                            new_lines.append(line)
                    result.append(dc_replace(ev, lines=new_lines))
                    continue
            result.append(ev)
        return result

    def _render_events_hierarchical(
        self,
        events: list[ReportEvent],
        *,
        topic_notes: dict[str, list[str]] | None = None,
    ) -> list[str]:
        out: list[str] = ["✅ Сделано:"]
        if not events:
            out.append("  Изменений нет.")
            return out

        notes_by_card = topic_notes or {}
        sections = self._section_order()

        board_events = [ev for ev in events if ev.scope == "board"]
        all_card_events = [ev for ev in events if ev.scope == "card"]

        # Group ALL card events by card key, preserving first-appearance order
        card_order: list[str] = []
        by_card: dict[str, list[ReportEvent]] = {}
        for ev in all_card_events:
            key = self._card_key_for_event(ev)
            if key not in by_card:
                by_card[key] = []
                card_order.append(key)
            by_card[key].append(ev)

        # Determine the "primary" section for each card (what kind of change defines this card)
        def _primary_section(key: str) -> str:
            bucket = by_card[key]
            if any(ev.section == "created" and ev.entity == "card" for ev in bucket):
                return "created"
            if any(ev.section == "removed" and ev.entity == "card" for ev in bucket):
                return "removed"
            if any(ev.section == "moved" and ev.entity == "card_move" for ev in bucket):
                return "moved"
            for sec in sections:
                if any(ev.section == sec for ev in bucket):
                    return sec
            return bucket[0].section

        card_primary = {k: _primary_section(k) for k in card_order}
        noted_cards: set[str] = set()

        for section in sections:
            board_sec = sorted(
                [ev for ev in board_events if ev.section == section],
                key=lambda e: self._board_entity_rank(e.entity),
            )
            cards_in_sec = [k for k in card_order if card_primary[k] == section]

            if not board_sec and not cards_in_sec:
                continue

            # Заголовок секции до строк доски; для одних только карточек — сначала карточка, потом один
            # заголовок секции (➕ Добавлено и т.д.), без дубля «секция → карточка → та же секция».
            only_cards_in_section = bool(cards_in_sec) and not board_sec
            if not only_cards_in_section:
                out.append(f"  {self._report_section_title(section)}")

            # Board events first
            for ev in board_sec:
                prefix = "❌ " if not ev.success else ""
                for line in ev.lines:
                    out.append(f"    {prefix}{line}")
                if ev.error and not ev.success and ev.error not in " ".join(ev.lines):
                    out.append(f"    Причина: {ev.error}")

            if board_sec and cards_in_sec:
                out.append("")

            # Card blocks — one complete block per card (все события карточки выводятся, без skip_entities)
            for cidx, card_key in enumerate(cards_in_sec):
                if cidx > 0:
                    out.append("")
                bucket = self._merge_checklist_completions(by_card[card_key])
                title = self._header_title_from_card_bucket(bucket)

                # Card header
                if section == "created":
                    out.append(f"    📋 НОВАЯ КАРТОЧКА: {title}")
                elif section == "removed":
                    out.append(f"    📋 КАРТОЧКА: {title} (удалена)")
                else:
                    out.append(f"    📋 КАРТОЧКА: {title}")

                # События основной секции карточки (та же, что снаружи для этого блока) — заголовок сразу под карточкой
                primary_evs = sorted(
                    [ev for ev in bucket if ev.section == section],
                    key=self._card_event_sort_key,
                )
                if primary_evs:
                    out.append(f"    {self._report_section_title(section)}")
                    for ev in primary_evs:
                        prefix = "❌ " if not ev.success else ""
                        for line in ev.lines:
                            if self._inner_card_title_line_redundant(title, line):
                                continue
                            out.append(f"      {prefix}{line}")
                        if ev.error and not ev.success and ev.error not in " ".join(ev.lines):
                            out.append(f"      Причина: {ev.error}")

                # Остальные подсекции внутри карточки
                for sub_section in sections:
                    if sub_section == section:
                        continue
                    sub_evs = sorted(
                        [ev for ev in bucket if ev.section == sub_section],
                        key=self._card_event_sort_key,
                    )
                    if not sub_evs:
                        continue
                    out.append(f"    {self._report_section_title(sub_section)}")
                    for ev in sub_evs:
                        prefix = "❌ " if not ev.success else ""
                        for line in ev.lines:
                            if self._inner_card_title_line_redundant(title, line):
                                continue
                            out.append(f"      {prefix}{line}")
                        if ev.error and not ev.success and ev.error not in " ".join(ev.lines):
                            out.append(f"      Причина: {ev.error}")

                # Topic notes at the very end of this card's block
                if card_key not in noted_cards:
                    for note in notes_by_card.get(card_key, []):
                        out.append(f"    {note}")
                    noted_cards.add(card_key)

            while out and out[-1] == "":
                out.pop()

        return out

    @staticmethod
    def _sort_created_rows(rows: list[str]) -> list[str]:
        """Лейбл доски → колонка доски → карточка → прочее внутри «Создано»."""

        def key(line: str) -> tuple[int, str]:
            low = line.lower()
            if "лейблы доски" in low and "уже есть" not in low and "→" not in line:
                return (0, line)
            if "добавлена колонка на доске" in low:
                return (1, line)
            if line.startswith("📁 КОЛОНКА:") and "уже есть" not in low and "→" not in line:
                return (2, line)
            if "создана карточка" in low:
                return (3, line)
            return (4, line)

        return sorted(rows, key=key)

    @staticmethod
    def _report_line_starts_new_section(cleaned: str) -> bool:
        """Начало нового логического блока (конец тела описания/комментария/чек-листа)."""
        if cleaned.startswith(
            (
                "📝 Описание:",
                "💬 КОММЕНТАРИИ:",
                "🗂️ ЧЕК-ЛИСТ:",
                "🏷️ ЛЕЙБЛЫ ДОСКИ",
                "🏷️ Лейблы:",
                "📁 КОЛОНКА:",
                "📁 (Перемещена",
                "📂 В Столбце:",
                "📋 КАРТОЧКА:",
                "Изменённый список лейблов:",
                "Добавлена колонка",
            )
        ):
            return True
        low = cleaned.lower()
        if cleaned.startswith("Создана карточка") or cleaned.startswith("Переименована"):
            return True
        if cleaned.startswith("🏷️ ") and "лейблы доски" in low:
            return True
        return False

    def _classify_change_rows(self, rows: list[str]) -> dict[str, list[str]]:
        sections: dict[str, list[str]] = {
            "added": [],
            "removed": [],
            "created": [],
            "moved": [],
            "renamed": [],
            "changed": [],
            "other": [],
        }
        flat = self._flatten_executor_report_body([str(r or "") for r in rows])
        ctx: str | None = None  # "desc" | "comments" | "checklist_body" | "checklist_rename_or_del"

        def _flush_ctx(line: str) -> None:
            nonlocal ctx
            if ctx and self._report_line_starts_new_section(line):
                ctx = None

        for cleaned in flat:
            if not cleaned:
                continue
            lower = cleaned.lower()
            _flush_ctx(cleaned)

            if ctx == "desc":
                sections["changed"].append(cleaned)
                continue
            if ctx == "comments":
                sections["changed"].append(cleaned)
                continue
            if ctx == "checklist_body":
                if cleaned.startswith("  -") or cleaned.lstrip().startswith("-"):
                    if "(удалён)" in lower or "(удален)" in lower:
                        sections["removed"].append(cleaned)
                    elif "✅" in cleaned:
                        sections["changed"].append(cleaned)
                    else:
                        sections["added"].append(cleaned)
                    continue
                ctx = None

            if cleaned.startswith("Изменённый список лейблов:"):
                sections["changed"].append(cleaned)
                continue
            if "карточка «" in lower and "обновлен" in lower:
                continue

            if "→" in cleaned:
                if cleaned.startswith("📋 КАРТОЧКА:"):
                    sections["changed"].append(cleaned)
                    continue
                if cleaned.startswith("🏷️ Лейблы:") and "лейблы доски" not in lower:
                    sections["changed"].append(cleaned)
                    continue
                if cleaned.startswith("💬") or "комментарии" in lower:
                    sections["changed"].append(cleaned)
                    continue
                if "🗂️ чек-лист" in lower:
                    sections["renamed"].append(cleaned)
                    continue
                if "лейблы доски" in lower:
                    sections["renamed"].append(cleaned)
                    continue
                if cleaned.startswith("📁 КОЛОНКА:"):
                    sections["renamed"].append(cleaned)
                    continue
                if "переименована карточка" in lower:
                    sections["renamed"].append(cleaned)
                    continue
                if cleaned.lstrip().startswith(("-", "•", "·")):
                    sections["changed"].append(cleaned)
                    continue
                sections["renamed"].append(cleaned)
                continue

            if cleaned.startswith("Добавлена колонка на доске"):
                sections["created"].append(cleaned)
                continue

            if cleaned.startswith("📁 (Перемещена"):
                sections["changed"].append(cleaned)
                continue

            if cleaned.startswith("📁 КОЛОНКА:") and "→" not in cleaned:
                rest = cleaned[len("📁 КОЛОНКА:") :].strip()
                if re.fullmatch(r"«[^»]+»\.?", rest) and "уже есть" not in lower:
                    sections["removed"].append(cleaned)
                    continue
                if re.fullmatch(r"«[^»]+»\.?", rest) or "уже есть" in lower:
                    sections["other"].append(cleaned)
                    continue
                sections["created"].append(cleaned)
                continue
            if cleaned.startswith("📂 В Столбце:"):
                sections["created"].append(cleaned)
                continue

            if cleaned.startswith("🏷️ ЛЕЙБЛЫ ДОСКИ"):
                if "удалён" in lower or "удален" in lower:
                    sections["removed"].append(cleaned)
                elif "уже есть" in lower:
                    sections["other"].append(cleaned)
                else:
                    sections["created"].append(cleaned)
                continue

            if cleaned.startswith("📝 Описание:"):
                sections["changed"].append(cleaned)
                ctx = "desc"
                continue

            if cleaned.startswith("💬 КОММЕНТАРИИ:"):
                sections["changed"].append(cleaned)
                ctx = "comments"
                continue

            if cleaned.startswith("🗂️ ЧЕК-ЛИСТ:"):
                if "удалён" in lower or "удален" in lower:
                    sections["removed"].append(cleaned)
                elif "→" in cleaned:
                    sections["renamed"].append(cleaned)
                else:
                    sections["added"].append(cleaned)
                    ctx = "checklist_body"
                continue

            if cleaned.startswith("🏷️ Лейблы:") and "лейблы доски" not in lower:
                sections["added"].append(cleaned)
                continue

            if any(x in lower for x in ("создан", "добавлен новый лейбл", "добавлен новый список")):
                sections["created"].append(cleaned)
            elif "перемещ" in lower:
                sections["moved"].append(cleaned)
            elif any(x in lower for x in ("переимен", "новое название")):
                sections["renamed"].append(cleaned)
            elif any(x in lower for x in ("удален", "удалён", "снята", "не нашёл")):
                sections["removed"].append(cleaned)
            elif any(
                x in lower
                for x in ("добавлен", "добавлено", "назначены лейблы", "лейблы:", "чек-лист", "пункт отмечен")
            ):
                sections["added"].append(cleaned)
            else:
                sections["other"].append(cleaned)
        return sections

    def _emit_executor_report_sections(
        self,
        lines: list[str],
        sections: dict[str, list[str]],
        *,
        indent: str,
        with_other_dash: bool = True,
    ) -> None:
        """Порядок: Создано → Добавлено → Удалено → Переименовано → Изменено → Перемещено → прочее."""
        child = f"{indent}  "
        created_sorted = self._sort_created_rows([x for x in sections["created"] if self._format_change_row(x)])
        if created_sorted:
            lines.append(f"{indent}🆕 Создано:")
            for x in created_sorted:
                fmt = self._format_change_row(x)
                if fmt:
                    for part in fmt.splitlines():
                        st = part.strip()
                        if st:
                            lines.append(f"{child}{st}")

        def _emit_block(title: str, key: str) -> None:
            vals = [self._format_change_row(x) for x in sections[key] if self._format_change_row(x)]
            if not vals:
                return
            lines.append(f"{indent}{title}")
            for x in vals:
                for part in x.splitlines():
                    st = part.strip()
                    if st:
                        lines.append(f"{child}{st}")

        _emit_block("➕ Добавлено:", "added")
        _emit_block("➖ Удалено:", "removed")
        _emit_block("✏️ Переименовано:", "renamed")
        _emit_block("📝 Изменено:", "changed")
        _emit_block("🧭 Перемещено:", "moved")

        for row in sections["other"]:
            formatted = self._format_change_row(row)
            if not formatted:
                continue
            for part in formatted.splitlines():
                st = part.strip()
                if not st:
                    continue
                if with_other_dash:
                    lines.append(f"{indent}— {st}")
                else:
                    lines.append(f"{indent}{st}")

    def _format_change_row(self, row: str) -> str:
        cleaned = str(row or "").strip()
        if not cleaned:
            return ""
        lower = cleaned.lower()
        if cleaned.startswith(("🏷️", "📝", "💬", "🗂️", "📂", "📁", "📋", "➕", "➖", "🧭", "✏️", "🆕")):
            return cleaned
        if "лейбл" in lower:
            return f"🏷️ {cleaned}"
        if "комментар" in lower:
            return f"💬 {cleaned}"
        if "чек-лист" in lower or "пункт" in lower:
            return f"🗂️ {cleaned}"
        if "описан" in lower:
            return f"📝 {cleaned}"
        if "колонк" in lower or "столб" in lower or "перемещ" in lower:
            return f"🧭 {cleaned}"
        if "переимен" in lower or "новое название" in lower:
            return f"✏️ {cleaned}"
        if "создан" in lower:
            if cleaned.startswith("🆕") or cleaned.lower().startswith("создана карточка"):
                return cleaned
            return f"🆕 {cleaned}"
        if "удален" in lower or "удалён" in lower or "снята" in lower:
            return f"➖ {cleaned}"
        if "добавлен" in lower or "добавлено" in lower:
            return f"➕ {cleaned}"
        return cleaned

    def _notify_suffix(self, outcome: ActionOutcome, notify_status: str) -> str:
        if outcome.action == "create_card":
            if notify_status in {"no_topic", "send_failed"}:
                return "Не удалось отправить сообщение в тему. Проверьте, что бот админ и в группе включены Темы."
            if notify_status == "no_targets":
                return "Карточки созданы, но не удалось определить их список для отправки в темы. Повторите запрос или проверьте логи."
        if outcome.action == "update_card" and notify_status == "topic_rename_failed":
            return (
                "Название карточки обновлено, но тему переименовать не удалось. "
                "Проверьте, что у бота есть право управлять Темами (Manage Topics)."
            )
        return ""

    def _topic_links_for_outcome(self, state: dict[str, Any], outcome: ActionOutcome) -> list[str]:
        if outcome.scope != "card":
            return []
        links: list[str] = []
        for card_id, _ in outcome.affected_cards:
            routing = get_card_topic_routing(state, card_id)
            if routing:
                links.append(routing.topic_url)
        return links

    @staticmethod
    def _flatten_executor_report_body(body: list[str]) -> list[str]:
        out: list[str] = []
        for raw in body:
            for line in str(raw).splitlines():
                s = line.strip()
                if s:
                    out.append(s)
        return out

    @staticmethod
    def _split_board_card_chunks_and_tail(flat: list[str]) -> tuple[list[str], list[list[str]], list[str]]:
        """Доска до первой «Создана карточка», затем блоки по одной карточке, затем хвост (update_card и т.д.)."""
        board: list[str] = []
        i = 0
        while i < len(flat) and not flat[i].startswith("Создана карточка"):
            board.append(flat[i])
            i += 1
        card_chunks: list[list[str]] = []
        while i < len(flat):
            if flat[i].startswith("Создана карточка"):
                chunk: list[str] = []
                while i < len(flat):
                    if flat[i].startswith("Создана карточка") and chunk:
                        break
                    chunk.append(flat[i])
                    i += 1
                card_chunks.append(chunk)
                continue
            break
        tail = flat[i:]
        return board, card_chunks, tail

    def _try_restructure_multi_card_report(
        self,
        *,
        outcome: ActionOutcome,
        body: list[str],
        extra_rows: list[str],
        targets: list[tuple[str, str | None]],
        topic_links: list[str],
    ) -> list[str] | None:
        """
        Читабельный отчёт для multi_action с несколькими карточками: доска (секции),
        затем по каждой карточке те же разделы «Создано / Добавлено / …», затем notify и тема.
        """
        if str(outcome.action or "") != "multi_action" or len(targets) < 2:
            return None
        flat = self._flatten_executor_report_body(body)
        if not any(s.startswith("Создана карточка") for s in flat):
            return None
        board, card_chunks, tail = self._split_board_card_chunks_and_tail(flat)
        label_lines = [ln for ln in tail if ln.startswith("Изменённый список лейблов:")]
        tail_rest = [ln for ln in tail if ln not in label_lines]

        out: list[str] = []
        if board:
            self._emit_executor_report_sections(
                out, self._classify_change_rows(board), indent="    ", with_other_dash=True
            )
        if board and card_chunks:
            out.append("")

        n_cards = len(targets)
        for idx in range(n_cards):
            if idx > 0:
                out.append("")
            chunk = card_chunks[idx] if idx < len(card_chunks) else []
            ttl = str(targets[idx][1] or "").strip() or "Без названия"
            rows_for_card: list[str] = list(chunk)
            if idx < len(label_lines):
                rows_for_card.append(label_lines[idx])
            sec = self._classify_change_rows(rows_for_card)
            if not chunk:
                out.append(f"    📋 КАРТОЧКА: {ttl}")
            self._emit_executor_report_sections(
                out, sec, indent="      ", with_other_dash=True
            )
            if idx < len(extra_rows):
                for part in str(extra_rows[idx]).splitlines():
                    st = part.strip()
                    if st:
                        fmt = self._format_change_row(st) or st
                        for ln in fmt.splitlines():
                            s2 = ln.strip()
                            if s2:
                                out.append(f"      {s2}")
            if idx < len(topic_links):
                out.append(f"      Тема: {topic_links[idx]}")

        if tail_rest:
            out.append("")
            self._emit_executor_report_sections(
                out, self._classify_change_rows(tail_rest), indent="    ", with_other_dash=True
            )
        return out

    def _build_executor_report(
        self,
        state: dict[str, Any],
        outcome: ActionOutcome,
        notify_status: str,
        topic_notes: dict[str, list[str]] | None = None,
        include_links: bool = True,
        forced_card_title: str | None = None,
    ) -> str:
        events = self._filtered_events_for_report(outcome, forced_card_title=forced_card_title)
        lines = self._render_events_hierarchical(events, topic_notes=topic_notes if include_links else None)
        suffix = self._notify_suffix(outcome, notify_status).strip()
        if suffix:
            lines.extend(["", suffix])

        links = self._topic_links_for_outcome(state, outcome) if include_links and not topic_notes else []
        if links:
            lines.append("")
            if len(links) == 1:
                lines.append(f"Тема карточки: {links[0]}")
            else:
                lines.append("Темы карточек:")
                for idx, url in enumerate(links, start=1):
                    lines.append(f"{idx}. {url}")
        return "\n".join(lines)

    async def _process_show_card_action(
        self,
        *,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        command: ParsedCommand,
    ) -> bool:
        mode = self._get_llm_mode(update, state)
        pl = self._planka_for_state(state)
        target_card_id: str | None = None
        requested_title = str(command.card_title or "").strip()

        if mode == "card_context":
            current_card_id = str(state.get("current_card_id") or state.get("last_card_id") or "")
            target_card_id = current_card_id or None
        else:
            if requested_title:
                found = await pl.find_card_by_title(requested_title)
                if not found or not found.get("id"):
                    await update.message.reply_text(
                        f"Карточка «{requested_title}» не найдена. Уточните название.",
                        reply_markup=self._reply_markup_for_chat(update, state),
                    )
                    return True
                target_card_id = str(found["id"])
                state["last_card_id"] = target_card_id
                state["last_card_title"] = str(found.get("name") or requested_title)
            else:
                await update.message.reply_text(
                    "Уточните, какую карточку показать.",
                    reply_markup=self._reply_markup_for_chat(update, state),
                )
                return True

        if not target_card_id:
            await update.message.reply_text(
                "Не удалось определить карточку для показа.",
                reply_markup=self._reply_markup_for_chat(update, state),
            )
            return True

        card_text = await self._build_card_snapshot_text(target_card_id, state)
        if self._is_in_saved_card_topic(update, state):
            await self._reply_text_chunked(
                update,
                context,
                card_text,
                reply_markup=ReplyKeyboardRemove(),
                reply_to_message=update.message,
            )
        else:
            await self._reply_text_chunked(
                update,
                context,
                card_text,
                reply_markup=self._card_view_button(target_card_id),
                reply_to_message=update.message,
            )
        return True

    async def _notify_card_topic(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        outcome: ActionOutcome,
        *,
        topic_report_override: str | None = None,
    ) -> tuple[str, dict[str, list[str]], list[tuple[int, int, str]]]:
        """Возвращает также список (group_id, topic_id, текст) для записи в историю темы как assistant."""
        if outcome.scope == "board":
            return "skip", {}, []
        if not outcome.success:
            return "skip", {}, []
        targets = list(outcome.affected_cards)
        if not targets:
            return "no_targets", {}, []

        chat_id = update.effective_chat.id if update.effective_chat else None
        status = "sent"
        notes_by_card: dict[str, list[str]] = {}
        topic_history_entries: list[tuple[int, int, str]] = []
        for card_id, maybe_title in targets:
            card_title = maybe_title or state.get("last_card_title") or f"Карточка {card_id}"
            card_key = f"id:{card_id}"
            notes_by_card.setdefault(card_key, [])
            routing = await ensure_card_topic_routing(
                bot=context.bot,
                state=state,
                card_id=card_id,
                card_title=str(card_title),
                source_chat_id=chat_id,
            )
            if not routing:
                if not get_last_used_group_id(state):
                    status = "no_group"
                    notes_by_card[card_key].append("❌ Тема карточки: рабочая группа не подключена.")
                else:
                    status = "no_topic"
                    notes_by_card[card_key].append(
                        f"❌ Тема карточки «{card_title}»: не удалось создать или получить."
                    )
                continue

            if outcome.action == "update_card" and outcome.sync_topic_title and outcome.card_title:
                renamed = await sync_topic_title_with_card(
                    bot=context.bot,
                    state=state,
                    card_id=card_id,
                    routing=routing,
                    card_title=outcome.card_title,
                )
                if not renamed:
                    status = "topic_rename_failed"
                    notes_by_card[card_key].append("❌ Тема карточки: не удалось синхронизировать название темы.")

            if self._effective_message_matches_forum_topic(
                update, group_id=int(routing.group_id), topic_id=int(routing.topic_id)
            ):
                if outcome.action == "delete_card":
                    await close_card_topic(context.bot, routing)
                    delete_card_topic_routing(state, card_id)
                continue

            if topic_report_override and str(topic_report_override).strip():
                topic_text = str(topic_report_override).strip()
            else:
                topic_text = self._topic_report_text(outcome, card_title)
            sent = await send_to_card_topic(
                context.bot,
                routing,
                topic_text,
                reply_markup=self._card_view_button(str(card_id)),
            )
            if sent:
                topic_history_entries.append((int(routing.group_id), int(routing.topic_id), topic_text))
            if not sent:
                status = "send_failed"
                notes_by_card[card_key].append(
                    f"❌ Тема карточки: не удалось отправить отчет ({routing.topic_url})."
                )
                continue
            notes_by_card[card_key].append("📨 Отчет отправлен в тему карточки.")
            notes_by_card[card_key].append(f"Тема: {routing.topic_url}")

            if outcome.action == "delete_card":
                await close_card_topic(context.bot, routing)
                delete_card_topic_routing(state, card_id)

        return status, notes_by_card, topic_history_entries

    async def handle_show_cards(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await query.answer("Доступ запрещен", show_alert=True)
            return
        await query.answer()
        raw = (query.data or "").strip()
        memory = self._ensure_memory(user_id)
        state = self._state_store.get(user_id)
        await self._remember_forum_group_by_chat_id(
            context,
            state,
            update.effective_chat.id if update.effective_chat else None,
            user_id,
        )
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        pl = self._planka_for_state(state)

        list_id: str | None = None
        if raw.startswith(CALLBACK_NAV_LIST_PREFIX):
            idx_s = raw[len(CALLBACK_NAV_LIST_PREFIX) :]
            try:
                idx = int(idx_s)
            except ValueError:
                await query.answer("Неверные данные кнопки.", show_alert=True)
                return
            nav_ids = state.get(STATE_NAV_BOARD_LIST_IDS)
            if not isinstance(nav_ids, list) or not (0 <= idx < len(nav_ids)):
                await query.answer(
                    "Список устарел. Нажмите «📋 Выбрать карточку» снова.",
                    show_alert=True,
                )
                return
            list_id = str(nav_ids[idx])
        elif raw.startswith(LEGACY_NAV_LIST_PREFIX):
            list_id = raw[len(LEGACY_NAV_LIST_PREFIX) :]
        else:
            logger.warning("Unexpected list navigation callback: %s", raw)
            return

        self._state_store.set(user_id, state)
        board = await pl.get_board_context()
        bincl = board.get("included", {}) or {}
        board_lists = bincl.get("lists", []) if isinstance(bincl.get("lists", []), list) else []
        list_name = resolve_list_display_name_from_board_lists(board_lists, list_id) or "Без названия"
        cards = await pl.get_cards_for_list(list_id)
        cards_cache = memory.get("cards_cache", {})
        for card in cards:
            cid = card.get("id")
            name = card.get("name")
            if cid and name:
                cards_cache[str(cid)] = str(name)
        memory["cards_cache"] = cards_cache

        reply_msg = query.message
        if not cards:
            await self._reply_text_chunked(
                update,
                context,
                f"📁 {list_name}:\n(карточек нет)",
                reply_markup=self._reply_markup_for_chat(update, state),
                reply_to_message=reply_msg,
            )
            return
        pick_ids: list[str] = []
        keyboard = []
        pick_idx = 0
        for card in cards:
            cid = card.get("id")
            name = card.get("name")
            if cid and name:
                pick_ids.append(str(cid))
                keyboard.append(
                    [InlineKeyboardButton(str(name), callback_data=f"{CALLBACK_PICK_CARD_PREFIX}{pick_idx}")]
                )
                pick_idx += 1
        state[STATE_NAV_CARD_OPEN_IDS] = pick_ids
        self._state_store.set(user_id, state)
        await self._reply_text_chunked(
            update,
            context,
            f"📁 {list_name}:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            reply_to_message=reply_msg,
        )

    async def handle_open_card(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await query.answer("Доступ запрещен", show_alert=True)
            return
        await query.answer()
        raw = (query.data or "").strip()
        self._ensure_memory(user_id)
        state = self._state_store.get(user_id)
        card_id: str | None = None
        if raw.startswith(CALLBACK_PICK_CARD_PREFIX):
            idx_s = raw[len(CALLBACK_PICK_CARD_PREFIX) :]
            try:
                idx = int(idx_s)
            except ValueError:
                await query.answer("Неверные данные кнопки.", show_alert=True)
                return
            open_ids = state.get(STATE_NAV_CARD_OPEN_IDS)
            if not isinstance(open_ids, list) or not (0 <= idx < len(open_ids)):
                await query.answer(
                    "Список карточек устарел. Снова выберите колонку кнопкой «📋 Выбрать карточку».",
                    show_alert=True,
                )
                return
            card_id = str(open_ids[idx])
        elif raw.startswith(LEGACY_OPEN_CARD_PREFIX):
            card_id = raw[len(LEGACY_OPEN_CARD_PREFIX) :]
        else:
            logger.warning("Unexpected open card callback: %s", raw)
            return
        await self._remember_forum_group_by_chat_id(
            context,
            state,
            update.effective_chat.id if update.effective_chat else None,
            user_id,
        )
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        pl = self._planka_for_state(state)
        card_resp = await pl.get_card(card_id)
        card = card_resp.get("item", {})
        included_card = card_resp.get("included", {}) or {}
        task_lists_raw = included_card.get("taskLists", [])
        tasks_raw = included_card.get("tasks", [])
        task_lists = task_lists_raw if isinstance(task_lists_raw, list) else []
        tasks = tasks_raw if isinstance(tasks_raw, list) else []
        if not task_lists:
            task_lists = await pl.get_task_lists_for_card(str(card_id))
        if not tasks:
            tasks = await pl.get_card_tasks(str(card_id))
        actions = await pl.get_card_actions(card_id)
        comments = [a for a in actions if a.get("type") == "commentCard"]
        comments = comments[-3:]

        current_list_id = card.get("listId")
        state["current_card_id"] = card_id
        state["current_list_id"] = current_list_id
        state["last_card_id"] = card_id
        state["last_card_title"] = card.get("name")
        history = state.get("dialog_history", {})
        history.setdefault(card_id, [])
        state["dialog_history"] = history
        self._state_store.set(user_id, state)

        board = await pl.get_board_context()
        bincl = board.get("included", {})
        blists = bincl.get("lists", []) if isinstance(bincl.get("lists", []), list) else []
        blabels = bincl.get("labels", []) if isinstance(bincl.get("labels", []), list) else []
        bcard_labels = bincl.get("cardLabels", []) if isinstance(bincl.get("cardLabels", []), list) else []
        labels_by_id: dict[str, str] = {}
        for label in blabels:
            lid = label.get("id")
            name = label.get("name")
            if lid and name:
                cslug = str(label.get("color") or "").strip()
                labels_by_id[str(lid)] = format_label_with_color_slug(str(name), cslug or None)
        card_label_names: list[str] = []
        for pair in bcard_labels:
            if str(pair.get("cardId") or "") != str(card_id):
                continue
            ln = labels_by_id.get(str(pair.get("labelId") or ""))
            if ln:
                card_label_names.append(ln)

        list_name = resolve_list_display_name_from_board_lists(blists, current_list_id)
        title = card.get("name") or "Без названия"
        comment_rows: list[str] = []
        for comment in comments:
            text = str((comment.get("data") or {}).get("text") or "").strip()
            if text:
                comment_rows.append(" ".join(text.split()))
        body = render_single_card_in_column(
            list_name=list_name,
            card=card if isinstance(card, dict) else {},
            card_label_names=card_label_names,
            task_lists=task_lists,
            tasks=tasks,
            comments_rows=comment_rows,
        )
        lines = [body]
        topic_info = await ensure_card_topic_routing(
            bot=context.bot,
            state=state,
            card_id=card_id,
            card_title=str(title),
            source_chat_id=update.effective_chat.id if update.effective_chat else None,
        )
        self._state_store.set(user_id, state)
        if topic_info:
            lines.append("——")
            lines.append(f'<a href="{topic_info.topic_url}">Перейти в работу в контексте этой карты</a>')
        else:
            lines.append("Карточка открыта. Пишите что нужно сделать.")
        full_text = "\n".join(lines)
        use_html = len(full_text) <= TELEGRAM_MAX_MESSAGE_LENGTH
        if not use_html and topic_info:
            lines_plain = list(lines[:-1])
            lines_plain.append(f"Перейти в работу: {topic_info.topic_url}")
            full_text = "\n".join(lines_plain)
        await self._reply_text_chunked(
            update,
            context,
            full_text,
            reply_markup=self._reply_markup_for_chat(update, state),
            parse_mode="HTML" if use_html else None,
            disable_web_page_preview=True if use_html else None,
            reply_to_message=query.message,
        )
        history_col = list_name or "Без названия"
        self._append_dm_preview_view_history(
            update,
            state,
            f"просматриваю карточку «{title}» в колонке «{history_col}».",
        )

    async def handle_show_card_snapshot(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await query.answer("Доступ запрещен", show_alert=True)
            return
        await query.answer()
        card_id = query.data.split(":", 1)[1]
        state = self._state_store.get(user_id)
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        try:
            card_text = await self._build_card_snapshot_text(card_id, state)
        except Exception:
            logger.exception("Failed to render card snapshot")
            await query.message.reply_text("Не удалось показать карточку. Попробуйте еще раз.")
            return
        await self._reply_text_chunked(
            update,
            context,
            card_text,
            reply_markup=self._card_view_button(card_id),
            reply_to_message=query.message,
        )
        pl = self._planka_for_state(state)
        try:
            snap_card = (await pl.get_card(card_id)).get("item") or {}
            lid = snap_card.get("listId")
            board = await pl.get_board_context()
            inc = board.get("included", {}) or {}
            board_lists = inc.get("lists", []) if isinstance(inc.get("lists", []), list) else []
            list_name = resolve_list_display_name_from_board_lists(board_lists, lid) or "Без названия"
            snap_title = str(snap_card.get("name") or "").strip() or "Без названия"
            self._append_dm_preview_view_history(
                update,
                state,
                f"просматриваю карточку «{snap_title}» в колонке «{list_name}».",
            )
        except Exception:
            logger.exception("Failed to resolve card title/list for view history")
        self._state_store.set(user_id, state)

    async def handle_confirm_create_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await query.answer("Доступ запрещен", show_alert=True)
            return
        await query.answer()
        state = self._state_store.get(user_id)
        await self._remember_forum_group_by_chat_id(
            context,
            state,
            update.effective_chat.id if update.effective_chat else None,
            user_id,
        )
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        pending = state.get("pending_create_list")
        if not pending:
            await query.message.reply_text(
                "Запрос не найден.", reply_markup=self._reply_markup_for_chat(update, state)
            )
            return
        list_name = pending.get("list_name")
        command = pending.get("command")
        if not list_name or not command:
            await query.message.reply_text(
                "Запрос поврежден.", reply_markup=self._reply_markup_for_chat(update, state)
            )
            return
        pl = self._planka_for_state(state)
        parsed = ParsedCommand.model_validate(command)
        parsed.column = str(list_name)

        board_snap_before_execute: str | None = None
        if self._settings.board_llm_diff_report_enabled and command_mutates_planka_board(parsed):
            board_snap_before_execute, _, _ = await self._build_general_snapshot(state)

        created = await pl.create_list(str(list_name))
        new_list_id = (created.get("item") or {}).get("id")
        if new_list_id:
            state["default_list_id"] = str(new_list_id)
        self._set_runtime_mode(state, self._get_llm_mode(update, state))
        outcome = await self._executor.execute(parsed, state)

        report_override_ok: str | None = None
        if board_snap_before_execute is not None:
            snap_after_ok, _, _ = await self._build_general_snapshot(state)
            override_ok, diff_err_ok = await self._try_board_diff_llm_report(
                snapshot_before=board_snap_before_execute,
                snapshot_after=snap_after_ok,
                outcome=outcome,
                pipeline_trace=None,
            )
            if diff_err_ok:
                await self._reply_text_chunked(
                    update,
                    context,
                    diff_err_ok,
                    reply_markup=self._reply_markup_for_chat(update, state),
                    reply_to_message=query.message,
                )
                state["pending_create_list"] = None
                self._state_store.set(user_id, state)
                await self._on_card_created(update, context, state, outcome)
                await self._notify_card_topic(update, context, state, outcome)
                self._state_store.set(user_id, state)
                return
            report_override_ok = override_ok

        await self._on_card_created(update, context, state, outcome)
        topic_ov = str(report_override_ok).strip() if report_override_ok else None
        notify_status, topic_notes, _topic_hist = await self._notify_card_topic(
            update,
            context,
            state,
            outcome,
            topic_report_override=topic_ov,
        )
        state["pending_create_list"] = None
        self._state_store.set(user_id, state)
        include_links = not self._is_in_saved_card_topic(update, state)
        if topic_ov:
            final_reply = self._compose_override_executor_reply(
                state=state,
                outcome=outcome,
                notify_status=notify_status,
                topic_notes=topic_notes,
                include_links=include_links,
                core_report=topic_ov,
            )
        else:
            final_reply = self._build_executor_report(
                state,
                outcome,
                notify_status,
                topic_notes=topic_notes,
                include_links=include_links,
            )
        reply_markup = self._executor_success_reply_markup(update, state, outcome)
        await self._reply_text_chunked(
            update,
            context,
            final_reply,
            reply_markup=reply_markup,
            reply_to_message=query.message,
        )

    async def handle_cancel_create_list(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await query.answer("Доступ запрещен", show_alert=True)
            return
        await query.answer()
        state = self._state_store.get(user_id)
        await self._remember_forum_group_by_chat_id(
            context,
            state,
            update.effective_chat.id if update.effective_chat else None,
            user_id,
        )
        state["pending_create_list"] = None
        self._state_store.set(user_id, state)
        await query.message.reply_text("Отменено.", reply_markup=self._reply_markup_for_chat(update, state))

    async def handle_confirm_action_yes(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await query.answer("Доступ запрещен", show_alert=True)
            return
        await query.answer()
        state = self._state_store.get(user_id)
        await self._remember_forum_group_by_chat_id(
            context,
            state,
            update.effective_chat.id if update.effective_chat else None,
            user_id,
        )
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        pending = state.get("pending_command")
        if not pending:
            state["awaiting_confirmation"] = False
            self._state_store.set(user_id, state)
            await query.message.reply_text(
                "Запрос на подтверждение не найден.",
                reply_markup=self._reply_markup_for_chat(update, state),
            )
            return

        board_snap_before_execute: str | None = None
        try:
            command = ParsedCommand.model_validate(pending)
            command = command.model_copy(update={"confirmed": True})
            self._set_runtime_mode(state, self._get_llm_mode(update, state))
            if self._settings.board_llm_diff_report_enabled and command_mutates_planka_board(command):
                board_snap_before_execute, _, _ = await self._build_general_snapshot(state)
            outcome = await self._executor.execute(command, state)
        except Exception:
            logger.exception("Executor failed from confirmation callback")
            state["awaiting_confirmation"] = False
            state["pending_command"] = None
            self._state_store.set(user_id, state)
            await query.message.reply_text(
                "Ошибка на этапе исполнения команды в Planka.",
                reply_markup=self._reply_markup_for_chat(update, state),
            )
            return

        state["awaiting_confirmation"] = False
        state["pending_command"] = None

        mode = self._get_llm_mode(update, state)
        source_chat_id = update.effective_chat.id if update.effective_chat else user_id
        source_is_dm = source_chat_id == user_id

        if not outcome.success:
            self._state_store.set(user_id, state)
            failed_reply: str
            if board_snap_before_execute is not None:
                snap_after, _, _ = await self._build_general_snapshot(state)
                override_fail, diff_err = await self._try_board_diff_llm_report(
                    snapshot_before=board_snap_before_execute,
                    snapshot_after=snap_after,
                    outcome=outcome,
                    pipeline_trace=None,
                )
                if diff_err:
                    await self._reply_text_chunked(
                        update,
                        context,
                        diff_err,
                        reply_markup=self._reply_markup_for_chat(update, state),
                        reply_to_message=query.message,
                    )
                    if mode in ("general", "card_context"):
                        self._append_history(state, update, source_is_dm, "user", "да")
                        self._append_history(state, update, source_is_dm, "assistant", diff_err)
                        self._state_store.set(user_id, state)
                    return
                failed_reply = override_fail or self._build_executor_report(
                    state,
                    outcome,
                    notify_status="skip",
                    topic_notes={},
                    include_links=False,
                )
            else:
                failed_reply = self._build_executor_report(
                    state,
                    outcome,
                    notify_status="skip",
                    topic_notes={},
                    include_links=False,
                )
            await self._reply_text_chunked(
                update,
                context,
                failed_reply,
                reply_markup=self._reply_markup_for_chat(update, state),
                reply_to_message=query.message,
            )
            if mode in ("general", "card_context"):
                self._append_history(state, update, source_is_dm, "user", "да")
                self._append_history(state, update, source_is_dm, "assistant", failed_reply)
                self._state_store.set(user_id, state)
            return

        report_override_ok: str | None = None
        if board_snap_before_execute is not None:
            snap_after_ok, _, _ = await self._build_general_snapshot(state)
            override_ok, diff_err_ok = await self._try_board_diff_llm_report(
                snapshot_before=board_snap_before_execute,
                snapshot_after=snap_after_ok,
                outcome=outcome,
                pipeline_trace=None,
            )
            if diff_err_ok:
                await self._reply_text_chunked(
                    update,
                    context,
                    diff_err_ok,
                    reply_markup=self._reply_markup_for_chat(update, state),
                    reply_to_message=query.message,
                )
                if mode in ("general", "card_context"):
                    self._append_history(state, update, source_is_dm, "user", "да")
                    self._append_history(state, update, source_is_dm, "assistant", diff_err_ok)
                self._state_store.set(user_id, state)
                await self._on_card_created(update, context, state, outcome)
                _, _, topic_history_entries = await self._notify_card_topic(update, context, state, outcome)
                self._state_store.set(user_id, state)
                for group_id, thread_id, ttext in topic_history_entries:
                    self._append_history_for_forum_thread(
                        state,
                        group_chat_id=group_id,
                        thread_id=thread_id,
                        role="assistant",
                        text=ttext,
                    )
                self._state_store.set(user_id, state)
                return
            report_override_ok = override_ok

        await self._on_card_created(update, context, state, outcome)
        topic_ov = str(report_override_ok).strip() if report_override_ok else None
        notify_status, topic_notes, topic_history_entries = await self._notify_card_topic(
            update,
            context,
            state,
            outcome,
            topic_report_override=topic_ov,
        )
        self._state_store.set(user_id, state)
        include_links = not self._is_in_saved_card_topic(update, state)
        if topic_ov:
            final_reply = self._compose_override_executor_reply(
                state=state,
                outcome=outcome,
                notify_status=notify_status,
                topic_notes=topic_notes,
                include_links=include_links,
                core_report=topic_ov,
            )
        else:
            final_reply = self._build_executor_report(
                state,
                outcome,
                notify_status,
                topic_notes=topic_notes,
                include_links=include_links,
            )

        reply_markup = self._executor_success_reply_markup(update, state, outcome)
        await self._reply_text_chunked(
            update,
            context,
            final_reply,
            reply_markup=reply_markup,
            reply_to_message=query.message,
        )

        if mode in ("general", "card_context"):
            self._append_history(state, update, source_is_dm, "user", "да")
            for group_id, thread_id, ttext in topic_history_entries:
                self._append_history_for_forum_thread(
                    state,
                    group_chat_id=group_id,
                    thread_id=thread_id,
                    role="assistant",
                    text=ttext,
                )
            self._append_history(state, update, source_is_dm, "assistant", final_reply)
            self._state_store.set(user_id, state)

    async def handle_confirm_action_no(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await query.answer("Доступ запрещен", show_alert=True)
            return
        await query.answer()
        state = self._state_store.get(user_id)
        await self._remember_forum_group_by_chat_id(
            context,
            state,
            update.effective_chat.id if update.effective_chat else None,
            user_id,
        )
        state["awaiting_confirmation"] = False
        state["pending_command"] = None
        self._state_store.set(user_id, state)
        cancel_text = "Действие отменено."
        await query.message.reply_text(cancel_text, reply_markup=self._reply_markup_for_chat(update, state))
        if self._get_llm_mode(update, state) in ("general", "card_context"):
            source_chat_id = update.effective_chat.id if update.effective_chat else user_id
            source_is_dm = source_chat_id == user_id
            self._append_history(state, update, source_is_dm, "user", "нет")
            self._append_history(state, update, source_is_dm, "assistant", cancel_text)
            self._state_store.set(user_id, state)

    async def handle_show_group_setup(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await query.answer("Доступ запрещен", show_alert=True)
            return
        await query.answer()
        state = self._state_store.get(user_id)
        await query.message.reply_text(
            build_group_setup_instruction_text(),
            reply_markup=self._reply_markup_for_chat(update, state),
        )

    def _match_list_name(self, lists_cache: dict[str, str], query_name: str) -> str | None:
        target = normalize_name(query_name)
        for list_id, list_name in lists_cache.items():
            if normalize_name(list_name) == target:
                return list_id
        return None

    def _extract_raw_list_name(self, parsed: ParsedCommand) -> str | None:
        return parsed.list_name or parsed.column

    def _is_new_list_request(self, user_text: str, list_name: str) -> bool:
        lower = user_text.lower()
        if any(p in lower for p in ["новый список", "новом списке", "новую колонку", "new list"]):
            return True
        return list_name.lower().startswith(("новый ", "new "))

    def _get_llm_mode(self, update: Update, state: dict[str, Any]) -> str:
        """
        Режим определяется по месту входа сообщения:
        - только привязанная тема карточки -> card_context
        - ЛС бота и general (включая корень форума) -> general
        """
        if self._is_in_saved_card_topic(update, state):
            return "card_context"
        return "general"

    def _set_runtime_mode(self, state: dict[str, Any], mode: str) -> None:
        state["_runtime_mode"] = mode

    def _history_scope_key(self, update: Update, source_is_dm: bool) -> str:
        if source_is_dm:
            user_id = update.effective_user.id if update.effective_user else 0
            return f"dm:{user_id}"
        chat_id = update.effective_chat.id if update.effective_chat else 0
        msg = update.effective_message
        thread_id = getattr(msg, "message_thread_id", None) if msg else None
        if thread_id is not None:
            return f"forum:{chat_id}:{thread_id}"
        return f"chat:{chat_id}"

    def _append_history(self, state: dict[str, Any], update: Update, source_is_dm: bool, role: str, text: str) -> None:
        if role not in {"user", "assistant"}:
            return
        cleaned = text.strip()
        if not cleaned:
            return
        scope_key = self._history_scope_key(update, source_is_dm)
        all_histories = state.get("chat_histories")
        if not isinstance(all_histories, dict):
            all_histories = {}
        history = all_histories.get(scope_key)
        if not isinstance(history, list):
            history = []
        history.append({"role": role, "text": cleaned})
        all_histories[scope_key] = history[-HISTORY_LIMIT:]
        state["chat_histories"] = all_histories

    def _append_history_for_forum_thread(
        self,
        state: dict[str, Any],
        *,
        group_chat_id: int,
        thread_id: int,
        role: str,
        text: str,
    ) -> None:
        """История по теме форума (тот же scope_key, что у сообщений внутри темы)."""
        if role not in {"user", "assistant"}:
            return
        cleaned = text.strip()
        if not cleaned:
            return
        scope_key = f"forum:{int(group_chat_id)}:{int(thread_id)}"
        all_histories = state.get("chat_histories")
        if not isinstance(all_histories, dict):
            all_histories = {}
        history = all_histories.get(scope_key)
        if not isinstance(history, list):
            history = []
        history.append({"role": role, "text": cleaned})
        all_histories[scope_key] = history[-HISTORY_LIMIT:]
        state["chat_histories"] = all_histories

    def _extract_history(self, state: dict[str, Any], update: Update, source_is_dm: bool) -> list[dict[str, str]]:
        scope_key = self._history_scope_key(update, source_is_dm)
        all_histories = state.get("chat_histories")
        history = None
        if isinstance(all_histories, dict):
            history = all_histories.get(scope_key)
        # Backward compatibility with old single-bucket storage.
        if not isinstance(history, list):
            legacy_key = "dm_history" if source_is_dm else "general_history"
            legacy = state.get(legacy_key)
            history = legacy if isinstance(legacy, list) else []
        if not isinstance(history, list):
            return []
        out: list[dict[str, str]] = []
        for row in history[-HISTORY_LIMIT:]:
            if not isinstance(row, dict):
                continue
            role = str(row.get("role") or "").strip().lower()
            text = str(row.get("text") or "").strip()
            if role in {"user", "assistant"} and text:
                out.append({"role": role, "text": text})
        return out

    def _reset_current_history(self, state: dict[str, Any], update: Update, source_is_dm: bool) -> None:
        scope_key = self._history_scope_key(update, source_is_dm)
        all_histories = state.get("chat_histories")
        if not isinstance(all_histories, dict):
            all_histories = {}
        all_histories[scope_key] = []
        state["chat_histories"] = all_histories
        # Also clear legacy buckets for old sessions.
        if source_is_dm:
            state["dm_history"] = []
        else:
            state["general_history"] = []

    async def _handle_reset_context(
        self,
        update: Update,
        state: dict[str, Any],
        source_is_dm: bool,
    ) -> None:
        self._reset_current_history(state, update, source_is_dm)
        if update.effective_user:
            self._state_store.set(update.effective_user.id, state)
        await update.effective_message.reply_text(
            "Контекст этого чата очищен. Следующее сообщение пойдет как первое.",
            reply_markup=self._reply_markup_for_chat(update, state),
        )

    async def handle_reset_context(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_user or not update.effective_message:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await self._reply_unauthorized_onboarding(update)
            return
        state = self._state_store.get(user_id)
        source_chat_id = update.effective_chat.id if update.effective_chat else user_id
        source_is_dm = source_chat_id == user_id
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        await self._remember_forum_group(update, context, state, user_id)
        await self._sync_state_from_card_topic(update, state)
        await self._handle_reset_context(update, state, source_is_dm)

    async def handle_add_user(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_user or not update.effective_message:
            return
        inviter_id = update.effective_user.id
        if inviter_id not in self._allowed_user_ids:
            await self._reply_unauthorized_onboarding(update)
            return
        args = context.args or []
        if not args:
            await update.effective_message.reply_text(
                "Укажите числовой Telegram ID одного пользователя, например:\n/add_user 123456789"
            )
            return
        raw = str(args[0]).strip()
        try:
            target_id = int(raw)
        except ValueError:
            await update.effective_message.reply_text(
                "Нужен один числовой ID (только цифры, без пробелов и букв)."
            )
            return
        if target_id <= 0:
            await update.effective_message.reply_text("ID должен быть положительным числом.")
            return
        if target_id == inviter_id:
            await update.effective_message.reply_text("Нельзя добавить самого себя.")
            return

        already = target_id in self._allowed_user_ids
        if not already:
            if target_id not in self._settings.allowed_telegram_user_ids:
                self._state_store.add_extra_allowed_user_id(target_id)
            self._allowed_user_ids.add(target_id)

        inviter_state = self._state_store.get(inviter_id)
        target_state = self._state_store.get(target_id)
        bid = inviter_state.get("personal_planka_board_id")
        lid = inviter_state.get("personal_planka_default_list_id")
        if bid:
            target_state["personal_planka_board_id"] = str(bid)
            if lid:
                target_state["personal_planka_default_list_id"] = str(lid)
            else:
                target_state.pop("personal_planka_default_list_id", None)
        else:
            target_state.pop("personal_planka_board_id", None)
            target_state.pop("personal_planka_default_list_id", None)
        self._state_store.set(target_id, target_state)

        if already:
            await update.effective_message.reply_text(
                f"Пользователь {target_id} уже был в списке доступа. "
                f"Привязка к доске обновлена по вашей текущей настройке."
            )
        else:
            await update.effective_message.reply_text(
                f"Пользователь {target_id} добавлен. Он будет работать с той же доской Planka, что и вы; "
                f"личные сообщения боту и история в личке у него отдельные."
            )

    async def handle_desk_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_user or not update.effective_message:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await self._reply_unauthorized_onboarding(update)
            return
        state = self._state_store.get(user_id)
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        await self._remember_forum_group(update, context, state, user_id)
        await self._sync_state_from_card_topic(update, state)
        self._state_store.set(user_id, state)
        try:
            await self._reply_with_board_snapshot(update, context, state)
        except Exception:
            logger.exception("Failed to build board snapshot for /desk")
            await update.effective_message.reply_text(
                "Не удалось получить данные доски. Попробуйте еще раз.",
                reply_markup=self._reply_markup_for_chat(update, state),
            )

    async def handle_lables_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_user or not update.effective_message:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await self._reply_unauthorized_onboarding(update)
            return
        state = self._state_store.get(user_id)
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        await self._remember_forum_group(update, context, state, user_id)
        await self._sync_state_from_card_topic(update, state)
        self._state_store.set(user_id, state)
        try:
            await self._reply_with_labels_snapshot(update, context, state)
            self._append_dm_preview_view_history(update, state, "просматриваю Список лейблов.")
        except Exception:
            logger.exception("Failed to build labels snapshot for /lables")
            await update.effective_message.reply_text(
                "Не удалось получить список лейблов. Попробуйте еще раз.",
                reply_markup=self._reply_markup_for_chat(update, state),
            )

    def _build_card_context_text(self, state: dict[str, Any]) -> str:
        title = str(state.get("last_card_title") or "Не выбрана")
        card_id = str(state.get("last_card_id") or "—")
        return f"Текущая карточка: {title}\ncard_id: {card_id}"

    async def _build_general_snapshot(self, state: dict[str, Any]) -> tuple[str, str, str]:
        pl = self._planka_for_state(state)
        board = await pl.get_board_context()
        included = board.get("included", {})
        lists = included.get("lists", []) if isinstance(included.get("lists", []), list) else []
        cards = included.get("cards", []) if isinstance(included.get("cards", []), list) else []
        labels = included.get("labels", []) if isinstance(included.get("labels", []), list) else []
        card_labels = included.get("cardLabels", []) if isinstance(included.get("cardLabels", []), list) else []
        task_lists = included.get("taskLists", []) if isinstance(included.get("taskLists", []), list) else []
        tasks = included.get("tasks", []) if isinstance(included.get("tasks", []), list) else []

        labels_by_id: dict[str, str] = {}
        for label in labels:
            lid = label.get("id")
            name = label.get("name")
            if lid and name:
                cslug = str(label.get("color") or "").strip()
                labels_by_id[str(lid)] = format_label_with_color_slug(str(name), cslug or None)

        labels_on_card: dict[str, list[str]] = {}
        for row in card_labels:
            card_id = row.get("cardId")
            label_id = row.get("labelId")
            if not card_id or not label_id:
                continue
            label_name = labels_by_id.get(str(label_id))
            if not label_name:
                continue
            labels_on_card.setdefault(str(card_id), []).append(label_name)

        task_lists_by_card = build_task_lists_by_card(
            task_lists if isinstance(task_lists, list) else [],
        )
        tasks_by_task_list, orphan_tasks_by_card = build_tasks_index(
            tasks if isinstance(tasks, list) else [],
        )

        cards_by_list: dict[str, list[dict[str, Any]]] = {}
        for card in cards:
            list_id = card.get("listId")
            if list_id is None:
                continue
            cards_by_list.setdefault(str(list_id), []).append(card)
        for bucket in cards_by_list.values():
            bucket.sort(key=lambda x: x.get("position") or 0)

        comments_by_card: dict[str, list[str]] = {}
        for card in cards:
            card_id = card.get("id")
            if card_id is None:
                continue
            card_key = str(card_id)
            try:
                comments = await pl.get_comments_for_card(card_key)
            except Exception:
                comments = []
            rows: list[str] = []
            for row in comments:
                data = row.get("data") or {}
                raw = str(data.get("text") or row.get("text") or "").strip()
                if not raw:
                    continue
                rows.append(" ".join(raw.split()))
            comments_by_card[card_key] = rows

        lists_sorted = sorted(lists, key=lambda x: x.get("position") or 0)
        lines: list[str] = []
        labels_sorted = sorted(labels, key=lambda x: x.get("position") or 0)
        label_rows: list[str] = []
        for label in labels_sorted:
            nm = str(label.get("name") or "").strip()
            if not nm:
                continue
            cslug = str(label.get("color") or "").strip()
            label_rows.append(format_label_with_color_slug(nm, cslug or None))
        if label_rows:
            lines.append("🏷️ ЛЕЙБЛЫ ДОСКИ:")
            for name in label_rows:
                lines.append(f"- 🏷️ {name}")
            lines.append("")

        if not lists_sorted:
            lines.append("📁 КОЛОНКИ:")
            lines.append("—")

        for list_index, item in enumerate(lists_sorted):
            list_id = item.get("id")
            list_name = str(item.get("name") or "Без названия")
            lines.append(f"📁 КОЛОНКА: {list_name}")
            current_cards = cards_by_list.get(str(list_id), [])
            lines.append(f"📌 Карточек: {len(current_cards)}")
            if not current_cards:
                lines.append("")
            else:
                lines.append("")
            for card_index, card in enumerate(current_cards):
                card_id = str(card.get("id") or "")
                card_label_names = labels_on_card.get(card_id, [])
                comments_rows = comments_by_card.get(card_id, [])
                append_card_inner_lines(
                    lines,
                    card_id=card_id,
                    card=card,
                    card_label_names=card_label_names,
                    task_lists_by_card=task_lists_by_card,
                    tasks_by_task_list=tasks_by_task_list,
                    orphan_tasks_by_card=orphan_tasks_by_card,
                    comments_rows=comments_rows,
                )

                if card_index < len(current_cards) - 1:
                    lines.append("")

            if list_index < len(lists_sorted) - 1:
                lines.extend(["", "────────────────────────────────", ""])

        board_snapshot = "\n".join(lines).strip() or "Доска пуста."
        labels_list = ", ".join(
            format_label_with_color_slug(
                str(lb.get("name")),
                (str(lb.get("color") or "").strip() or None),
            )
            for lb in sorted(labels, key=lambda x: x.get("position") or 0)
            if lb.get("name")
        )
        lists_list = ", ".join(
            [
                str(item.get("name"))
                for item in sorted(lists, key=lambda x: x.get("position") or 0)
                if item.get("name")
            ]
        )
        return board_snapshot, (labels_list or "—"), (lists_list or "—")

    async def _reply_with_board_snapshot(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict[str, Any]
    ) -> None:
        snapshot, _, _ = await self._build_general_snapshot(state)
        body = f"Текущий вид доски:\n\n{snapshot}"
        await self._reply_text_chunked(
            update,
            context,
            body,
            reply_markup=self._reply_markup_for_chat(update, state),
        )

    async def _reply_with_labels_snapshot(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, state: dict[str, Any]
    ) -> None:
        _, labels, _ = await self._build_general_snapshot(state)
        await self._reply_text_chunked(
            update,
            context,
            f"Текущие лейблы:\n{labels}",
            reply_markup=self._reply_markup_for_chat(update, state),
        )

    def _is_show_board_request(self, text: str) -> bool:
        return " ".join(text.strip().lower().split()) == SHOW_BOARD_TEXT

    def _is_show_labels_request(self, text: str) -> bool:
        return " ".join(text.strip().lower().split()) == SHOW_LABELS_TEXT

    async def _present_outcome_after_execute(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        user_id: int,
        user_text: str,
        outcome: ActionOutcome,
        mode: str,
        source_is_dm: bool,
        preface_text: str | None = None,
        report_body_override: str | None = None,
    ) -> None:
        """Уведомление тем карточек, ответ в чате источника, история general."""
        reply_msg = update.effective_message
        if not reply_msg:
            return

        if not outcome.success:
            if report_body_override and str(report_body_override).strip():
                failed_reply = str(report_body_override).strip()
            else:
                failed_reply = self._build_executor_report(
                    state,
                    outcome,
                    notify_status="skip",
                    topic_notes={},
                    include_links=False,
                )
            preface_fail = str(preface_text or "").strip()
            if preface_fail:
                failed_reply = f"{preface_fail}\n\n{failed_reply}"
            await self._reply_text_chunked(
                update,
                context,
                failed_reply,
                reply_markup=self._reply_markup_for_chat(update, state),
                reply_to_message=reply_msg,
            )
            if mode in ("general", "card_context"):
                self._append_history(state, update, source_is_dm, "user", user_text)
                self._append_history(state, update, source_is_dm, "assistant", failed_reply)
                self._state_store.set(user_id, state)
            return

        await self._on_card_created(update, context, state, outcome)
        topic_override = str(report_body_override).strip() if report_body_override else None
        notify_status, topic_notes, topic_history_entries = await self._notify_card_topic(
            update,
            context,
            state,
            outcome,
            topic_report_override=topic_override,
        )
        self._state_store.set(user_id, state)
        include_links = not self._is_in_saved_card_topic(update, state)
        if topic_override:
            final_reply = self._compose_override_executor_reply(
                state=state,
                outcome=outcome,
                notify_status=notify_status,
                topic_notes=topic_notes,
                include_links=include_links,
                core_report=topic_override,
            )
        else:
            final_reply = self._build_executor_report(
                state,
                outcome,
                notify_status,
                topic_notes=topic_notes,
                include_links=include_links,
            )
        preface = str(preface_text or "").strip()
        if preface:
            final_reply = f"{preface}\n\n{final_reply}"

        card_reply_markup = self._executor_success_reply_markup(update, state, outcome)

        await self._reply_text_chunked(
            update,
            context,
            final_reply,
            reply_markup=card_reply_markup,
            reply_to_message=reply_msg,
        )

        if mode in ("general", "card_context"):
            self._append_history(state, update, source_is_dm, "user", user_text)
            for group_id, thread_id, ttext in topic_history_entries:
                self._append_history_for_forum_thread(
                    state,
                    group_chat_id=group_id,
                    thread_id=thread_id,
                    role="assistant",
                    text=ttext,
                )
            self._append_history(state, update, source_is_dm, "assistant", final_reply)
            self._state_store.set(user_id, state)

    async def handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await self._reply_unauthorized_onboarding(update)
            return

        user_text = update.message.text.strip()
        source_chat_id = update.effective_chat.id if update.effective_chat else user_id
        source_is_dm = source_chat_id == user_id
        state = self._state_store.get(user_id)
        self._ensure_memory(user_id)
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        await self._invalidate_stale_forum_group(context, state)
        await self._remember_forum_group(update, context, state, user_id)
        await self._sync_state_from_card_topic(update, state)
        self._state_store.set(user_id, state)

        if user_text == MAIN_SELECT_BUTTON:
            await self._handle_select_card_button(update, user_id)
            return
        if user_text == GROUP_SETUP_BUTTON:
            await update.message.reply_text(
                build_group_setup_instruction_text(),
                reply_markup=self._reply_markup_for_chat(update, state),
            )
            return
        if user_text.lower() == RESET_CONTEXT_TEXT:
            await self._handle_reset_context(update, state, source_is_dm)
            return
        if self._is_show_board_request(user_text):
            try:
                await self._reply_with_board_snapshot(update, context, state)
            except Exception:
                logger.exception("Failed to build board snapshot from text trigger")
                await update.message.reply_text(
                    "Не удалось получить данные доски. Попробуйте еще раз.",
                    reply_markup=self._reply_markup_for_chat(update, state),
                )
            return
        if self._is_show_labels_request(user_text):
            try:
                await self._reply_with_labels_snapshot(update, context, state)
                self._append_dm_preview_view_history(update, state, "просматриваю Список лейблов.")
            except Exception:
                logger.exception("Failed to build labels snapshot from text trigger")
                await update.message.reply_text(
                    "Не удалось получить список лейблов. Попробуйте еще раз.",
                    reply_markup=self._reply_markup_for_chat(update, state),
                )
            return

        mode = self._get_llm_mode(update, state)
        llm_context: dict[str, Any] = {
            "mode": mode,
            "history": self._extract_history(state, update, source_is_dm),
            "card_context": self._build_card_context_text(state),
            "card_title": str(state.get("last_card_title") or ""),
        }
        pipeline_trace = new_pipeline_trace(
            user_id=user_id,
            user_text=user_text,
            source_is_dm=source_is_dm,
            chat_id=source_chat_id if not source_is_dm else None,
        )
        pipeline_trace.mode = mode
        pipeline_trace.add("00_enter_llm_path", True, f"mode={mode}")
        llm_context["pipeline_trace"] = pipeline_trace

        try:
            try:
                snapshot, labels_list, lists_list = await self._build_general_snapshot(state)
                llm_context["board_snapshot"] = snapshot
                llm_context["lists"] = lists_list
                llm_context["labels_list"] = labels_list
                if mode == "card_context":
                    current_card_id = str(state.get("current_card_id") or state.get("last_card_id") or "").strip()
                    if current_card_id:
                        llm_context["card_snapshot"] = await self._build_card_snapshot_text(current_card_id, state)
                    else:
                        llm_context["card_snapshot"] = "Карточка не выбрана."
            except Exception as exc:
                logger.exception("Failed to build board context")
                pipeline_trace.add("01_planka_board_context", False, repr(exc))
                pipeline_trace.set_error("Подготовка снимка доски для LLM")
                message = (
                    "Ошибка на этапе подготовки данных доски (Planka -> контекст для LLM). "
                    "Это не ошибка LLM. Попробуйте повторить запрос."
                )
                await update.message.reply_text(message, reply_markup=self._reply_markup_for_chat(update, state))
                return

            pipeline_trace.add(
                "01_planka_board_context",
                True,
                f"snapshot_chars={len(snapshot)} lists_chars={len(lists_list)}",
            )

            try:
                parsed = await self._nlp.parse(user_text, llm_context=llm_context)
            except RuntimeError as exc:
                logger.exception("NLP parse failed")
                pipeline_trace.add("02_llm_yandex_and_parse", False, str(exc))
                pipeline_trace.set_error(str(exc))
                message = (
                    "Ошибка на этапе LLM: не удалось получить или разобрать ответ модели. "
                    "Исполнитель еще не запускался."
                )
                await update.message.reply_text(message, reply_markup=self._reply_markup_for_chat(update, state))
                if mode in ("general", "card_context"):
                    self._append_history(state, update, source_is_dm, "user", user_text)
                    self._append_history(state, update, source_is_dm, "assistant", message)
                    self._state_store.set(user_id, state)
                return

            pipeline_trace.add(
                "03_command_from_parse",
                True,
                f"provider={parsed.provider} action={parsed.command.action}",
            )

            if self._is_in_saved_card_topic(update, state):
                normalized, policy_error = self._enforce_card_topic_policy(parsed.command, state)
                if policy_error:
                    pipeline_trace.add("04_policy_card_topic", False, policy_error)
                    await self._reply_text_chunked(
                        update,
                        context,
                        policy_error,
                        reply_markup=self._reply_markup_for_chat(update, state),
                        reply_to_message=update.message,
                    )
                    return
                if normalized is not None:
                    parsed.command = normalized

            if parsed.command.action == "show_card":
                handled = await self._process_show_card_action(
                    update=update,
                    context=context,
                    state=state,
                    command=parsed.command,
                )
                if handled:
                    pipeline_trace.add("05_show_card_handled", True, "dedicated handler finished")
                    self._state_store.set(user_id, state)
                    return

            board_ctx = await self._build_board_context_for_delete(parsed.command, state)
            decision = self._dialog.process(parsed.command, board_context=board_ctx)
            pipeline_trace.add(
                "06_dialog",
                True,
                f"can_execute={decision.can_execute} pending_confirmation={decision.pending_confirmation}",
            )
            if not decision.can_execute:
                if decision.pending_confirmation:
                    state["awaiting_confirmation"] = True
                    state["pending_command"] = parsed.command.model_dump()
                    self._state_store.set(user_id, state)
                    reply_markup = self._confirmation_inline_keyboard()
                else:
                    reply_markup = self._reply_markup_for_chat(update, state)
                await self._reply_text_chunked(
                    update,
                    context,
                    decision.response_text,
                    reply_markup=reply_markup,
                    reply_to_message=update.message,
                )
                if mode in ("general", "card_context"):
                    self._append_history(state, update, source_is_dm, "user", user_text)
                    self._append_history(state, update, source_is_dm, "assistant", decision.response_text)
                    self._state_store.set(user_id, state)
                pipeline_trace.set_outcome("Остановка на диалоге: без исполнителя Planka")
                return

            board_snap_before_execute: str | None = None
            try:
                self._set_runtime_mode(state, mode)
                pipeline_trace.add("07_executor_start", True, f"action={parsed.command.action}")
                if self._settings.board_llm_diff_report_enabled and command_mutates_planka_board(parsed.command):
                    board_snap_before_execute, _, _ = await self._build_general_snapshot(state)
                outcome = await self._executor.execute(parsed.command, state)
            except Exception as exc:
                logger.exception("Executor failed")
                pipeline_trace.add("07_executor", False, repr(exc))
                pipeline_trace.set_error("Исполнитель Planka")
                message = (
                    "Ошибка на этапе исполнения команды в Planka. "
                    "LLM ответ сформировала, но исполнитель не смог завершить действие."
                )
                em = update.effective_message
                if em:
                    await self._reply_text_chunked(
                        update,
                        context,
                        message,
                        reply_markup=self._reply_markup_for_chat(update, state),
                        reply_to_message=em,
                    )
                if mode in ("general", "card_context"):
                    self._append_history(state, update, source_is_dm, "user", user_text)
                    self._append_history(state, update, source_is_dm, "assistant", message)
                    self._state_store.set(user_id, state)
                return

            pipeline_trace.add("07_executor", True, getattr(outcome, "text", "")[:200] or "ok")

            report_override_for_present: str | None = None
            if board_snap_before_execute is not None:
                snap_after, _, _ = await self._build_general_snapshot(state)
                override_text, diff_user_err = await self._try_board_diff_llm_report(
                    snapshot_before=board_snap_before_execute,
                    snapshot_after=snap_after,
                    outcome=outcome,
                    pipeline_trace=pipeline_trace,
                )
                if diff_user_err:
                    em = update.effective_message
                    if em:
                        await self._reply_text_chunked(
                            update,
                            context,
                            diff_user_err,
                            reply_markup=self._reply_markup_for_chat(update, state),
                            reply_to_message=em,
                        )
                    if mode in ("general", "card_context"):
                        self._append_history(state, update, source_is_dm, "user", user_text)
                        self._append_history(state, update, source_is_dm, "assistant", diff_user_err)
                    self._state_store.set(user_id, state)
                    if outcome.success:
                        await self._on_card_created(update, context, state, outcome)
                        _, _, topic_history_entries = await self._notify_card_topic(
                            update, context, state, outcome
                        )
                        self._state_store.set(user_id, state)
                        for group_id, thread_id, ttext in topic_history_entries:
                            self._append_history_for_forum_thread(
                                state,
                                group_chat_id=group_id,
                                thread_id=thread_id,
                                role="assistant",
                                text=ttext,
                            )
                    pipeline_trace.set_outcome("Ошибка отчёта по снимкам (вторая LLM)")
                    return
                report_override_for_present = override_text

            pipeline_trace.set_outcome("Успех: ответ пользователю через present_outcome")

            await self._present_outcome_after_execute(
                update,
                context,
                state,
                user_id,
                user_text,
                outcome,
                mode,
                source_is_dm,
                preface_text=parsed.command.llm_reply,
                report_body_override=report_override_for_present,
            )
        finally:
            pipeline_trace.write_file()
