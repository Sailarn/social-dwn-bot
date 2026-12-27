"""The bot's one answer to a link.

A slow download used to mean a minute of silence, then the video. Now the
answer appears at once, as a placeholder replying to the link, and becomes the
media — or the error — when it is ready. Telegram can turn a text message into a
photo or a video but not into an album, so an album is sent fresh and the
placeholder deleted.

The placeholder is cosmetic: if it cannot be posted or edited, the answer is
sent as an ordinary reply, exactly as before placeholders existed.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.types import InputMediaPhoto, InputMediaVideo, Message

from src.storage.pending import PendingReplies

log = logging.getLogger(__name__)

LOADING_TEXT = "⏳ loading…"
NEXT_UP_TEXT = "⏳ queued, next up"
RESTARTED_TEXT = "⚠️ the bot restarted before this was done, send the link again"

# What Telegram says when the placeholder is no longer there to edit: someone
# deleted it, or it is somehow not ours to change.
_GONE_MARKERS = ("message to edit not found", "message can't be edited")

# What it says when an edit we had no answer to was made after all: the same edit
# again changes nothing, and a message that became media has no text to edit.
_ALREADY_ANSWERED_MARKERS = ("message is not modified",
                             "there is no text in the message to edit")


def waiting_text(ahead: int | None) -> str:
    if ahead is None:
        return LOADING_TEXT
    if ahead == 0:
        return NEXT_UP_TEXT
    return f"⏳ queued, {ahead} ahead"


class Reply:
    def __init__(self, message: Message, pending: PendingReplies):
        self.message = message
        self._pending = pending
        self._placeholder: Message | None = None
        self._shown: str | None = None

    async def hold(self, text: str) -> None:
        """Show `text` until the answer is ready: post it, or edit it in."""
        if text == self._shown:
            return
        try:
            if self._placeholder is None:
                self._placeholder = await self.message.reply(text)
                await asyncio.to_thread(self._pending.add, self.message.chat.id,
                                        self._placeholder.message_id)
            else:
                await self._placeholder.edit_text(text)
            self._shown = text
        except Exception as error:  # noqa: BLE001 - cosmetic, never fatal
            log.debug("placeholder not shown: %s", error)

    async def text(self, text: str) -> None:
        if not await self._replace(lambda placeholder: placeholder.edit_text(text)):
            await self.message.reply(text)

    async def video(self, media, **details) -> Message:
        edited = await self._replace(lambda placeholder: placeholder.edit_media(
            InputMediaVideo(media=media, **details)))
        return edited or await self.message.reply_video(media, **details)

    async def photo(self, media, **details) -> Message:
        edited = await self._replace(lambda placeholder: placeholder.edit_media(
            InputMediaPhoto(media=media, **details)))
        return edited or await self.message.reply_photo(media, **details)

    async def album(self, media: list) -> None:
        await self.message.reply_media_group(media)
        await self.close()

    async def close(self) -> None:
        """However the work ended, leave no placeholder behind."""
        if self._placeholder is None:
            return
        try:
            await self._placeholder.delete()
        except Exception as error:  # noqa: BLE001 - cosmetic, never fatal
            log.debug("placeholder not deleted: %s", error)
        await self._forget()

    async def _replace(self, edit: Callable[[Message], Awaitable]):
        """The placeholder edited into the answer, or None if there is none.

        Any other refusal is raised: an unfetchable URL must reach the caller,
        which uploads the file instead, into the same placeholder.
        """
        if self._placeholder is None:
            return None
        try:
            edited = await self._edit(edit)
        except TelegramBadRequest as error:
            refusal = error.message.lower()
            if any(marker in refusal for marker in _ALREADY_ANSWERED_MARKERS):
                log.info("the placeholder was already answered (%s)", error.message)
                edited = self._placeholder
            elif any(marker in refusal for marker in _GONE_MARKERS):
                log.info("placeholder is gone (%s); replying afresh", error.message)
                edited = None
            else:
                raise
        await self._forget()
        return edited

    async def _edit(self, edit: Callable[[Message], Awaitable]):
        """Repeated once if Telegram does not answer: the same edit twice leaves one
        message. A fresh reply has no such second try, as it could arrive twice."""
        try:
            return await edit(self._placeholder)
        except TelegramNetworkError as error:
            log.warning("no answer to an edit (%s); repeating it", error.message)
            return await edit(self._placeholder)

    async def _forget(self) -> None:
        placeholder, self._placeholder = self._placeholder, None
        await asyncio.to_thread(self._pending.remove, self.message.chat.id,
                                placeholder.message_id)


async def abandon_leftovers(bot: Bot, pending: PendingReplies) -> int:
    """Placeholders whose work died with the previous process.

    Telegram has already handed over those updates, so the links cannot be
    picked up again; the most the bot can do is say they were dropped.
    """
    leftovers = await asyncio.to_thread(pending.take_all)
    for chat_id, message_id in leftovers:
        try:
            await bot.edit_message_text(RESTARTED_TEXT, chat_id=chat_id,
                                        message_id=message_id)
        except Exception as error:  # noqa: BLE001 - one bad row must not stop startup
            log.info("could not update placeholder %s in %s: %s",
                     message_id, chat_id, error)
    return len(leftovers)
