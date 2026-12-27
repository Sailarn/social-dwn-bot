"""Turning a link into a reply, and recording what happened."""

import asyncio
import logging
import tempfile
import time
import traceback
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.types import Message

from src.core.config import Config
from src.core.errors import ClipRejected, ClipUnavailable, MediaError
from src.core.models import ClipInfo
from src.core.retry import THROTTLED
from src.core.tracing import start_request
from src.media import linking, links, pipeline
from src.media.cut import Cut
from src.storage.stats import Event
from src.telegram import error_register, send
from src.telegram.outgoing import send_entries, send_known, url_key
from src.telegram.progress import showing_progress
from src.telegram.reply import LOADING_TEXT, Reply, waiting_text
from src.telegram.sent_video import cut_from_sent
from src.telegram.services import Services

log = logging.getLogger(__name__)

UNANSWERED_TEXT = ("⚠️ Telegram is slow right now, the post may still appear. "
                   "If it does not, send the link again")

async def deliver_clip(
    message: Message,
    bot: Bot,
    config: Config,
    services: Services,
    url: str,
    cut: Cut | None = None,
) -> None:
    request_id = start_request()
    started = time.monotonic()
    attempt = pipeline.Attempt(url, config, services.notifier.send, cut)
    event = Event(
        outcome="error",
        platform=links.platform_of(url),
        chat_id=message.chat.id,
        chat_title=group_title(message),
        user_id=message.from_user.id if message.from_user else None,
        request_id=request_id,
    )

    reply = Reply(message, services.pending)
    try:
        await _run(reply, bot, services, attempt, event)
        await reply.close()
    except MediaError as error:
        event.outcome = "rejected" if isinstance(error, ClipRejected) else "unavailable"
        event.reason = error.reason
        if isinstance(error, ClipUnavailable):
            # Rejections are normal operation; only unexpected failures are
            # worth a place in the error register.
            await error_register.register(services, error, platform=event.platform,
                                          url=url, detail=str(error))
        if error.reason == THROTTLED:
            services.platform_pacer.penalise(event.platform)
        log.info("%s: %s", event.outcome, error)
        await reply.text(f"⚠️ {error}")
    except Exception as error:
        # Last resort: one bad post must not kill polling.
        unanswered = isinstance(error, TelegramNetworkError)
        event.outcome = "error"
        event.reason = "telegram_unanswered" if unanswered else "unhandled"
        log.exception("unexpected failure on %s", url)
        await error_register.register(services, error, platform=event.platform,
                                      url=url, detail=traceback.format_exc())
        await reply.text(UNANSWERED_TEXT if unanswered
                         else "⚠️ something went wrong, try again")
    finally:
        # Not closing the reply here: a shutdown cancels this mid-way, and the
        # placeholder it leaves is how the next start knows to say so.
        event.total_ms = int((time.monotonic() - started) * 1000)
        event.tried = ",".join(attempt.trail) or None
        # Storage may be remote: never block the event loop on it.
        await asyncio.to_thread(services.events.record, event)


def group_title(message: Message) -> str | None:
    """Groups are named in the admin's stats; private chats never are."""
    if message.chat.type == "private":
        return None
    return message.chat.title or str(message.chat.id)


async def _run(reply: Reply, bot: Bot, services: Services, attempt: pipeline.Attempt,
               event: Event) -> None:
    request_key = url_key(attempt.url, attempt.cut)

    # Fast path: the same link already sent. Skips the metadata lookup, the
    # platform's spacing and the queue, which is what makes a repeat post
    # genuinely instant — too quick for a placeholder to be worth posting.
    cached = await asyncio.to_thread(services.cache.get, request_key)
    if cached:
        await send_known(reply, services, cached, event)
        return

    # Answered at once, so the link is acknowledged however long the line is.
    await reply.hold(waiting_text(services.queue.ahead()))
    async with services.queue.slot(_pace(services, attempt.url)):
        await reply.hold(LOADING_TEXT)
        async with showing_progress(bot, reply.message.chat.id):
            if attempt.cut and await cut_from_sent(reply, bot, services, attempt, event):
                return
            await _fetch_and_send(reply, services, attempt, event)


async def _pace(services: Services, url: str) -> None:
    """Space requests to the platform; a throttling one waits out its cooldown."""
    platform = links.platform_of(url)
    waited = await services.platform_pacer.wait(platform)
    if waited:
        log.info("waited %.1fs before asking %s again", waited, platform)


async def _fetch_and_send(reply: Reply, services: Services, attempt: pipeline.Attempt,
                          event: Event) -> None:
    request_key = url_key(attempt.url, attempt.cut)
    cache = services.cache
    info = await attempt.resolve()
    clip_key = info.key + (attempt.cut.key if attempt.cut else "")
    event.kind, event.source = info.kind.value, info.source

    # Slower path: a different URL for something already sent. Not for an album:
    # none is cached, and its key can be that of a clip sent from another post.
    cached = None if info.is_album else await asyncio.to_thread(cache.get, clip_key)
    if cached:
        await asyncio.to_thread(cache.put, request_key, cached)
        await send_known(reply, services, cached, event)
        return

    info, file_id, size = await _download_and_send(reply, services, attempt, info)
    event.outcome, event.bytes, event.source = "sent", size, info.source
    # An album cut down to one item has a file_id too; the post is not that item.
    if file_id and not info.is_album:
        value = send.cache_value(info.kind, file_id)
        await asyncio.to_thread(cache.put, clip_key, value)
        await asyncio.to_thread(cache.put, request_key, value)


async def _download_and_send(
    reply: Reply, services: Services, attempt: pipeline.Attempt, info: ClipInfo
) -> tuple[ClipInfo, str | None, int]:
    """Send every item in the post, and report what was sent: the info it really
    came from, the file_id and the size.

    Telegram fetches qualifying links itself, which skips a download and an
    upload through a small host. If it cannot, the files go the ordinary way.
    """
    linked = None if attempt.cut else await asyncio.to_thread(linking.link_items, info)
    if linked:
        try:
            return (info, *await send_entries(reply, services, info, linked))
        except TelegramBadRequest as error:
            log.info("telegram could not fetch %s by url (%s); uploading it instead",
                     info.key, error)

    with tempfile.TemporaryDirectory(prefix="socialdl-") as workdir:
        info, downloaded = await attempt.download(info, Path(workdir))
        return (info, *await send_entries(reply, services, info, downloaded))
