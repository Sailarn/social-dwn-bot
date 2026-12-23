"""Cutting a part out of a video file."""

import dataclasses
import json
import logging
import shutil
import subprocess
import time
from pathlib import Path

from src.core.config import Config
from src.core.errors import ClipUnavailable
from src.core.models import DownloadedItem, MediaItem, MediaKind
from src.media import transcode
from src.media.cut import Cut, ensure_length, within

log = logging.getLogger(__name__)

# Encoding is what makes a cut start exactly where it was asked to. A longer part
# is copied instead: it starts at the keyframe before, usually within seconds,
# and does not hold a small host's CPU for minutes: at 0.1 CPU, encoding takes at
# least twice the length of the part.
EXACT_CUT_MAX_SECONDS = 30


def video_details(path: Path) -> tuple[float, int, int]:
    """(seconds, width, height); zeros for what cannot be read."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration", "-of", "json", str(path)],
            capture_output=True, text=True, check=False,
            timeout=transcode.PROBE_TIMEOUT_SECONDS)
        found = json.loads(result.stdout or "{}")
        stream = (found.get("streams") or [{}])[0]
        return (float(found.get("format", {}).get("duration") or 0),
                int(stream.get("width") or 0), int(stream.get("height") or 0))
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0, 0, 0


def _command(source: Path, target: Path, cut: Cut) -> list[str]:
    if cut.start > 0 and cut.length <= EXACT_CUT_MAX_SECONDS:
        codecs = transcode.h264_options()
    else:
        codecs = ["-c", "copy", "-avoid_negative_ts", "make_zero"]
    return ["nice", "-n", "10", "ffmpeg", "-y", "-ss", str(cut.start), "-i", str(source),
            "-t", str(cut.length), "-map", "0:v:0", "-map", "0:a:0?",
            *codecs, "-movflags", "+faststart", str(target)]


def cut_file(source: Path, cut: Cut, config: Config) -> DownloadedItem | None:
    """The part, ready to send, or None when the times ask for the whole video.
    Blocking: minutes at worst on a small host."""
    if not shutil.which("ffmpeg"):
        raise ClipUnavailable("cannot cut a video without ffmpeg", "no_ffmpeg")
    duration, _, _ = video_details(source)
    if not duration:
        raise ClipUnavailable("could not cut that video", "cut_failed")
    cut = within(cut, duration)
    if cut is None:
        return None

    target = source.with_name(f"{source.stem}_cut.mp4")
    started = time.monotonic()
    result = transcode.run_in_slot(_command(source, target, cut), config)
    if result.returncode != 0 or not target.is_file():
        log.warning("cut failed: %s", result.stderr.decode(errors="replace")[-300:])
        raise ClipUnavailable("could not cut that video", "cut_failed")
    log.info("cut %d-%ds out of %.0fs in %.0fs", cut.start, cut.end, duration,
             time.monotonic() - started)

    if target.stat().st_size > config.max_filesize_bytes:
        target = transcode.shrink_to_limit(target, cut.length, config)
    seconds, width, height = video_details(target)
    return DownloadedItem(path=target, item=MediaItem(
        kind=MediaKind.VIDEO, duration_seconds=round(seconds), width=width, height=height))


def cut_download(downloaded: DownloadedItem, cut: Cut, config: Config) -> DownloadedItem:
    """The part of a video just downloaded. The whole of it, if its real length
    turns out not to fit the times, within the ordinary limits."""
    part = cut_file(downloaded.path, cut, config)
    if part is not None:
        return part
    duration, _, _ = video_details(downloaded.path)
    ensure_length(duration, config, "too_long")
    if downloaded.size <= config.max_filesize_bytes:
        return downloaded
    path = transcode.shrink_to_limit(downloaded.path, round(duration), config)
    return dataclasses.replace(downloaded, path=path)
