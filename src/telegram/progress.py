"""Telegram's "sending video…" line, for as long as the work takes."""

import asyncio
import contextlib
import logging

from aiogram import Bot
from aiogram.enums import ChatAction

log = logging.getLogger(__name__)

# Telegram shows a chat action for about 5 s; repeat it a little sooner.
CHAT_ACTION_REFRESH_SECONDS = 4


@contextlib.asynccontextmanager
async def showing_progress(bot: Bot, chat_id: int):
    """One chat action fades after about 5 s, and an Apify run can take a
    minute; without this the bot looks dead half-way through."""
    async def repeat() -> None:
        while True:
            try:
                await bot.send_chat_action(chat_id, ChatAction.UPLOAD_VIDEO)
            except Exception as error:
                # Cosmetic, never fatal.
                log.debug("chat action failed: %s", error)
            await asyncio.sleep(CHAT_ACTION_REFRESH_SECONDS)

    task = asyncio.create_task(repeat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
