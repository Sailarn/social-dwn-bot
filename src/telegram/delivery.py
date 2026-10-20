"""Turning a link into a reply, and recording what happened."""

import asyncio
import contextlib
import logging
import tempfile
import time
import traceback
from pathlib import Path

from aiogram import Bot
from aiogram.enums import ChatAction
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import Message

from src.core.config import Config
from src.core.errors import ClipRejected, ClipUnavailable, MediaError
from src.core.models import ClipInfo, LinkedItem, Source
from src.core.tracing import start_request
from src.media import linking, links, pipeline
from src.storage.stats import Event
from src.telegram import notify, send
from src.telegram.reply import LOADING_TEXT, Reply, waiting_text
from src.telegram.services import Services

log = logging.getLogger(__name__)

# Telegram shows a chat action for about 5 s; repeat it a little sooner.
CHAT_ACTION_REFRESH_SECONDS = 4

# Telegram answers a flood with a 429 carrying how long to wait. Honour it once;
# a second one means the pacing is wrong, not that we should keep hammering.
FLOOD_RETRY_GRACE_SECONDS = 1


async def with_flood_retry(operation):
    """Telegram's own rate limit, obeyed rather than fought."""
    try:
        return await operation()
    except TelegramRetryAfter as error:
        log.warning("telegram asked for %ss before the next send", error.retry_after)
        await asyncio.sleep(error.retry_after + FLOOD_RETRY_GRACE_SECONDS)
        return await operation()


@contextlib.asynccontextmanager
async def showing_progress(bot: Bot, chat_id: int):
    """Keep "sending video…" on screen for as long as the work takes.

    One chat action fades after about 5 s, and an Apify run can take a minute;
    without this the bot looks dead half-way through.
    """
    async def repeat() -> None:
        while True:
            try:
                await bot.send_chat_action(chat_id, ChatAction.UPLOAD_VIDEO)
            except Exception as error:  # noqa: BLE001 - cosmetic, never fatal
                log.debug("chat action failed: %s", error)
            await asyncio.sleep(CHAT_ACTION_REFRESH_SECONDS)

    task = asyncio.create_task(repeat())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def deliver_clip(
    message: Message,
    bot: Bot,
    config: Config,
    services: Services,
    url: str,
) -> None:
    request_id = start_request()
    started = time.monotonic()
    platform = links.platform_of(url)
    record = {"outcome": "error", "reason": None, "kind": None, "bytes": 0,
              "source": None, "trail": []}

    reply = Reply(message, services.pending)
    try:
        await _run(reply, bot, config, services, url, record)
        await reply.close()
    except MediaError as error:
        record["outcome"] = "rejected" if isinstance(error, ClipRejected) else "unavailable"
        record["reason"] = error.reason
        if isinstance(error, ClipUnavailable):
            # Rejections are normal operation; only unexpected failures are
            # worth a place in the error register.
            await _register(services, platform, error, url, request_id, str(error))
        if error.reason == "site_throttled":
            services.platform_pacer.penalise(platform)
        log.info("[%s] %s: %s", request_id, record["outcome"], error)
        await reply.text(f"⚠️ {error}")
    except Exception as error:  # noqa: BLE001 - last resort, must not kill polling
        record["outcome"], record["reason"] = "error", "unhandled"
        log.exception("[%s] unexpected failure on %s", request_id, url)
        await _register(services, platform, error, url, request_id,
                        traceback.format_exc())
        await reply.text("⚠️ something went wrong, try again")
    finally:
        # Not closing the reply here: a shutdown cancels this mid-way, and the
        # placeholder it leaves is how the next start knows to say so.
        # Storage may be remote: never block the event loop on it.
        await asyncio.to_thread(services.events.record, Event(
            outcome=record["outcome"],
            platform=platform,
            kind=record["kind"],
            reason=record["reason"],
            total_ms=int((time.monotonic() - started) * 1000),
            bytes=record["bytes"],
            source=record["source"],
            tried=",".join(record["trail"]) or None,
            chat_id=message.chat.id,
            chat_title=group_title(message),
            user_id=message.from_user.id if message.from_user else None,
            request_id=request_id,
        ))


def group_title(message: Message) -> str | None:
    """Groups are named in the admin's stats; private chats never are."""
    if message.chat.type == "private":
        return None
    return message.chat.title or str(message.chat.id)


async def _run(reply: Reply, bot, config, services: Services, url, record) -> None:
    url_key = f"url:{links.normalize_url(url)}"
    chat_id = reply.message.chat.id

    # Fast path: the same link already sent. Skips the metadata lookup, the
    # platform's spacing and the queue, which is what makes a repeat post
    # genuinely instant — too quick for a placeholder to be worth posting.
    cached = await asyncio.to_thread(services.cache.get, url_key)
    if cached:
        await services.chat_pacer.wait(chat_id)
        kind = await with_flood_retry(lambda: send.send_cached(reply, cached))
        record.update(outcome="cache_hit", kind=kind.value, source=Source.CACHE)
        return

    # Answered at once, so the link is acknowledged however long the line is.
    await reply.hold(waiting_text(services.queue.ahead()))
    async with services.queue.slot(_pace(services, url)):
        await reply.hold(LOADING_TEXT)
        attempt = pipeline.Attempt(url, config, services.notifier.send)
        record["trail"] = attempt.trail
        async with showing_progress(bot, chat_id):
            await _fetch_and_send(reply, services, attempt, record)


async def _pace(services: Services, url: str) -> None:
    """Space requests to the platform; a throttling one waits out its cooldown."""
    platform = links.platform_of(url)
    waited = await services.platform_pacer.wait(platform)
    if waited:
        log.info("waited %.1fs before asking %s again", waited, platform)


async def _fetch_and_send(reply: Reply, services: Services, attempt: pipeline.Attempt,
                          record) -> None:
    url_key = f"url:{links.normalize_url(attempt.url)}"
    cache = services.cache
    info = await attempt.resolve()
    record.update(kind=info.kind.value, source=info.source)

    # Slower path: a different URL for something already sent.
    cached = await asyncio.to_thread(cache.get, info.key)
    if cached:
        await asyncio.to_thread(cache.put, url_key, cached)
        await services.chat_pacer.wait(reply.message.chat.id)
        await with_flood_retry(lambda: send.send_cached(reply, cached))
        record.update(outcome="cache_hit", source=Source.CACHE)
        return

    info, file_id, size = await _download_and_send(reply, services, attempt, info)
    record.update(outcome="sent", bytes=size, source=info.source)
    if file_id:
        value = send.cache_value(info.kind, file_id)
        await asyncio.to_thread(cache.put, info.key, value)
        await asyncio.to_thread(cache.put, url_key, value)


async def _download_and_send(
    reply: Reply, services: Services, attempt: pipeline.Attempt, info: ClipInfo
) -> tuple[ClipInfo, str | None, int]:
    """Send every item in the post, and report what was sent: the info it really
    came from, the file_id and the size.

    Telegram fetches qualifying links itself, which skips a download and an
    upload through a small host. If it cannot, the files go the ordinary way.
    """
    linked = await asyncio.to_thread(linking.link_items, info)
    if linked:
        try:
            return (info, *await _send(reply, services, info, linked))
        except TelegramBadRequest as error:
            log.info("telegram could not fetch %s by url (%s); uploading it instead",
                     info.key, error)

    with tempfile.TemporaryDirectory(prefix="socialdl-") as workdir:
        info, downloaded = await attempt.download(info, Path(workdir))
        return (info, *await _send(reply, services, info, downloaded))


async def _send(reply: Reply, services: Services, info: ClipInfo,
                entries: list[send.Sendable]) -> tuple[str | None, int]:
    size = sum(entry.size for entry in entries)
    log.info("sending %s (%s, %d item(s), %d bytes%s)", info.key, info.kind.value,
             len(entries), size, ", by url" if isinstance(entries[0], LinkedItem) else "")
    await services.chat_pacer.wait(reply.message.chat.id)
    if len(entries) > 1:
        await with_flood_retry(lambda: send.send_album(reply, entries))
        return None, size
    return await with_flood_retry(lambda: send.send_one(reply, entries[0])), size


async def _register(services: Services, platform: str, error: Exception,
                    url: str, request_id: str, detail: str) -> None:
    fingerprint, is_new = await asyncio.to_thread(
        services.events.record_error,
        platform=platform,
        error_type=type(error).__name__,
        message=str(error),
        url=url,
        detail=detail,
        request_id=request_id,
    )
    if not is_new:
        return
    # Only the first occurrence alerts, so a broken platform is one message
    # rather than one per affected post.
    log.warning("[%s] new unique error %s: %s", request_id, fingerprint, error)
    await services.notifier.send(
        notify.new_error_alert(fingerprint, platform, str(error)))
