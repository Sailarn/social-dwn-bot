"""Stand-ins for the two network edges.

Shared by the test suite and `scripts/loadtest.py`, so both drive the real code
without reaching Instagram, TikTok, X or Telegram.
"""

import asyncio
import itertools
import shutil
import time
from pathlib import Path
from urllib.parse import urlparse

from aiogram.types import InputMediaVideo

from src.core.models import ClipInfo, DownloadedItem, MediaItem, MediaKind
from src.core.pacing import Pacer, PlatformPacer
from src.core.queueing import DownloadQueue
from src.storage.cache import FileIdCache
from src.storage.database import Database
from src.storage.pending import PendingReplies
from src.storage.stats import EventLog
from src.telegram.services import Services


class FakeSent:
    def __init__(self, file_id: str):
        self.video = type("V", (), {"file_id": file_id})()
        self.photo = [type("P", (), {"file_id": file_id})()]


class FakeTextReply:
    """A text message the bot sent, which it may later edit or delete."""

    _ids = itertools.count(1)
    video = photo = None

    def __init__(self, parent: "FakeMessage", text: str):
        self.parent = parent
        self.message_id = next(self._ids)
        self.text: str | None = text
        self.texts = [text]
        self.deleted = False

    async def edit_text(self, text, **kwargs):
        self.text = text
        self.texts.append(text)
        return self

    async def edit_media(self, media, **kwargs):
        """It stops being text: the media is counted like any other send."""
        self.text = None
        if isinstance(media, InputMediaVideo):
            return await self.parent.reply_video(media.media, caption=media.caption)
        return await self.parent.reply_photo(media.media, caption=media.caption)

    async def delete(self):
        self.deleted = True


class FakeMessage:
    """Records what would have been sent, and to whom.

    `replies` is the text left on screen: a placeholder edited into media or
    deleted is not there; one edited into an error is.
    """

    def __init__(self, chat_id: int = -100, user_id: int = 1, text: str = ""):
        # Telegram's convention: groups have negative ids.
        self.chat = type("C", (), {
            "id": chat_id,
            "type": "private" if chat_id > 0 else "supergroup",
            "title": None if chat_id > 0 else f"Group {chat_id}",
        })()
        self.from_user = type("U", (), {"id": user_id})()
        self.text = text
        self.caption = None
        self.texts: list[FakeTextReply] = []
        self.videos: list = []
        self.photos: list = []
        self.albums: list = []
        self.captions: list[str | None] = []   # of single photos and videos

    @property
    def sends(self) -> int:
        return len(self.videos) + len(self.photos) + len(self.albums)

    @property
    def replies(self) -> list[str]:
        return [reply.text for reply in self.texts
                if reply.text is not None and not reply.deleted]

    @property
    def placeholders(self) -> list[list[str]]:
        """Every text each reply showed, in order."""
        return [reply.texts for reply in self.texts]

    async def reply(self, text, **kwargs):
        reply = FakeTextReply(self, text)
        self.texts.append(reply)
        return reply

    async def reply_video(self, media, **kwargs):
        self.videos.append(media)
        self.captions.append(kwargs.get("caption"))
        return FakeSent("VIDEOID")

    async def reply_photo(self, media, **kwargs):
        self.photos.append(media)
        self.captions.append(kwargs.get("caption"))
        return FakeSent("PHOTOID")

    async def reply_media_group(self, media, **kwargs):
        self.albums.append(media)
        return [FakeSent("ALBUMID")]


class FakeBot:
    def __init__(self):
        self.actions: list = []
        self.files: dict[str, Path] = {}   # what Telegram would give back
        self.download_error: Exception | None = None

    async def send_chat_action(self, chat_id, action):
        self.actions.append((chat_id, action))

    async def download(self, file_id, destination):
        if self.download_error is not None:
            raise self.download_error
        await asyncio.to_thread(shutil.copy, self.files[file_id], destination)


def video_info(key="Instagram:abc", duration=15):
    return ClipInfo(key=key, title="t", items=(
        MediaItem(kind=MediaKind.VIDEO, raw={"id": "x"},
                  duration_seconds=duration, width=720, height=1280),))


def album_info(key="Instagram:album", photos=3):
    return ClipInfo(key=key, title="t", items=tuple(
        MediaItem(kind=MediaKind.PHOTO, image_url=f"http://x/{i}.jpg")
        for i in range(photos)))


def clip_key_for(url: str) -> str:
    """Mimic a real extractor: the same post is the same id however it is linked.

    Deriving this naively (split on "/") gives an empty key for a trailing slash
    and the query string for a tracked link, which silently breaks cache tests.
    """
    path = urlparse(url).path
    segments = [segment for segment in path.split("/") if segment]
    return f"Fake:{segments[-1] if segments else 'x'}"


def make_probe(delay_seconds: float = 0.0, error=None, info=None, calls=None):
    """Blocking, like the real probe: it runs in a worker thread."""

    def probe(url: str, config, *, with_cookies: bool = False) -> ClipInfo:
        if calls is not None:
            calls.append(url)
        if delay_seconds:
            time.sleep(delay_seconds)
        if error is not None:
            raise error
        return info if info is not None else video_info(key=clip_key_for(url))

    return probe


def make_download(delay_seconds: float = 0.0, size_bytes: int = 1024, error=None,
                  calls=None):
    def download_items(url, info, destination: Path, config):
        if calls is not None:
            calls.append(url)
        if delay_seconds:
            time.sleep(delay_seconds)
        if error is not None:
            raise error
        results = []
        for index, item in enumerate(info.items):
            path = destination / f"item{index}.bin"
            path.write_bytes(b"\0" * size_bytes)
            results.append(DownloadedItem(path=path, item=item))
        return results

    return download_items


def make_services(tmp_path):
    """Real storage in a temp dir and no spacing: what most tests want.

    A test needing something else swaps it in with `dataclasses.replace`.
    """
    return Services(
        cache=FileIdCache(Database.local(tmp_path / "c.db"), 30),
        events=EventLog(Database.local(tmp_path / "e.db"), 90, "salt"),
        chat_pacer=Pacer(0),
        platform_pacer=PlatformPacer(0, 60),
        notifier=FakeNotifier(),
        queue=DownloadQueue(3),
        pending=PendingReplies(Database.local(tmp_path / "p.db")),
    )


class FakeNotifier:
    """Records alerts instead of sending them."""

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.sent: list[str] = []

    async def send(self, text: str) -> bool:
        if not self.enabled:
            return False
        self.sent.append(text)
        return True
