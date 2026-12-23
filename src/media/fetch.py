"""Getting the actual bytes: video via yt-dlp, images and pre-extracted
videos over plain HTTP."""

import logging
import re
import urllib.request
from pathlib import Path

import yt_dlp

from src.core.config import Config
from src.core.errors import AlbumIncomplete, ClipRejected, ClipUnavailable, as_user_error
from src.core.limits import (
    ALBUM_TOTAL_BYTES,
    DIRECT_FETCH_CHUNK_BYTES,
    DIRECT_VIDEO_MAX_BYTES,
    IMAGE_FETCH_TIMEOUT_SECONDS,
    IMAGE_USER_AGENT,
    PHOTO_UPLOAD_LIMIT_BYTES,
)
from src.core.models import ClipInfo, DownloadedItem, MediaItem
from src.core.resources import ensure_disk
from src.core.retry import MISSING_AUDIO, THROTTLED
from src.core.urlguard import UnsafeUrl, open_public
from src.media.transcode import has_audio, make_playable, shrink_to_limit
from src.media.ytdlp import media_options

log = logging.getLogger(__name__)

# What yt-dlp leaves behind when a download dies: never something to send.
UNFINISHED_SUFFIXES = frozenset({".part", ".ytdl"})
UNSAFE_FILENAME_CHARS = re.compile(r"[^\w.-]")


def fetch_into(ydl: yt_dlp.YoutubeDL, url: str, raw: dict | None) -> None:
    """Download using the probe's result, falling back to a fresh extraction.

    Reusing the result skips a second metadata round trip, which is most of the
    wall time and half the requests we make to the site. The result can go stale
    though — media URLs are signed and expire — so a failure re-extracts rather
    than giving up.
    """
    if raw is None:
        ydl.download([url])
        return
    try:
        ydl.process_ie_result(dict(raw), download=True)
    except Exception as error:  # noqa: BLE001 - see below
        # Any failure to reuse the result is recoverable, because re-extracting
        # is exactly what we would have done anyway. Catch broadly: a stale or
        # malformed result raises several different types.
        log.info("could not reuse metadata for %s (%s), re-extracting",
                 url, type(error).__name__)
        ydl.download([url])


def _download_video(url: str, item: MediaItem, destination: Path,
                    config: Config, *, with_cookies: bool) -> Path:
    if item.video_url:
        path = _download_direct_video(item, destination, config)
    else:
        path = _download_with_ytdlp(url, item, destination, config,
                                    with_cookies=with_cookies)
    if path.stat().st_size > config.max_filesize_bytes:
        path = shrink_to_limit(path, item.duration_seconds, config)
    return path


def _download_direct_video(item: MediaItem, destination: Path, config: Config) -> Path:
    """A scraper's video URL: not chosen by our format selector, so its codec is
    whatever the source serves — for Instagram via Apify, VP9 with separate
    audio. Made playable before it is sent."""
    video = _fetch_direct(item.video_url, destination / "video.mp4",
                          DIRECT_VIDEO_MAX_BYTES, "video")
    audio = None
    if item.audio_url:
        audio = _fetch_direct(item.audio_url, destination / "audio.m4a",
                              DIRECT_VIDEO_MAX_BYTES, "audio")
    elif item.expects_audio and has_audio(video) is False:
        # Checked before converting: that is minutes of CPU for a file that
        # would still play without sound. Cookies fetch the real one.
        raise ClipUnavailable("the post has sound but this file has no audio track",
                              MISSING_AUDIO)
    return make_playable(video, audio, config)


def _download_with_ytdlp(url: str, item: MediaItem, destination: Path,
                         config: Config, *, with_cookies: bool) -> Path:
    try:
        with yt_dlp.YoutubeDL(
            media_options(config, destination, with_cookies=with_cookies)
        ) as ydl:
            fetch_into(ydl, url, item.raw)
    except yt_dlp.utils.DownloadError as error:
        log.warning("yt-dlp download failed for %s: %s", url,
                    str(error).replace("\n", " ")[:300])
        raise as_user_error(error) from error

    files = [entry for entry in destination.iterdir()
             if entry.is_file() and entry.suffix not in UNFINISHED_SUFFIXES]
    if not files:
        raise ClipUnavailable("yt-dlp produced no file", "no_file")
    return max(files, key=lambda entry: entry.stat().st_size)


def _fetch_direct(url: str, target: Path, max_bytes: int, what: str) -> Path:
    """Stream a URL to disk, refusing it past `max_bytes`.

    We fetch this URL ourselves, so yt-dlp's extractor allowlist does not cover
    it. It came from a platform's JSON, a scraper, or a third-party mirror.
    """
    request = urllib.request.Request(url, headers={"User-Agent": IMAGE_USER_AGENT})
    written = 0
    try:
        with (open_public(request, IMAGE_FETCH_TIMEOUT_SECONDS) as response, target.open("wb") as file):
            while chunk := response.read(DIRECT_FETCH_CHUNK_BYTES):
                written += len(chunk)
                if written > max_bytes:
                    raise ClipRejected(f"{what} is too big to fetch", f"{what}_too_big")
                file.write(chunk)
        # urllib reads a dropped connection as the end of the file.
        promised = response.headers.get("Content-Length")
        if promised is not None and written < int(promised):
            raise OSError(f"cut short at {written} of {promised} bytes")
    except UnsafeUrl as error:
        raise ClipRejected(f"refusing that {what}: {error}", "unsafe_url") from error
    except OSError as error:
        raise ClipUnavailable(f"{what} fetch failed: {error}",
                              f"{what}_fetch_failed") from error
    return target


def _download_image(item: MediaItem, destination: Path, index: int) -> Path:
    try:
        return _fetch_direct(item.image_url, destination / f"image_{index}.jpg",
                             PHOTO_UPLOAD_LIMIT_BYTES, "image")
    except ClipRejected as error:
        if error.reason != "image_too_big":
            raise
        raise ClipRejected("image is over Telegram's 10 MB photo limit",
                           "photo_too_big") from error


def download_items(url: str, info: ClipInfo, destination: Path,
                   config: Config) -> list[DownloadedItem]:
    """Blocking download of every item in the post; call this off the event loop.

    Raises AlbumIncomplete, with what did arrive, when some items failed for a
    reason that another try or another source could get past.
    """
    ensure_disk(destination, config.min_free_disk_mb)
    downloaded: list[DownloadedItem] = []
    used_bytes = 0
    failure: ClipUnavailable | None = None

    for index, item in enumerate(info.items):
        item_directory = destination / UNSAFE_FILENAME_CHARS.sub("_", f"{index}")
        item_directory.mkdir(parents=True, exist_ok=True)

        try:
            if item.is_video:
                path = _download_video(url, item, item_directory, config,
                                       with_cookies=info.used_cookies)
            else:
                path = _download_image(item, item_directory, index)
        except ClipRejected:
            # One unusable item should not lose the rest of a carousel. A
            # single-item post has nothing to fall back on, so it still fails.
            if not info.is_album:
                raise
            log.info("skipping item %d of %d: not sendable", index + 1, len(info.items))
            continue
        except ClipUnavailable as error:
            if not info.is_album:
                raise
            log.info("item %d of %d failed: %s", index + 1, len(info.items), error)
            failure = failure or error
            if error.reason == THROTTLED:
                break   # asking for the rest would only deepen it
            continue

        size = path.stat().st_size
        # Keep at least one item: the budget bounds albums, not single posts.
        if downloaded and used_bytes + size > ALBUM_TOTAL_BYTES:
            log.info("album budget reached, sending %d of %d items",
                     len(downloaded), len(info.items))
            break
        used_bytes += size
        downloaded.append(DownloadedItem(path=path, item=item))

    if not downloaded:
        raise failure or ClipUnavailable("nothing could be downloaded", "no_file")
    if failure:
        raise AlbumIncomplete(failure, downloaded) from failure
    return downloaded
