"""Getting back a video this bot has already sent.

Telegram keeps it, so a part of it can be cut without asking the platform again.
"""

import asyncio
import logging
import tempfile
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import AiogramError

from src.core.models import ClipInfo, MediaKind, Source
from src.media.cut_file import cut_file
from src.media.pipeline import Attempt
from src.storage.stats import Event
from src.telegram import send
from src.telegram.outgoing import send_entries, send_known, url_key
from src.telegram.reply import Reply
from src.telegram.services import Services

log = logging.getLogger(__name__)


async def fetch_sent(bot: Bot, file_id: str, workdir: Path) -> Path | None:
    """None when Telegram will not give it: bots may fetch up to 20 MB only."""
    path = workdir / "sent.mp4"
    try:
        await bot.download(file_id, destination=path)
    except (AiogramError, OSError) as error:
        log.info("telegram did not return a sent video (%s); downloading it again", error)
        return None
    return path


async def cut_from_sent(reply: Reply, bot: Bot, services: Services,
                         attempt: Attempt, event: Event) -> bool:
    """The part of a video sent before, cut from Telegram's copy. False when
    there is none to cut, and the post has to be fetched."""
    whole = await asyncio.to_thread(services.cache.get, url_key(attempt.url))
    if not whole:
        return False
    kind, file_id = send.read_cache_value(whole)
    if kind is MediaKind.PHOTO:
        await send_known(reply, services, whole, event)
        return True

    with tempfile.TemporaryDirectory(prefix="socialdl-") as workdir:
        source = await fetch_sent(bot, file_id, Path(workdir))
        if source is None:
            return False
        part = await asyncio.to_thread(cut_file, source, attempt.cut, attempt.config)
        if part is None:
            await send_known(reply, services, whole, event)
            return True
        request_key = url_key(attempt.url, attempt.cut)
        info = ClipInfo(key=request_key, title="", items=(part.item,), source=Source.CACHE)
        sent_id, size = await send_entries(reply, services, info, [part])
    event.outcome, event.kind, event.source = "sent", kind.value, Source.CACHE
    event.bytes = size
    if sent_id:
        await asyncio.to_thread(services.cache.put, request_key,
                                send.cache_value(kind, sent_id))
    return True
