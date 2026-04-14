from typing import Any
import logging

from telegram import Chat, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove, Update
from telegram.ext import ContextTypes

from src.dialog.manager import DialogManager
from src.dialog.state_store import StateStore
from src.executor.action_executor import ActionExecutor, ActionOutcome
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
from src.planka.client import PlankaClient
from src.planka.mappers import normalize_name

MAIN_SELECT_BUTTON = "📋 Выбрать карточку"
GROUP_SETUP_BUTTON = "🏢 Как подключить рабочую группу?"
GROUP_SETUP_CALLBACK = "show_group_setup"
RESET_CONTEXT_TEXT = "сбросить контекст"
SHOW_BOARD_TEXT = "покажи доску"
SHOW_LABELS_TEXT = "покажи лейблы"
CONFIRM_ACTION_YES_CALLBACK = "confirm_action_yes"
CONFIRM_ACTION_NO_CALLBACK = "confirm_action_no"
HISTORY_LIMIT = 10
logger = logging.getLogger(__name__)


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
        allowed_user_ids: frozenset[int],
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

    def _blocked_label_board_admin_in_card_topic(self, command: ParsedCommand) -> bool:
        blocked = {"update_label", "delete_label"}
        if command.action in blocked:
            return True
        if command.action == "multi_action" and command.operations:
            return any(str(op.get("action") or "") in blocked for op in command.operations)
        return False

    async def _targets_other_card_in_card_topic(self, command: ParsedCommand, state: dict[str, Any]) -> bool:
        """
        Жесткая защита для режима одной карточки:
        если команда явно целится в другую карточку — блокируем.
        """
        current_card_id = str(state.get("current_card_id") or state.get("last_card_id") or "").strip()
        if not current_card_id:
            return False

        board_scope = {
            "create_list",
            "update_list",
            "delete_list",
            "create_label",
            "update_label",
            "delete_label",
            "unknown",
        }
        card_scope = {
            "create_card",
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
        }

        async def _command_hits_other(cmd: ParsedCommand, inherited_titles: list[str] | None = None) -> bool:
            action = str(cmd.action or "")
            if action in board_scope:
                return False
            if action == "show_card":
                return False
            if action == "multi_action":
                parent_titles = list(cmd.card_titles or [])
                if not parent_titles and cmd.card_title:
                    parent_titles = [cmd.card_title]
                for raw_op in cmd.operations or []:
                    try:
                        op = ParsedCommand.model_validate(raw_op)
                    except Exception:
                        continue
                    if not op.card_titles and not op.card_title and parent_titles:
                        op.card_titles = list(parent_titles)
                    if await _command_hits_other(op, parent_titles):
                        return True
                return False
            if action not in card_scope:
                return False
            if action == "create_card":
                return True

            explicit_titles = list(cmd.card_titles or [])
            if not explicit_titles and cmd.card_title:
                explicit_titles = [cmd.card_title]
            if not explicit_titles and inherited_titles:
                explicit_titles = list(inherited_titles)
            if not explicit_titles:
                return False

            pl = self._planka_for_state(state)
            for title in explicit_titles:
                found = await pl.find_card_by_title(str(title))
                if not found:
                    continue
                found_id = str(found.get("id") or "").strip()
                if found_id and found_id != current_card_id:
                    return True
            return False

        return await _command_hits_other(command)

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
        if update.effective_user and update.effective_user.id in self._allowed_user_ids:
            state = self._state_store.get(update.effective_user.id)
            await self._invalidate_stale_forum_group(context, state)
            await self._remember_forum_group(update, context, state, update.effective_user.id)
            self._state_store.set(update.effective_user.id, state)
            keyboard = self._reply_markup_for_chat(update, state)
        else:
            keyboard = get_main_reply_keyboard(False)
        await update.message.reply_text(
            "Бот активен. Пишите задачу обычным текстом, выбирайте карточки кнопкой или подключите рабочую группу.",
            reply_markup=keyboard,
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
        keyboard = [
            [InlineKeyboardButton(name, callback_data=f"nav_show_cards:{list_id}")]
            for list_id, name in lists_cache.items()
        ]
        await update.message.reply_text(
            "Выберите список:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )

    def _card_view_button(self, card_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [[InlineKeyboardButton("Покажи карточку", callback_data=f"show_card:{card_id}")]]
        )

    async def _build_card_snapshot_text(self, card_id: str, state: dict[str, Any]) -> str:
        pl = self._planka_for_state(state)
        card_resp = await pl.get_card(card_id)
        card = card_resp.get("item", {})
        board = await pl.get_board_context()
        included = board.get("included", {})
        lists = included.get("lists", []) if isinstance(included.get("lists", []), list) else []
        labels = included.get("labels", []) if isinstance(included.get("labels", []), list) else []
        card_labels = included.get("cardLabels", []) if isinstance(included.get("cardLabels", []), list) else []

        list_name = ""
        for item in lists:
            if item.get("id") == card.get("listId"):
                list_name = str(item.get("name") or "")
                break

        labels_by_id: dict[str, str] = {}
        for label in labels:
            lid = label.get("id")
            name = label.get("name")
            if lid and name:
                labels_by_id[str(lid)] = str(name)
        card_label_names: list[str] = []
        for pair in card_labels:
            if pair.get("cardId") != card_id:
                continue
            label_name = labels_by_id.get(str(pair.get("labelId") or ""))
            if label_name:
                card_label_names.append(label_name)

        tasks = await pl.get_card_tasks(card_id)
        actions = await pl.get_card_actions(card_id)
        comments = [a for a in actions if a.get("type") == "commentCard"][-3:]

        lines = ["┌─ 📌 Карточка"]
        title = str(card.get("name") or "").strip()
        if title:
            lines.append(f"│ 🏷️ Название: {title}")
        if list_name:
            lines.append(f"│ 📂 Колонка: {list_name}")
        description = str(card.get("description") or "").strip()
        if description:
            lines.append(f"│ 📝 Описание: {' '.join(description.split())}")
        if card_label_names:
            labels_line = ", ".join(sorted(set(card_label_names), key=str.lower))
            lines.append(f"│ 🏷️ Лейблы: {labels_line}")
        if tasks:
            lines.append("│ ✅ Чек-лист:")
            for task in tasks:
                mark = "x" if task.get("isCompleted") else " "
                task_name = str(task.get("name") or "Без названия")
                lines.append(f"│   🔹 [{mark}] {task_name}")
        if comments:
            lines.append("│ 💬 Комментарии:")
            for row in comments:
                text = str((row.get("data") or {}).get("text") or "").strip()
                if text:
                    lines.append(f"│   🔹 {text}")
        lines.append("└─")
        return "\n".join(lines)

    def _topic_report_text(self, outcome: ActionOutcome, card_title: str | None) -> str:
        title = card_title or "карточка"
        if outcome.action == "move_card":
            tail = ""
            marker = "в колонку:"
            if marker in outcome.text:
                tail = outcome.text.split(marker, 1)[1].strip()
            if tail:
                return f"Перемещена в колонку «{tail}»."
            return "Карточка перемещена."
        if outcome.action == "update_card":
            return "Карточка обновлена."
        if outcome.action == "delete_card":
            return "Карточка удалена."
        if outcome.action == "add_comment":
            return "Комментарий добавлен."
        if outcome.action == "update_comment":
            return "Комментарий обновлен."
        if outcome.action == "delete_comment":
            return "Комментарий удален."
        if outcome.action.startswith("checklist_"):
            return outcome.text
        return f"Обновление по карточке «{title}»: {outcome.text}"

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

    def _build_executor_report(
        self,
        state: dict[str, Any],
        outcome: ActionOutcome,
        notify_status: str,
        extra_done_lines: list[str] | None = None,
    ) -> str:
        lines: list[str] = ["✅ Сделано:"]
        if extra_done_lines:
            for row in extra_done_lines:
                cleaned = str(row or "").strip()
                if cleaned:
                    lines.append(f"— {cleaned}")
        body = (
            [str(x).strip() for x in outcome.report_lines if str(x).strip()]
            if outcome.report_lines
            else [row.strip() for row in str(outcome.text or "").splitlines() if row.strip()]
        )
        for row in body:
            lines.append(f"— {row}")
        suffix = self._notify_suffix(outcome, notify_status).strip()
        if suffix:
            lines.extend(["", suffix])

        links = self._topic_links_for_outcome(state, outcome)
        if links:
            lines.append("")
            if len(links) == 1:
                lines.append(f"Тема карточки: {links[0]}")
            else:
                lines.append("Темы карточек:")
                for idx, url in enumerate(links, start=1):
                    lines.append(f"{idx}. {url}")
        return "\n".join(lines)

    async def _send_to_general_main_chat(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        text: str,
        skip_chat_id: int | None = None,
    ) -> None:
        group_id = get_last_used_group_id(state)
        if not group_id:
            return
        if skip_chat_id is not None and int(skip_chat_id) == int(group_id):
            return
        try:
            await context.bot.send_message(chat_id=group_id, text=text)
        except Exception:
            logger.exception("Failed to send message to general group chat")

    async def _process_show_card_action(
        self,
        *,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        command: ParsedCommand,
        source_is_dm: bool,
    ) -> bool:
        mode = self._get_llm_mode(update, state)
        pl = self._planka_for_state(state)
        target_card_id: str | None = None
        requested_title = str(command.card_title or "").strip()

        if mode == "card_context":
            current_card_id = str(state.get("current_card_id") or state.get("last_card_id") or "")
            current_title = str(state.get("last_card_title") or "").strip()
            req_norm = normalize_name(requested_title) if requested_title else ""
            cur_norm = normalize_name(current_title) if current_title else ""
            wants_current_only = not requested_title or req_norm == cur_norm
            if not wants_current_only:
                found = await pl.find_card_by_title(requested_title)
                if not found or str(found.get("id") or "") != current_card_id:
                    message = self._other_card_topic_refusal_message(current_title or "")
                    await update.message.reply_text(
                        message, reply_markup=self._reply_markup_for_chat(update, state)
                    )
                    return True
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
            await update.message.reply_text(card_text, reply_markup=ReplyKeyboardRemove())
        else:
            await update.message.reply_text(card_text, reply_markup=self._card_view_button(target_card_id))
        if not source_is_dm and not self._is_in_saved_card_topic(update, state):
            try:
                await context.bot.send_message(
                    chat_id=update.effective_user.id,
                    text=card_text,
                    reply_markup=self._card_view_button(target_card_id),
                )
            except Exception:
                logger.exception("Failed to mirror card snapshot to DM")
        return True

    async def _notify_card_topic(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        state: dict[str, Any],
        outcome: ActionOutcome,
    ) -> str:
        if outcome.scope == "board":
            return "skip"
        if not outcome.success:
            return "skip"
        targets = list(outcome.affected_cards)
        if not targets:
            return "no_targets"

        chat_id = update.effective_chat.id if update.effective_chat else None
        status = "sent"
        for card_id, maybe_title in targets:
            card_title = maybe_title or state.get("last_card_title") or f"Карточка {card_id}"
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
                else:
                    status = "no_topic"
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

            if outcome.action == "create_card":
                topic_text = await self._build_card_snapshot_text(card_id, state)
                sent = await send_to_card_topic(context.bot, routing, topic_text)
            elif outcome.action == "delete_card":
                topic_text = self._topic_report_text(outcome, card_title)
                sent = await send_to_card_topic(context.bot, routing, topic_text)
            else:
                topic_text = self._topic_report_text(outcome, card_title)
                sent = await send_to_card_topic(
                    context.bot,
                    routing,
                    topic_text,
                    reply_markup=self._card_view_button(card_id),
                )
            if not sent:
                status = "send_failed"
                continue

            if outcome.action == "delete_card":
                await close_card_topic(context.bot, routing)
                delete_card_topic_routing(state, card_id)

        return status

    async def handle_show_cards(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await query.answer("Доступ запрещен", show_alert=True)
            return
        await query.answer()
        list_id = query.data.split(":", 1)[1]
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
        self._state_store.set(user_id, state)
        cards = await pl.get_cards_for_list(list_id)
        cards_cache = memory.get("cards_cache", {})
        for card in cards:
            cid = card.get("id")
            name = card.get("name")
            if cid and name:
                cards_cache[str(cid)] = str(name)
        memory["cards_cache"] = cards_cache
        list_name = memory.get("lists_cache", {}).get(list_id, "Список")

        if not cards:
            await query.message.reply_text(
                f"📁 {list_name}:\n(карточек нет)",
                reply_markup=self._reply_markup_for_chat(update, state),
            )
            return
        keyboard = []
        for card in cards:
            cid = card.get("id")
            name = card.get("name")
            if cid and name:
                keyboard.append([InlineKeyboardButton(str(name), callback_data=f"open_card:{cid}")])
        await query.message.reply_text(
            f"📁 {list_name}:",
            reply_markup=InlineKeyboardMarkup(keyboard),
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
        card_id = query.data.split(":", 1)[1]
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
        card_resp = await pl.get_card(card_id)
        card = card_resp.get("item", {})
        tasks = await pl.get_card_tasks(card_id)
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

        list_name = memory.get("lists_cache", {}).get(str(current_list_id), "Список")
        title = card.get("name") or "Без названия"
        description = (card.get("description") or "").strip()
        lines = [f"📋 {title}", f"📁 {list_name}"]
        if description:
            lines.extend(["", f"📝 {description}"])
        if tasks:
            lines.extend(["", "Задачи:"])
            for task in tasks:
                mark = "✅" if task.get("isCompleted") else "☐"
                lines.append(f"  {mark} {task.get('name', 'Без названия')}")
        if comments:
            lines.extend(["", "💬 Последние комментарии:"])
            for comment in comments:
                text = (comment.get("data") or {}).get("text") or ""
                if text:
                    lines.append(f"  \"{text}\"")
        topic_info = await ensure_card_topic_routing(
            bot=context.bot,
            state=state,
            card_id=card_id,
            card_title=str(title),
            source_chat_id=update.effective_chat.id if update.effective_chat else None,
        )
        self._state_store.set(user_id, state)
        lines.extend(["", "——"])
        if topic_info:
            lines.extend(
                [
                    f'<a href="{topic_info.topic_url}">Перейти в работу в контексте этой карты</a>',
                ]
            )
        else:
            lines.append("Карточка открыта. Пишите что нужно сделать.")
        await query.message.reply_text(
            "\n".join(lines),
            reply_markup=self._reply_markup_for_chat(update, state),
            parse_mode="HTML",
            disable_web_page_preview=True,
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
        await query.message.reply_text(
            card_text,
            reply_markup=self._card_view_button(card_id),
        )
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
        created = await pl.create_list(str(list_name))
        new_list_id = (created.get("item") or {}).get("id")
        if new_list_id:
            state["default_list_id"] = str(new_list_id)
        parsed = ParsedCommand.model_validate(command)
        parsed.column = str(list_name)
        self._set_runtime_mode(state, self._get_llm_mode(update, state))
        outcome = await self._executor.execute(parsed, state)
        await self._on_card_created(update, context, state, outcome)
        notify_status = await self._notify_card_topic(update, context, state, outcome)
        state["pending_create_list"] = None
        self._state_store.set(user_id, state)
        final_reply = self._build_executor_report(
            state,
            outcome,
            notify_status,
            extra_done_lines=[f"Создан новый список «{list_name}»."],
        )
        await query.message.reply_text(
            final_reply,
            reply_markup=self._reply_markup_for_chat(update, state),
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

        try:
            command = ParsedCommand.model_validate(pending)
            self._set_runtime_mode(state, self._get_llm_mode(update, state))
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

        if not outcome.success:
            self._state_store.set(user_id, state)
            await query.message.reply_text(
                outcome.text,
                reply_markup=self._reply_markup_for_chat(update, state),
            )
            return

        await self._on_card_created(update, context, state, outcome)
        notify_status = await self._notify_card_topic(update, context, state, outcome)
        self._state_store.set(user_id, state)
        final_reply = self._build_executor_report(state, outcome, notify_status)

        if (
            outcome.action == "create_card"
            and len(outcome.affected_cards) == 1
            and outcome.card_id
            and self._is_in_saved_card_topic(update, state)
        ):
            reply_markup: ReplyKeyboardMarkup | ReplyKeyboardRemove | InlineKeyboardMarkup = ReplyKeyboardRemove()
        elif outcome.action == "create_card" and len(outcome.affected_cards) == 1 and outcome.card_id:
            reply_markup = self._card_view_button(outcome.card_id)
        else:
            reply_markup = self._reply_markup_for_chat(update, state)
        await query.message.reply_text(final_reply, reply_markup=reply_markup)

        mode = self._get_llm_mode(update, state)
        source_chat_id = update.effective_chat.id if update.effective_chat else user_id
        source_is_dm = source_chat_id == user_id
        if mode == "general":
            self._append_history(state, update, source_is_dm, "user", "да")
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
        if self._get_llm_mode(update, state) == "general":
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
            await update.effective_message.reply_text("Доступ запрещен для этого пользователя.")
            return
        state = self._state_store.get(user_id)
        source_chat_id = update.effective_chat.id if update.effective_chat else user_id
        source_is_dm = source_chat_id == user_id
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        await self._remember_forum_group(update, context, state, user_id)
        await self._sync_state_from_card_topic(update, state)
        await self._handle_reset_context(update, state, source_is_dm)

    async def handle_desk_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_user or not update.effective_message:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await update.effective_message.reply_text("Доступ запрещен для этого пользователя.")
            return
        state = self._state_store.get(user_id)
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        await self._remember_forum_group(update, context, state, user_id)
        await self._sync_state_from_card_topic(update, state)
        self._state_store.set(user_id, state)
        try:
            await self._reply_with_board_snapshot(update, state)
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
            await update.effective_message.reply_text("Доступ запрещен для этого пользователя.")
            return
        state = self._state_store.get(user_id)
        await self._ensure_personal_board(user_id, state)
        self._bind_planka_to_state(state)
        await self._remember_forum_group(update, context, state, user_id)
        await self._sync_state_from_card_topic(update, state)
        self._state_store.set(user_id, state)
        try:
            await self._reply_with_labels_snapshot(update, state)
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
                labels_by_id[str(lid)] = str(name)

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

        task_lists_by_card: dict[str, list[dict[str, Any]]] = {}
        for task_list in task_lists:
            card_id = task_list.get("cardId")
            if card_id is None:
                continue
            task_lists_by_card.setdefault(str(card_id), []).append(task_list)
        for bucket in task_lists_by_card.values():
            bucket.sort(key=lambda x: x.get("position") or 0)

        tasks_by_task_list: dict[str, list[dict[str, Any]]] = {}
        orphan_tasks_by_card: dict[str, list[dict[str, Any]]] = {}
        for task in tasks:
            task_list_id = task.get("taskListId")
            card_id = task.get("cardId")
            if task_list_id:
                tasks_by_task_list.setdefault(str(task_list_id), []).append(task)
                continue
            if not card_id:
                continue
            orphan_tasks_by_card.setdefault(str(card_id), []).append(task)
        for bucket in tasks_by_task_list.values():
            bucket.sort(key=lambda x: x.get("position") or 0)
        for bucket in orphan_tasks_by_card.values():
            bucket.sort(key=lambda x: x.get("position") or 0)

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
        label_rows = [str(label.get("name") or "").strip() for label in labels_sorted if str(label.get("name") or "").strip()]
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
                title = str(card.get("name") or "Без названия")
                lines.append(f"  📋 КАРТОЧКА: {title}")
                description = str(card.get("description") or "").strip()
                if description:
                    lines.append("  📝 Описание:")
                    for raw_line in description.splitlines():
                        clean_line = str(raw_line).strip()
                        if clean_line:
                            lines.append(f"  {clean_line}")

                card_label_names = labels_on_card.get(card_id, [])
                if card_label_names:
                    unique_labels = ", ".join(sorted(set(card_label_names), key=str.lower))
                    lines.append(f"  🏷️ Лейблы: {unique_labels}")

                card_task_lists = task_lists_by_card.get(card_id, [])
                if card_task_lists:
                    for task_list in card_task_lists:
                        task_list_id = task_list.get("id")
                        task_items = tasks_by_task_list.get(str(task_list_id), []) if task_list_id is not None else []
                        if task_items:
                            task_list_name = str(task_list.get("name") or "Без названия")
                            lines.append(f"  🗂️ ЧЕК-ЛИСТ: {task_list_name}")
                            for task in task_items:
                                mark = "✅" if task.get("isCompleted") else "☐"
                                task_name = str(task.get("name") or "Без названия")
                                lines.append(f"  - {mark} {task_name}")
                else:
                    orphan_tasks = orphan_tasks_by_card.get(card_id, [])
                    if orphan_tasks:
                        lines.append("  🗂️ ЧЕК-ЛИСТ: Без названия")
                        for task in orphan_tasks:
                            mark = "✅" if task.get("isCompleted") else "☐"
                            task_name = str(task.get("name") or "Без названия")
                            lines.append(f"  - {mark} {task_name}")

                comments_rows = comments_by_card.get(card_id, [])
                if comments_rows:
                    lines.append("  💬 КОММЕНТАРИИ:")
                    for text in comments_rows:
                        lines.append(f"  - {text}")

                if card_index < len(current_cards) - 1:
                    lines.append("")

            if list_index < len(lists_sorted) - 1:
                lines.extend(["", "────────────────────────────────", ""])

        board_snapshot = "\n".join(lines).strip() or "Доска пуста."
        labels_list = ", ".join(
            [str(label.get("name")) for label in sorted(labels, key=lambda x: x.get("position") or 0) if label.get("name")]
        )
        lists_list = ", ".join(
            [
                str(item.get("name"))
                for item in sorted(lists, key=lambda x: x.get("position") or 0)
                if item.get("name")
            ]
        )
        return board_snapshot, (labels_list or "—"), (lists_list or "—")

    async def _reply_with_board_snapshot(self, update: Update, state: dict[str, Any]) -> None:
        snapshot, _, _ = await self._build_general_snapshot(state)
        await update.effective_message.reply_text(
            f"Текущий вид доски:\n\n{snapshot}",
            reply_markup=self._reply_markup_for_chat(update, state),
        )

    async def _reply_with_labels_snapshot(self, update: Update, state: dict[str, Any]) -> None:
        _, labels, _ = await self._build_general_snapshot(state)
        await update.effective_message.reply_text(
            f"Текущие лейблы:\n{labels}",
            reply_markup=self._reply_markup_for_chat(update, state),
        )

    def _is_show_board_request(self, text: str) -> bool:
        return " ".join(text.strip().lower().split()) == SHOW_BOARD_TEXT

    def _is_show_labels_request(self, text: str) -> bool:
        return " ".join(text.strip().lower().split()) == SHOW_LABELS_TEXT

    def _force_delete_confirmation(self, parsed_command: ParsedCommand) -> ParsedCommand:
        command = parsed_command.model_copy(deep=True)
        dangerous = {"delete_card"}
        if command.action in dangerous:
            command.needs_confirmation = True
            if not command.llm_reply:
                command.llm_reply = "Подтвердите удаление сообщением: ДА"
        if command.operations:
            has_dangerous = False
            normalized_ops: list[dict[str, Any]] = []
            for operation in command.operations:
                op = dict(operation)
                if str(op.get("action")) in dangerous:
                    has_dangerous = True
                normalized_ops.append(op)
            command.operations = normalized_ops
            if has_dangerous:
                command.needs_confirmation = True
                if not command.llm_reply:
                    command.llm_reply = "Подтвердите удаление сообщением: ДА"
        return command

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
    ) -> None:
        """Уведомление темы, ответ пользователю, зеркало в ЛС, история general."""
        if not outcome.success:
            await update.message.reply_text(
                outcome.text, reply_markup=self._reply_markup_for_chat(update, state)
            )
            if mode == "general":
                self._append_history(state, update, source_is_dm, "user", user_text)
                self._append_history(state, update, source_is_dm, "assistant", outcome.text)
                self._state_store.set(user_id, state)
            return

        await self._on_card_created(update, context, state, outcome)
        notify_status = await self._notify_card_topic(update, context, state, outcome)
        self._state_store.set(user_id, state)
        final_reply = self._build_executor_report(state, outcome, notify_status)
        preface = str(preface_text or "").strip()
        if preface:
            final_reply = f"{preface}\n\n{final_reply}"

        if (
            outcome.action == "create_card"
            and len(outcome.affected_cards) == 1
            and outcome.card_id
            and self._is_in_saved_card_topic(update, state)
        ):
            card_reply_markup: ReplyKeyboardMarkup | ReplyKeyboardRemove | InlineKeyboardMarkup = (
                ReplyKeyboardRemove()
            )
        elif outcome.action == "create_card" and len(outcome.affected_cards) == 1 and outcome.card_id:
            card_reply_markup = self._card_view_button(outcome.card_id)
        else:
            card_reply_markup = self._reply_markup_for_chat(update, state)

        await update.message.reply_text(final_reply, reply_markup=card_reply_markup)

        if outcome.scope == "board":
            source_chat_id = update.effective_chat.id if update.effective_chat else None
            await self._send_to_general_main_chat(
                context,
                state,
                final_reply,
                skip_chat_id=source_chat_id,
            )
        elif not source_is_dm and not self._is_in_saved_card_topic(update, state):
            try:
                await context.bot.send_message(chat_id=user_id, text=final_reply)
            except Exception:
                logger.exception("Failed to mirror message to DM")

        if mode == "general":
            self._append_history(state, update, source_is_dm, "user", user_text)
            self._append_history(state, update, source_is_dm, "assistant", final_reply)
            self._state_store.set(user_id, state)

    async def handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message or not update.effective_user:
            return
        user_id = update.effective_user.id
        if user_id not in self._allowed_user_ids:
            await update.message.reply_text("Доступ запрещен для этого пользователя.")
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
                await self._reply_with_board_snapshot(update, state)
            except Exception:
                logger.exception("Failed to build board snapshot from text trigger")
                await update.message.reply_text(
                    "Не удалось получить данные доски. Попробуйте еще раз.",
                    reply_markup=self._reply_markup_for_chat(update, state),
                )
            return
        if self._is_show_labels_request(user_text):
            try:
                await self._reply_with_labels_snapshot(update, state)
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
                snapshot, _, lists_list = await self._build_general_snapshot(state)
                llm_context["board_snapshot"] = snapshot
                llm_context["lists"] = lists_list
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
                if mode == "general":
                    self._append_history(state, update, source_is_dm, "user", user_text)
                    self._append_history(state, update, source_is_dm, "assistant", message)
                    self._state_store.set(user_id, state)
                return

            pipeline_trace.add(
                "03_command_from_parse",
                True,
                f"provider={parsed.provider} action={parsed.command.action}",
            )

            if self._is_in_saved_card_topic(update, state) and self._blocked_label_board_admin_in_card_topic(
                parsed.command
            ):
                pipeline_trace.add("04_policy_card_topic", False, "blocked label admin action in card topic")
                block_text = (
                    "Переименование и удаление лейблов доски делаются в общем чате (general). "
                    "В теме карточки можно создать новый лейбл, назначить лейблы этой карте, "
                    "спросить список колонок и лейблов и редактировать саму карточку."
                )
                await update.message.reply_text(
                    block_text, reply_markup=self._reply_markup_for_chat(update, state)
                )
                return
            if self._is_in_saved_card_topic(update, state):
                tries_other = await self._targets_other_card_in_card_topic(parsed.command, state)
                if tries_other:
                    pipeline_trace.add("04_policy_card_topic", False, "command targets another card")
                    current_title = str(state.get("last_card_title") or "").strip()
                    await update.message.reply_text(
                        self._other_card_topic_refusal_message(current_title),
                        reply_markup=self._reply_markup_for_chat(update, state),
                    )
                    return

            if parsed.command.action == "show_card":
                handled = await self._process_show_card_action(
                    update=update,
                    context=context,
                    state=state,
                    command=parsed.command,
                    source_is_dm=source_is_dm,
                )
                if handled:
                    pipeline_trace.add("05_show_card_handled", True, "dedicated handler finished")
                    self._state_store.set(user_id, state)
                    return

            decision = self._dialog.process(parsed.command)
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
                await update.message.reply_text(
                    decision.response_text, reply_markup=reply_markup
                )
                if mode == "general":
                    self._append_history(state, update, source_is_dm, "user", user_text)
                    self._append_history(state, update, source_is_dm, "assistant", decision.response_text)
                    self._state_store.set(user_id, state)
                pipeline_trace.set_outcome("Остановка на диалоге: без исполнителя Planka")
                return

            try:
                self._set_runtime_mode(state, mode)
                pipeline_trace.add("07_executor_start", True, f"action={parsed.command.action}")
                outcome = await self._executor.execute(parsed.command, state)
            except Exception as exc:
                logger.exception("Executor failed")
                pipeline_trace.add("07_executor", False, repr(exc))
                pipeline_trace.set_error("Исполнитель Planka")
                message = (
                    "Ошибка на этапе исполнения команды в Planka. "
                    "LLM ответ сформировала, но исполнитель не смог завершить действие."
                )
                await update.message.reply_text(message, reply_markup=self._reply_markup_for_chat(update, state))
                if mode == "general":
                    self._append_history(state, update, source_is_dm, "user", user_text)
                    self._append_history(state, update, source_is_dm, "assistant", message)
                    self._state_store.set(user_id, state)
                return

            pipeline_trace.add("07_executor", True, getattr(outcome, "text", "")[:200] or "ok")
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
            )
        finally:
            pipeline_trace.write_file()
