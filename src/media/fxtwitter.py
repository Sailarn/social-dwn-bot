"""X posts through FxTwitter, a third-party mirror (`api.fxtwitter.com`).

Used for two things:

1. Photos. yt-dlp reaches a photo-only post but returns no formats and no
   thumbnails for it. X's own embed endpoint used to list them, and has
   answered every request with a 403 since December 2026.
2. The whole post, when X refuses yt-dlp before it can read anything.

The mirror only names the files: they are downloaded from X's own CDN.
"""

import json
import logging
import re
import urllib.request

from src.core.config import Config
from src.core.errors import ClipRejected, ClipUnavailable
from src.core.limits import ALBUM_MAX_ITEMS, SIZE_TARGET_MARGIN_BYTES
from src.core.models import ClipInfo, MediaItem, MediaKind, Source
from src.core.urlguard import UnsafeUrl, open_public
from src.media.links import as_clock, platform_of

log = logging.getLogger(__name__)

ENDPOINT = "https://api.fxtwitter.com/status/"
TWEET_ID_PATTERN = re.compile(r"/status(?:es)?/(\d+)")
# pbs.twimg.com serves a downscaled variant by default: a 3840x1080 image comes
# back as 1200x338 unless the original is asked for by name.
ORIGINAL_SIZE_QUERY = "name=orig"
REQUEST_TIMEOUT_SECONDS = 20
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
# X's GIFs are MP4 files too, without sound.
VIDEO_TYPES = frozenset({"video", "gif"})
PHOTO_TYPE = "photo"


def tweet_id_from(url: str) -> str | None:
    match = TWEET_ID_PATTERN.search(url or "")
    return match.group(1) if match else None


def applies_to(url: str) -> bool:
    """A t.co link does not name its post, and only yt-dlp follows it."""
    return platform_of(url) == "twitter" and tweet_id_from(url) is not None


def _get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": BROWSER_USER_AGENT})
    with open_public(request, REQUEST_TIMEOUT_SECONDS) as response:
        return json.loads(response.read())


def _read_tweet(tweet_id: str) -> dict:
    try:
        payload = _get_json(f"{ENDPOINT}{tweet_id}")
    except (UnsafeUrl, OSError, ValueError) as error:
        raise ClipUnavailable(f"fxtwitter request failed: {error}",
                              "fxtwitter_failed") from error
    tweet = payload.get("tweet") if isinstance(payload, dict) else None
    if not isinstance(tweet, dict):
        raise ClipUnavailable("fxtwitter does not have that post", "fxtwitter_failed")
    return tweet


def _media_of(tweet: dict) -> list[dict]:
    media = (tweet.get("media") or {}).get("all") or []
    return [part for part in media if part.get("url")]


def _full_size(url: str) -> str:
    if "name=" in url:
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{ORIGINAL_SIZE_QUERY}"


def _best_video_url(part: dict, config: Config) -> str:
    """The best H.264 file expected to fit an upload, or the smallest one when
    none is: shrinking it is the least work."""
    files = sorted(
        (file for file in part.get("formats") or []
         if file.get("url") and file.get("container") == "mp4"
         and file.get("codec") in (None, "h264")),
        key=lambda file: file.get("bitrate") or 0)
    if not files:
        return part["url"]
    budget_bits = (config.max_filesize_bytes - SIZE_TARGET_MARGIN_BYTES) * 8
    duration = part.get("duration") or 0
    fitting = [file for file in files
               if (file.get("bitrate") or 0) * duration <= budget_bits]
    return (fitting[-1] if fitting else files[0])["url"]


def _item_from(part: dict, config: Config) -> MediaItem | None:
    if part.get("type") == PHOTO_TYPE:
        return MediaItem(kind=MediaKind.PHOTO, image_url=_full_size(part["url"]))
    if part.get("type") not in VIDEO_TYPES:
        return None
    return MediaItem(
        kind=MediaKind.VIDEO,
        video_url=_best_video_url(part, config),
        duration_seconds=int(part.get("duration") or 0),
        width=int(part.get("width") or 0),
        height=int(part.get("height") or 0),
    )


def _clip_key(tweet_id: str, media: list[dict]) -> str:
    """The key yt-dlp gives the same post, so either way shares the cache: it
    names a video by its own id, and a photo post by the post's."""
    video_ids = [part.get("id") for part in media if part.get("type") in VIDEO_TYPES]
    return f"Twitter:{(video_ids and video_ids[0]) or tweet_id}"


def probe(url: str, config: Config) -> ClipInfo:
    """Blocking: the whole post, videos and photos in their order."""
    tweet_id = tweet_id_from(url)
    log.info("asking fxtwitter for %s", url)
    tweet = _read_tweet(tweet_id)
    media = _media_of(tweet) or _media_of(tweet.get("quote") or {})

    found = [item for part in media if (item := _item_from(part, config))]
    items = [item for item in found
             if item.duration_seconds <= config.max_duration_seconds]
    if not items:
        if found:
            longest = max(item.duration_seconds for item in found)
            raise ClipRejected(f"clip is {as_clock(longest)}, "
                               f"limit is {as_clock(config.max_duration_seconds)}",
                               "too_long")
        raise ClipRejected("no video or image in that post", "no_media")

    return ClipInfo(
        key=_clip_key(tweet_id, media),
        title=(tweet.get("text") or "post")[:100],
        items=tuple(items[:ALBUM_MAX_ITEMS]),
        source=Source.FXTWITTER,
    )


def photo_urls(url: str) -> list[str]:
    """Best-effort. Returns an empty list rather than raising: the caller has a
    perfectly good "no media" message already."""
    tweet_id = tweet_id_from(url)
    if not tweet_id:
        return []
    try:
        media = _media_of(_read_tweet(tweet_id))
    except ClipUnavailable as error:
        log.info("no x photos for %s: %s", tweet_id, error)
        return []
    photos = [_full_size(part["url"]) for part in media if part.get("type") == PHOTO_TYPE]
    log.info("x photos via fxtwitter: %d for %s", len(photos), tweet_id)
    return photos
