"""Which messages the bot reacts to, and who is allowed to make it react."""

import asyncio
import logging

from aiogram import Bot, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import Message

from src.core.config import Config
from src.media.cut import find_cut
from src.media.links import find_supported_link, platform_of
from src.storage.ratelimit import RateLimiter
from src.storage.stats import Event
from src.telegram.delivery import deliver_clip, group_title
from src.telegram.services import Services

log = logging.getLogger(__name__)
router = Router()

HELP_TEXT = (
    "Post an Instagram, X or TikTok link and I'll reply with the video — "
    "or the photo, if the post is an image.\n\n"
    "For a part of a video, add its start and end after the link: "
    "0 5 is the first 5 seconds, 1:10 1:25 is 15 seconds from 1:10."
)


@router.message(CommandStart())
@router.message(Command("help"))
async def handle_help(message: Message) -> None:
    await message.reply(HELP_TEXT)


@router.message(Command("chatid"))
async def handle_chat_id(message: Message, config: Config) -> None:
    """Prints the current chat's id, which is what ALLOWED_CHAT_IDS wants."""
    if message.from_user is None or not config.is_allowed(
        message.from_user.id, message.chat.id
    ):
        return
    await message.reply(
        f"chat id: <code>{message.chat.id}</code>\n"
        f"your id: <code>{message.from_user.id}</code>",
        parse_mode="HTML",
    )


@router.message()
async def handle_possible_link(
    message: Message,
    bot: Bot,
    config: Config,
    services: Services,
    rate_limiter: RateLimiter,
) -> None:
    text = message.text or message.caption or ""
    url = find_supported_link(text)
    if url is None:
        return
    if message.from_user is None or not config.is_allowed(
        message.from_user.id, message.chat.id
    ):
        return

    if not rate_limiter.allow(message.from_user.id):
        wait_minutes = max(rate_limiter.seconds_until_free(message.from_user.id) // 60, 1)
        await asyncio.to_thread(services.events.record, Event(
            outcome="rate_limited", reason="rate_limited",
            platform=platform_of(url),
            chat_id=message.chat.id, user_id=message.from_user.id,
            chat_title=group_title(message),
        ))
        await message.reply(f"⚠️ rate limit reached, try again in {wait_minutes} min")
        return

    await deliver_clip(message, bot, config, services, url, find_cut(text))
