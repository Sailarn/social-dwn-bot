"""Times after a link, "0 5" or "1:10 1:25": the part of the video to send.

Anything that is not two times, right after the link, means the whole video:
people write all sorts of things next to a link.
"""

import dataclasses
import re

from src.core.config import Config
from src.core.errors import ClipRejected
from src.core.limits import CUT_SOURCE_MAX_MB, CUT_SOURCE_MAX_SECONDS
from src.core.models import ClipInfo
from src.media.links import as_clock, text_after_link

_TIME = r"(?:(\d{1,3}):([0-5]\d)|(\d{1,4}))"
_TIMES = re.compile(rf"\s+{_TIME}\s+{_TIME}(?=\s|$)")


@dataclasses.dataclass(frozen=True)
class Cut:
    """Seconds from the start of the video."""

    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start

    @property
    def key(self) -> str:
        """What tells this part's cache entry from the whole video's."""
        return f"#t={self.start},{self.end}"


def _seconds(minutes: str | None, rest: str | None, plain: str | None) -> int:
    return int(plain) if plain else int(minutes) * 60 + int(rest)


def find_cut(text: str) -> Cut | None:
    match = _TIMES.match(text_after_link(text))
    if not match:
        return None
    groups = match.groups()
    cut = Cut(_seconds(*groups[:3]), _seconds(*groups[3:]))
    return cut if cut.length > 0 else None


def source_config(config: Config) -> Config:
    """The limits for a video that will be cut: it is the part that is sent, so
    the original may be longer and bigger."""
    return dataclasses.replace(
        config,
        max_duration_seconds=max(config.max_duration_seconds, CUT_SOURCE_MAX_SECONDS),
        max_filesize_mb=max(config.max_filesize_mb, CUT_SOURCE_MAX_MB))


def within(cut: Cut, duration: float) -> Cut | None:
    """The cut limited to a video this long, or None for the whole of it: the
    times cover everything, or start after the end."""
    if cut.start >= duration or (cut.start == 0 and cut.end >= duration):
        return None
    return Cut(cut.start, min(cut.end, max(int(duration), cut.start + 1)))


def fit(info: ClipInfo, cut: Cut | None, config: Config) -> tuple[ClipInfo, Cut | None]:
    """What to send of this post: the part, or the post as if no times were given.

    The post was read with the wider limits of `source_config`, so without a cut
    the ordinary length limit is applied here.
    """
    if cut is None:
        return info, None
    if not info.is_album and info.has_video:
        duration = info.only.duration_seconds
        if duration:
            cut = within(cut, duration)
        if cut is not None:
            ensure_length(cut.length, config, "cut_too_long")
            return info, cut

    short_enough = tuple(item for item in info.items
                         if item.duration_seconds <= config.max_duration_seconds)
    if not short_enough:
        ensure_length(max(item.duration_seconds for item in info.items), config, "too_long")
    return dataclasses.replace(info, items=short_enough), None


def ensure_length(seconds: float, config: Config, reason: str) -> None:
    if seconds > config.max_duration_seconds:
        raise ClipRejected(f"clip is {as_clock(int(seconds))}, "
                           f"limit is {as_clock(config.max_duration_seconds)}", reason)
