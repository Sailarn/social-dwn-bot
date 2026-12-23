"""Putting media into a chat."""

import asyncio
import logging

from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import FSInputFile
from aiogram.utils.media_group import MediaGroupBuilder

from src.core.models import DownloadedItem, LinkedItem, MediaKind
from src.telegram.reply import Reply

log = logging.getLogger(__name__)

# Cached values carry the media kind so a cache hit can be sent without
# re-fetching metadata to find out what it is.
CACHE_VALUE_SEPARATOR = "|"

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


def cache_value(kind: MediaKind, file_id: str) -> str:
    return f"{kind.value}{CACHE_VALUE_SEPARATOR}{file_id}"


def read_cache_value(cached: str) -> tuple[MediaKind, str]:
    kind, separator, file_id = cached.partition(CACHE_VALUE_SEPARATOR)
    if not separator:
        # Rows written before photos existed are bare video file_ids.
        return MediaKind.VIDEO, cached
    return (MediaKind.PHOTO if kind == MediaKind.PHOTO.value else MediaKind.VIDEO), file_id


async def send_cached(reply: Reply, cached: str) -> MediaKind:
    kind, file_id = read_cache_value(cached)
    if kind is MediaKind.PHOTO:
        await reply.photo(file_id)
        return MediaKind.PHOTO
    await reply.video(file_id, supports_streaming=True)
    return MediaKind.VIDEO


Sendable = DownloadedItem | LinkedItem


def _input(entry: Sendable) -> FSInputFile | str:
    """A file we upload, or a URL Telegram fetches itself."""
    if isinstance(entry, LinkedItem):
        return entry.url
    return FSInputFile(entry.path)


def missing_note(sent: int, total: int) -> str | None:
    """A caption rather than a message of its own: it stays with the album."""
    if sent >= total:
        return None
    return f"⚠️ sent {sent} of {total}, the rest failed to download"


async def send_one(reply: Reply, entry: Sendable,
                   caption: str | None = None) -> str | None:
    """A single-media post keeps the richer video treatment."""
    item = entry.item
    if not item.is_video:
        sent = await reply.photo(_input(entry), caption=caption)
        return sent.photo[-1].file_id if sent.photo else None

    sent = await reply.video(
        _input(entry),
        duration=item.duration_seconds or None,
        width=item.width or None,
        height=item.height or None,
        supports_streaming=True,
        caption=caption,
    )
    return sent.video.file_id if sent.video else None


async def send_album(reply: Reply, entries: list[Sendable],
                     caption: str | None = None) -> None:
    """Telegram media groups mix photos and videos, so a carousel arrives whole.

    Each item gets its own file_id, so albums are sent but not cached.
    """
    album = MediaGroupBuilder(caption=caption)
    for entry in entries:
        media = _input(entry)
        if entry.item.is_video:
            album.add_video(media=media)
        else:
            album.add_photo(media=media)
    await reply.album(album.build())
