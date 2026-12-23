"""A link with times, end to end: the real ffmpeg, Telegram and platforms faked."""

import asyncio
import shutil
import subprocess

import pytest
from aiogram.exceptions import TelegramBadRequest
from fakes import FakeBot, FakeMessage, album_info, make_probe, make_services

from src.core.config import Config
from src.core.models import ClipInfo, DownloadedItem, MediaItem, MediaKind
from src.media import extract, fetch
from src.media.cut import Cut
from src.media.cut_file import video_details
from src.telegram import delivery

URL = "https://instagram.com/p/ABC/"


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    """12 seconds, 320x240, with sound and a keyframe every 2 seconds."""
    path = tmp_path_factory.mktemp("clip") / "clip.mp4"
    subprocess.run([
        "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25",
        "-f", "lavfi", "-i", "sine", "-t", "12", "-c:v", "libx264", "-preset", "ultrafast",
        "-g", "50", "-c:a", "aac", str(path)], check=True)
    return path


@pytest.fixture
def rig(tmp_path, monkeypatch, clip):
    class Rig:
        def __init__(self):
            self.services = make_services(tmp_path)
            self.config = Config(bot_token="x", data_dir=tmp_path, min_free_disk_mb=0,
                                 min_free_memory_mb=0)
            self.bot = FakeBot()
            self.downloads = 0
            self.sent: list[tuple[float, int, int]] = []
            self.limits: list[int] = []
            self.serve(12)

        def serve(self, seconds):
            self.info = ClipInfo(key="Instagram:abc", title="t", items=(
                MediaItem(kind=MediaKind.VIDEO, duration_seconds=seconds),))

            def probe(url, config, *, with_cookies=False):
                self.limits.append(config.max_duration_seconds)
                return self.info
            monkeypatch.setattr(extract, "probe", probe)

            def download(url, info, destination, config):
                self.downloads += 1
                path = destination / "v.mp4"
                shutil.copy(clip, path)
                return [DownloadedItem(path=path, item=info.items[0])]
            monkeypatch.setattr(fetch, "download_items", download)

        def deliver(self, cut=None):
            message = FakeMessage(-100, 1, URL)
            original = message.reply_video

            async def look(media, **kwargs):
                if not isinstance(media, str):
                    self.sent.append(video_details(media.path))
                return await original(media, **kwargs)
            message.reply_video = look
            asyncio.run(delivery.deliver_clip(message, self.bot, self.config,
                                              self.services, URL, cut))
            return message

    return Rig()


@pytest.mark.parametrize(("cut", "seconds"), [(Cut(0, 5), 5), (Cut(3, 7), 4), (Cut(9, 60), 3)])
def test_only_the_part_is_sent(rig, cut, seconds):
    rig.deliver(cut)
    [(length, width, height)] = rig.sent
    assert length == pytest.approx(seconds, abs=0.3)
    assert (width, height) == (320, 240)


def test_the_same_part_again_comes_from_the_cache(rig):
    rig.deliver(Cut(0, 5))
    message = rig.deliver(Cut(0, 5))
    assert rig.downloads == 1
    assert message.videos == ["VIDEOID"]


def test_a_part_is_not_the_answer_for_the_whole_video(rig):
    rig.deliver(Cut(0, 5))
    rig.deliver()
    assert rig.sent[1][0] == pytest.approx(12, abs=0.3)


def test_a_part_of_a_video_already_sent_is_cut_from_telegrams_copy(rig, clip):
    rig.deliver()
    rig.bot.files["VIDEOID"] = clip
    rig.deliver(Cut(3, 7))
    assert rig.downloads == 1, "the platform is not asked again"
    assert rig.sent[1][0] == pytest.approx(4, abs=0.3)


def test_when_telegram_will_not_give_it_back_it_is_downloaded_again(rig):
    """Bots may fetch files up to 20 MB only."""
    rig.deliver()
    rig.bot.download_error = TelegramBadRequest(method=None, message="file is too big")
    rig.deliver(Cut(3, 7))
    assert rig.downloads == 2
    assert rig.sent[1][0] == pytest.approx(4, abs=0.3)


def test_times_past_the_end_send_the_whole_video(rig):
    rig.deliver(Cut(30, 40))
    assert rig.sent[0][0] == pytest.approx(12, abs=0.3)


def test_times_past_the_end_of_one_already_sent(rig, clip):
    rig.deliver()
    rig.bot.files["VIDEOID"] = clip
    message = rig.deliver(Cut(30, 40))
    assert message.videos == ["VIDEOID"]
    assert rig.downloads == 1


def test_a_length_nobody_told_us_is_read_from_the_file(rig):
    rig.serve(0)
    rig.deliver(Cut(9, 60))
    assert rig.sent[0][0] == pytest.approx(3, abs=0.3)


def test_only_a_link_with_times_may_be_long(rig):
    rig.deliver(Cut(0, 5))
    rig.deliver()
    assert rig.limits == [1200, 300]


def test_a_long_part_is_cut_without_encoding(rig, monkeypatch):
    """Minutes of video would not finish encoding on a small host."""
    monkeypatch.setattr("src.media.cut_file.EXACT_CUT_MAX_SECONDS", 3)
    rig.deliver(Cut(3, 11))
    # From the keyframe before it, so up to one keyframe interval longer.
    assert 7.7 < rig.sent[0][0] < 10.3


def test_an_album_is_sent_as_ever(rig, monkeypatch, tmp_path):
    monkeypatch.setattr(extract, "probe", make_probe(info=album_info(photos=3)))

    def download(url, info, destination, config):
        path = destination / "p.jpg"
        path.write_bytes(b"jpeg")
        return [DownloadedItem(path=path, item=item) for item in info.items]
    monkeypatch.setattr(fetch, "download_items", download)
    [album] = rig.deliver(Cut(0, 5)).albums
    assert len(album) == 3


def test_a_broken_file_says_so(rig, monkeypatch):
    def download(url, info, destination, config):
        path = destination / "v.mp4"
        path.write_bytes(b"not a video")
        return [DownloadedItem(path=path, item=info.items[0])]
    monkeypatch.setattr(fetch, "download_items", download)
    message = rig.deliver(Cut(0, 5))
    assert message.replies == ["⚠️ could not cut that video"]
