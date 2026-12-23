"""Sending within the chat's pace, and what a sent post is remembered as."""

import logging

from src.core.models import ClipInfo, LinkedItem, Source
from src.media import links
from src.media.cut import Cut
from src.storage.stats import Event
from src.telegram import send
from src.telegram.reply import Reply
from src.telegram.services import Services

log = logging.getLogger(__name__)


def url_key(url: str, cut: Cut | None = None) -> str:
    return f"url:{links.normalize_url(url)}{cut.key if cut else ''}"


async def send_known(reply: Reply, services: Services, cached: str,
                       event: Event) -> None:
    await services.chat_pacer.wait(reply.message.chat.id)
    kind = await send.with_flood_retry(lambda: send.send_cached(reply, cached))
    event.outcome, event.kind, event.source = "cache_hit", kind.value, Source.CACHE


async def send_entries(reply: Reply, services: Services, info: ClipInfo,
                entries: list[send.Sendable]) -> tuple[str | None, int]:
    size = sum(entry.size for entry in entries)
    log.info("sending %s (%s, %d item(s), %d bytes%s)", info.key, info.kind.value,
             len(entries), size, ", by url" if isinstance(entries[0], LinkedItem) else "")
    await services.chat_pacer.wait(reply.message.chat.id)
    note = send.missing_note(len(entries), len(info.items))
    if len(entries) > 1:
        await send.with_flood_retry(lambda: send.send_album(reply, entries, note))
        return None, size
    return await send.with_flood_retry(
        lambda: send.send_one(reply, entries[0], note)), size
