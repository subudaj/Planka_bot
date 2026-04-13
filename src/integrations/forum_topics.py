from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from src.planka.client import PlankaClient

from telegram import Bot, Chat, ForumTopic
from telegram import InlineKeyboardMarkup
from telegram.error import BadRequest, Forbidden

logger = logging.getLogger(__name__)

FORUM_STATE_KEY = "forum_topics"


@dataclass
class TopicRouting:
    group_id: int
    topic_id: int
    topic_url: str
    topic_name: str


def is_forum_chat(chat: Chat) -> bool:
    return chat.type == Chat.SUPERGROUP and bool(getattr(chat, "is_forum", False))


def build_topic_name(card_title: str, with_timestamp: bool = True) -> str:
    cleaned = (card_title or "Без названия").strip()
    short = cleaned[:80]
    if not with_timestamp:
        return short
    timestamp = datetime.now().strftime("%d.%m %H:%M")
    return f"{short} | {timestamp}"


def build_topic_url(group_id: int, topic_id: int) -> str:
    group = str(group_id)
    if group.startswith("-100"):
        group = group[4:]
    return f"https://t.me/c/{group}/{topic_id}"


def build_group_setup_instruction_text() -> str:
    return (
        "Как подключить рабочую группу:\n\n"
        "1) Создайте группу в Telegram.\n"
        "2) Добавьте в нее этого бота.\n"
        "3) Назначьте бота администратором и разрешите ему создавать Темы.\n"
        "4) Включите в группе режим Темы.\n\n"
        "5) Управляйте доской из General группы.\n\n"
        "После этого бот будет создавать отдельную тему под каждую новую карточку."
    )


def build_group_workflow_instruction_text() -> str:
    return (
        "Группа подключена. Как теперь удобно работать:\n\n"
        "• General = общий режим бота. Здесь видно все карточки сразу, удобно создавать новые карточки и запускать навигацию по спискам.\n"
        "• Темы = рабочие ветки по карточкам. Одна тема = одна карточка.\n"
        "• Все изменения по карточке приходят в ее тему: комментарии, чек-листы, переносы, обновления и удаление.\n\n"
        "Итог: в General управляете доской целиком, а детали каждой карточки ведете в ее теме."
    )


def _ensure_forum_state(state: dict[str, Any]) -> dict[str, Any]:
    forum = state.get(FORUM_STATE_KEY)
    if not isinstance(forum, dict):
        forum = {}
        state[FORUM_STATE_KEY] = forum
    if "last_used_group_id" not in forum:
        forum["last_used_group_id"] = None
    if "card_topics" not in forum or not isinstance(forum.get("card_topics"), dict):
        forum["card_topics"] = {}
    return forum


def set_last_used_group_id(state: dict[str, Any], group_id: int) -> None:
    forum = _ensure_forum_state(state)
    forum["last_used_group_id"] = int(group_id)


def get_last_used_group_id(state: dict[str, Any]) -> int | None:
    forum = _ensure_forum_state(state)
    value = forum.get("last_used_group_id")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _telegram_error_suggests_gone_chat(message: str) -> bool:
    m = (message or "").lower()
    return (
        "chat not found" in m
        or "group chat was deactivated" in m
        or "supergroup" in m and "deactivated" in m
    )


def reset_forum_connection_state(state: dict[str, Any]) -> None:
    """Сбрасывает привязку к супергруппе с темами и флаги подсказки о подключении."""
    forum = _ensure_forum_state(state)
    forum["last_used_group_id"] = None
    forum["card_topics"] = {}
    state["show_group_setup_button"] = True
    state["group_prompt_sent"] = False
    state["group_workflow_intro_sent"] = False


async def clear_forum_group_if_invalid(bot: Bot, state: dict[str, Any]) -> bool:
    """
    Если сохранённая группа недоступна или больше не супергруппа с темами — очищает состояние.
    Возвращает True, если состояние было сброшено.
    """
    gid = get_last_used_group_id(state)
    if not gid:
        return False
    try:
        chat = await bot.get_chat(gid)
    except BadRequest as exc:
        if _telegram_error_suggests_gone_chat(str(exc)):
            logger.warning("Saved forum group %s is gone or invalid: %s", gid, exc)
            reset_forum_connection_state(state)
            return True
        logger.warning("Cannot verify saved forum group %s: %s", gid, exc)
        return False
    except Forbidden as exc:
        logger.warning("Bot has no access to saved forum group %s: %s", gid, exc)
        reset_forum_connection_state(state)
        return True
    except Exception as exc:
        logger.warning("Cannot verify saved forum group %s: %s", gid, exc)
        return False
    if not is_forum_chat(chat):
        logger.info("Saved chat %s is not a forum supergroup anymore", gid)
        reset_forum_connection_state(state)
        return True
    return False


def save_card_topic_routing(state: dict[str, Any], card_id: str, routing: TopicRouting) -> None:
    forum = _ensure_forum_state(state)
    forum["card_topics"][str(card_id)] = {
        "group_id": routing.group_id,
        "topic_id": routing.topic_id,
        "topic_url": routing.topic_url,
        "topic_name": routing.topic_name,
    }


def get_card_topic_routing(state: dict[str, Any], card_id: str) -> TopicRouting | None:
    forum = _ensure_forum_state(state)
    row = forum["card_topics"].get(str(card_id))
    if not isinstance(row, dict):
        return None
    try:
        group_id = int(row["group_id"])
        topic_id = int(row["topic_id"])
    except (TypeError, ValueError, KeyError):
        return None
    topic_url = str(row.get("topic_url") or build_topic_url(group_id, topic_id))
    topic_name = str(row.get("topic_name") or "Карточка")
    return TopicRouting(group_id=group_id, topic_id=topic_id, topic_url=topic_url, topic_name=topic_name)


def delete_card_topic_routing(state: dict[str, Any], card_id: str) -> None:
    forum = _ensure_forum_state(state)
    forum["card_topics"].pop(str(card_id), None)


async def remember_forum_group_from_chat(bot: Bot, state: dict[str, Any], source_chat_id: int) -> bool:
    try:
        chat = await bot.get_chat(source_chat_id)
    except Exception as exc:
        logger.debug("Cannot inspect chat %s: %s", source_chat_id, exc)
        return False
    if is_forum_chat(chat):
        set_last_used_group_id(state, source_chat_id)
        return True
    return False


async def ensure_card_topic_routing(
    *,
    bot: Bot,
    state: dict[str, Any],
    card_id: str,
    card_title: str,
    source_chat_id: int | None = None,
) -> TopicRouting | None:
    existing = get_card_topic_routing(state, card_id)
    if existing:
        return existing

    if source_chat_id is not None:
        await remember_forum_group_from_chat(bot, state, source_chat_id)
    group_id = get_last_used_group_id(state)
    if not group_id:
        return None

    try:
        chat = await bot.get_chat(group_id)
    except BadRequest as exc:
        if _telegram_error_suggests_gone_chat(str(exc)):
            logger.warning("Saved forum group %s is gone or invalid: %s", group_id, exc)
            reset_forum_connection_state(state)
        else:
            logger.warning("Cannot access saved forum group %s: %s", group_id, exc)
        return None
    except Forbidden as exc:
        logger.warning("Bot has no access to saved forum group %s: %s", group_id, exc)
        reset_forum_connection_state(state)
        return None
    except Exception as exc:
        logger.warning("Cannot access saved forum group %s: %s", group_id, exc)
        return None
    if not is_forum_chat(chat):
        logger.info("Saved chat %s is not a forum supergroup anymore", group_id)
        reset_forum_connection_state(state)
        return None

    topic_name = build_topic_name(card_title)
    try:
        topic: ForumTopic = await bot.create_forum_topic(chat_id=group_id, name=topic_name)
    except Exception as exc:
        logger.warning("Cannot create topic in %s: %s", group_id, exc)
        return None

    routing = TopicRouting(
        group_id=group_id,
        topic_id=topic.message_thread_id,
        topic_url=build_topic_url(group_id, topic.message_thread_id),
        topic_name=topic_name,
    )
    save_card_topic_routing(state, card_id, routing)
    return routing


async def backfill_missing_card_topics(
    *,
    bot: Bot,
    state: dict[str, Any],
    planka: PlankaClient,
    delay_between_topics: float = 0.35,
    persist: Callable[[], Awaitable[None]] | None = None,
) -> tuple[int, int, int, int]:
    """
    Для всех карточек на доске без сохранённой привязки к теме — создаёт темы в текущей рабочей группе.
    Возвращает (создано, пропущено_уже_есть, не_удалось, всего_карточек_на_доске).
    """
    if get_last_used_group_id(state) is None:
        return 0, 0, 0, 0
    cards = await planka.get_all_cards_on_board()
    if not cards:
        return 0, 0, 0, 0
    created = 0
    skipped = 0
    failed = 0
    for card in cards:
        raw_id = card.get("id")
        if raw_id is None:
            continue
        cid = str(raw_id)
        if get_card_topic_routing(state, cid):
            skipped += 1
            continue
        title = str(card.get("name") or "").strip() or "Без названия"
        routing = await ensure_card_topic_routing(
            bot=bot,
            state=state,
            card_id=cid,
            card_title=title,
            source_chat_id=None,
        )
        if routing:
            created += 1
            if persist:
                try:
                    await persist()
                except Exception:
                    logger.exception("Persist after backfill topic for card %s", cid)
        else:
            failed += 1
        if delay_between_topics > 0:
            await asyncio.sleep(delay_between_topics)
    total = len(cards)
    logger.info(
        "backfill_missing_card_topics: total_cards=%s created=%s skipped=%s failed=%s",
        total,
        created,
        skipped,
        failed,
    )
    return created, skipped, failed, total


async def send_to_card_topic(
    bot: Bot,
    routing: TopicRouting,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    try:
        await bot.send_message(
            chat_id=routing.group_id,
            message_thread_id=routing.topic_id,
            text=text,
            reply_markup=reply_markup,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Cannot send message to forum topic group=%s topic=%s: %s",
            routing.group_id,
            routing.topic_id,
            exc,
        )
        return False


async def close_card_topic(bot: Bot, routing: TopicRouting) -> bool:
    try:
        await bot.close_forum_topic(chat_id=routing.group_id, message_thread_id=routing.topic_id)
        return True
    except Exception as exc:
        logger.warning(
            "Cannot close forum topic group=%s topic=%s: %s",
            routing.group_id,
            routing.topic_id,
            exc,
        )
        return False


async def sync_topic_title_with_card(
    *,
    bot: Bot,
    state: dict[str, Any],
    card_id: str,
    routing: TopicRouting,
    card_title: str,
) -> bool:
    new_name = build_topic_name(card_title, with_timestamp=False)
    if not new_name:
        return False
    try:
        await bot.edit_forum_topic(
            chat_id=routing.group_id,
            message_thread_id=routing.topic_id,
            name=new_name,
        )
    except Exception as exc:
        logger.warning(
            "Cannot rename forum topic group=%s topic=%s: %s",
            routing.group_id,
            routing.topic_id,
            exc,
        )
        return False
    updated = TopicRouting(
        group_id=routing.group_id,
        topic_id=routing.topic_id,
        topic_url=routing.topic_url,
        topic_name=new_name,
    )
    save_card_topic_routing(state, card_id, updated)
    return True
