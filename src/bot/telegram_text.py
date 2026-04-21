"""Ограничение Telegram Bot API на длину одного текстового сообщения и отправка чанками."""

from __future__ import annotations

from typing import Any

from telegram import Message, Update
from telegram.ext import ContextTypes

# https://core.telegram.org/bots/api
TELEGRAM_MAX_MESSAGE_LENGTH = 4096


def split_telegram_text_chunks(text: str, max_len: int = TELEGRAM_MAX_MESSAGE_LENGTH) -> list[str]:
    """Делит текст на части не длиннее max_len, по возможности по переводу строки."""
    if max_len < 256:
        max_len = TELEGRAM_MAX_MESSAGE_LENGTH
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + max_len, n)
        if end < n:
            cut = text.rfind("\n", start, end)
            if cut > start + max_len // 2:
                end = cut + 1
        piece = text[start:end].strip("\n")
        if piece:
            chunks.append(piece)
        start = end
    return chunks if chunks else [text[:max_len]]


async def send_text_in_telegram_limit(
    *,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    reply_markup: Any = None,
    parse_mode: str | None = None,
    disable_web_page_preview: bool | None = None,
    reply_to_message: Message | None = None,
) -> None:
    """
    Отправляет текст, при необходимости разбивая на несколько сообщений.
    reply_markup — только на последнем фрагменте.
    """
    chunks = split_telegram_text_chunks(text)
    chat = update.effective_chat
    if not chat:
        return
    chat_id = chat.id
    bot = context.bot
    extra: dict[str, Any] = {}
    if parse_mode is not None:
        extra["parse_mode"] = parse_mode
    if disable_web_page_preview is not None:
        extra["disable_web_page_preview"] = disable_web_page_preview

    for i, part in enumerate(chunks):
        is_last = i == len(chunks) - 1
        mk = reply_markup if is_last else None
        if i == 0 and reply_to_message is not None:
            await reply_to_message.reply_text(part, reply_markup=mk, **extra)
        elif i == 0:
            await bot.send_message(chat_id=chat_id, text=part, reply_markup=mk, **extra)
        else:
            await bot.send_message(chat_id=chat_id, text=part, reply_markup=mk, **extra)
