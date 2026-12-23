"""Downloading a post's items, and reusing the probe's result."""

import io

import pytest

from conftest import fake_ydl
from src.core import urlguard
from src.core.errors import ClipRejected, ClipUnavailable
from src.core.limits import ALBUM_TOTAL_BYTES, PHOTO_UPLOAD_LIMIT_BYTES
from src.core.models import ClipInfo, MediaItem, MediaKind
from src.media import fetch


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    """Image URLs pass the SSRF guard unless a test says otherwise."""
    monkeypatch.setattr("src.core.urlguard.resolved_addresses",
                        lambda host: ["93.184.216.34"])


def fake_urlopen(payload: bytes, length: int | None = None):
    class Response(io.BytesIO):
        headers = {} if length is None else {"Content-Length": str(length)}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def opener(request, timeout=None):
        return Response(payload)

    return opener


def photo(url="https://cdn.example/a.jpg"):
    return MediaItem(kind=MediaKind.PHOTO, image_url=url)


def info_of(*items):
    return ClipInfo(key="Instagram:abc", title="t", items=tuple(items))


class TestImages:
    def test_writes_one_file_per_item(self, monkeypatch, tmp_path, config):
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"\xff\xd8\xffdata"))
        downloaded = fetch.download_items(
            "u", info_of(photo("https://cdn.example/a.jpg"), photo("https://cdn.example/b.jpg")),
            tmp_path, config)
        assert len(downloaded) == 2
        assert all(entry.path.read_bytes() == b"\xff\xd8\xffdata" for entry in downloaded)

    def test_items_get_separate_directories(self, monkeypatch, tmp_path, config):
        """Two items must not overwrite each other's file."""
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"x"))
        downloaded = fetch.download_items(
            "u", info_of(photo(), photo()), tmp_path, config)
        assert downloaded[0].path != downloaded[1].path

    def test_oversized_image_is_rejected(self, monkeypatch, tmp_path, config):
        too_big = b"x" * (PHOTO_UPLOAD_LIMIT_BYTES + 1)
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(too_big))
        with pytest.raises(ClipRejected, match="10 MB"):
            fetch.download_items("u", info_of(photo()), tmp_path, config)

    def test_fetch_failure_is_retryable(self, monkeypatch, tmp_path, config):
        def boom(request, timeout=None):
            raise OSError("connection reset")
        monkeypatch.setattr(urlguard._opener, "open", boom)
        with pytest.raises(ClipUnavailable) as caught:
            fetch.download_items("u", info_of(photo()), tmp_path, config)
        assert caught.value.reason == "image_fetch_failed"

    def test_a_download_cut_short_is_not_sent(self, monkeypatch, tmp_path, config):
        """urllib ends a dropped connection like a finished one; only the
        promised length tells them apart."""
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"x" * 300, length=1000))
        with pytest.raises(ClipUnavailable) as caught:
            fetch.download_items("u", info_of(photo()), tmp_path, config)
        assert caught.value.reason == "image_fetch_failed"

    def test_a_complete_download_is_accepted(self, monkeypatch, tmp_path, config):
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"x" * 300, length=300))
        assert len(fetch.download_items("u", info_of(photo()), tmp_path, config)) == 1

    def test_no_items_is_an_error(self, tmp_path, config):
        with pytest.raises(ClipUnavailable):
            fetch.download_items("u", info_of(), tmp_path, config)


class TestAlbumBudget:
    """A carousel of videos could otherwise cost a home connection dearly."""

    def test_stops_once_the_budget_is_spent(self, monkeypatch, tmp_path, config):
        half = b"x" * (ALBUM_TOTAL_BYTES // 2 + 1)
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(half))
        monkeypatch.setattr(fetch, "PHOTO_UPLOAD_LIMIT_BYTES", ALBUM_TOTAL_BYTES)
        downloaded = fetch.download_items(
            "u", info_of(photo(), photo(), photo()), tmp_path, config)
        assert len(downloaded) == 1, "second item would exceed the budget"

    def test_a_single_large_item_is_still_sent(self, monkeypatch, tmp_path, config):
        """The budget bounds albums, not single posts."""
        big = b"x" * (ALBUM_TOTAL_BYTES + 1)
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(big))
        monkeypatch.setattr(fetch, "PHOTO_UPLOAD_LIMIT_BYTES", ALBUM_TOTAL_BYTES * 2)
        assert len(fetch.download_items("u", info_of(photo()), tmp_path, config)) == 1


class FakeYdl:
    """Records which path was taken: reuse or a fresh extraction."""

    def __init__(self, reuse_raises=None):
        self.reuse_raises = reuse_raises
        self.reused = False
        self.re_extracted = False

    def process_ie_result(self, info, download=False):
        self.reused = True
        if self.reuse_raises is not None:
            raise self.reuse_raises

    def download(self, urls):
        self.re_extracted = True


class TestMetadataReuse:
    def test_reuses_the_probe_result(self):
        """Skipping the second extraction is most of the speed win."""
        ydl = FakeYdl()
        fetch.fetch_into(ydl, "https://x/y", {"id": "x"})
        assert ydl.reused and not ydl.re_extracted

    def test_falls_back_when_the_result_is_stale(self):
        """Media URLs are signed and expire; re-extracting is the recovery."""
        ydl = FakeYdl(reuse_raises=KeyError("extractor"))
        fetch.fetch_into(ydl, "https://x/y", {"id": "x"})
        assert ydl.reused and ydl.re_extracted

    def test_extracts_normally_when_there_is_no_result(self):
        ydl = FakeYdl()
        fetch.fetch_into(ydl, "https://x/y", None)
        assert ydl.re_extracted and not ydl.reused


class TestLeftovers:
    """A retry reuses the item's directory, so an attempt that died mid-way is
    still lying there when the next one succeeds."""

    def download(self, monkeypatch, tmp_path, config, files):
        def write(ydl, urls):
            for name, size in files.items():
                (tmp_path / name).write_bytes(b"x" * size)

        monkeypatch.setattr(fetch.yt_dlp, "YoutubeDL", fake_ydl(on_download=write))
        item = MediaItem(kind=MediaKind.VIDEO, duration_seconds=10)
        return fetch._download_with_ytdlp("u", item, tmp_path, config, with_cookies=False)

    def test_an_unfinished_file_is_never_sent(self, monkeypatch, tmp_path, config):
        path = self.download(monkeypatch, tmp_path, config,
                             {"clip.f137.mp4.part": 900, "clip.f137.mp4.ytdl": 950,
                              "clip.mp4": 100})
        assert path.name == "clip.mp4"

    def test_only_an_unfinished_file_is_no_file(self, monkeypatch, tmp_path, config):
        with pytest.raises(ClipUnavailable) as caught:
            self.download(monkeypatch, tmp_path, config, {"clip.mp4.part": 900})
        assert caught.value.reason == "no_file"


class TestPartialFailures:
    def test_one_bad_item_does_not_lose_the_carousel(self, monkeypatch, tmp_path, config):
        payloads = iter([b"ok", b"x" * (PHOTO_UPLOAD_LIMIT_BYTES + 1), b"ok"])

        class Response(io.BytesIO):
            headers = {}
            def __enter__(self): return self
            def __exit__(self, *exc): return False

        monkeypatch.setattr(urlguard._opener, "open",
                            lambda request, timeout=None: Response(next(payloads)))
        downloaded = fetch.download_items(
            "u", info_of(photo(), photo(), photo()), tmp_path, config)
        assert len(downloaded) == 2, "the oversized middle item should be skipped"

    def test_a_single_bad_item_still_fails(self, monkeypatch, tmp_path, config):
        too_big = b"x" * (PHOTO_UPLOAD_LIMIT_BYTES + 1)
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(too_big))
        with pytest.raises(ClipRejected):
            fetch.download_items("u", info_of(photo()), tmp_path, config)


class TestUnsafeImageUrls:
    """The image fetcher is ours, so yt-dlp's extractor allowlist does not cover it."""

    def test_an_internal_address_is_refused(self, monkeypatch, tmp_path, config):
        monkeypatch.setattr("src.core.urlguard.resolved_addresses",
                            lambda host: ["192.168.1.1"])
        with pytest.raises(ClipRejected) as caught:
            fetch.download_items("u", info_of(photo()), tmp_path, config)
        assert caught.value.reason == "unsafe_url"

    def test_one_unsafe_item_does_not_lose_the_album(self, monkeypatch, tmp_path, config):
        addresses = iter([["192.168.1.1"], ["93.184.216.34"], ["93.184.216.34"]])
        monkeypatch.setattr("src.core.urlguard.resolved_addresses",
                            lambda host: next(addresses))
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"ok"))
        downloaded = fetch.download_items(
            "u", info_of(photo(), photo(), photo()), tmp_path, config)
        assert len(downloaded) == 2


class TestDirectVideo:
    """Videos a scraper already extracted: a plain download, no yt-dlp."""

    def video(self, audio_url=None, expects_audio=False):
        return MediaItem(kind=MediaKind.VIDEO, video_url="https://cdn.example/v.mp4",
                         audio_url=audio_url, duration_seconds=10,
                         expects_audio=expects_audio)

    @pytest.fixture(autouse=True)
    def conversions(self, monkeypatch):
        """Conversion itself is tested against real ffmpeg in test_transcode."""
        seen = []

        def make_playable(video, audio, config):
            seen.append((video.stat().st_size, audio.stat().st_size if audio else None))
            return video

        monkeypatch.setattr(fetch, "make_playable", make_playable)
        return seen

    def test_is_streamed_to_disk_and_made_playable(self, monkeypatch, tmp_path, config,
                                                    conversions):
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"\x00" * 1000))
        [item] = fetch.download_items("https://instagram.com/reel/X", info_of(self.video()),
                                      tmp_path, config)
        assert item.path.stat().st_size == 1000
        assert conversions == [(1000, None)]

    def test_separate_audio_is_fetched_and_joined(self, monkeypatch, tmp_path, config,
                                                  conversions):
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"\x00" * 500))
        fetch.download_items("https://instagram.com/reel/X",
                             info_of(self.video(audio_url="https://cdn.example/a.m4a")),
                             tmp_path, config)
        assert conversions == [(500, 500)]

    def test_a_huge_file_is_refused_not_filled(self, monkeypatch, tmp_path, config):
        monkeypatch.setattr(fetch, "DIRECT_VIDEO_MAX_BYTES", 500)
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"\x00" * 1000))
        with pytest.raises(ClipRejected) as caught:
            fetch.download_items("https://instagram.com/reel/X", info_of(self.video()),
                                 tmp_path, config)
        assert caught.value.reason == "video_too_big"

    def test_a_cdn_refusal_is_retryable(self, monkeypatch, tmp_path, config):
        """So the pipeline can fall back to cookies."""
        def refuse(request, timeout=None):
            raise OSError("HTTP Error 403: Forbidden")
        monkeypatch.setattr(urlguard._opener, "open", refuse)
        with pytest.raises(ClipUnavailable):
            fetch.download_items("https://instagram.com/reel/X", info_of(self.video()),
                                 tmp_path, config)

    def test_a_silent_file_from_a_post_with_sound_is_refused(self, monkeypatch, tmp_path,
                                                            config, conversions):
        """Sent as is it plays without sound; refused, cookies get the real file."""
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"\x00" * 100))
        monkeypatch.setattr(fetch, "has_audio", lambda path: False)
        with pytest.raises(ClipUnavailable) as caught:
            fetch.download_items("https://instagram.com/reel/X",
                                 info_of(self.video(expects_audio=True)), tmp_path, config)
        assert caught.value.reason == "missing_audio"
        assert conversions == [], "refused before minutes of converting"

    @pytest.mark.parametrize("found", [True, None])
    def test_audio_present_or_unreadable_goes_ahead(self, monkeypatch, tmp_path, config,
                                                    conversions, found):
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"\x00" * 100))
        monkeypatch.setattr(fetch, "has_audio", lambda path: found)
        fetch.download_items("https://instagram.com/reel/X",
                             info_of(self.video(expects_audio=True)), tmp_path, config)
        assert conversions == [(100, None)]

    def test_separate_audio_needs_no_check(self, monkeypatch, tmp_path, config,
                                           conversions):
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"\x00" * 100))
        monkeypatch.setattr(fetch, "has_audio", lambda path: False)
        fetch.download_items(
            "https://instagram.com/reel/X",
            info_of(self.video(audio_url="https://cdn.example/a.m4a", expects_audio=True)),
            tmp_path, config)
        assert conversions == [(100, 100)]

    def test_a_post_without_sound_is_not_checked(self, monkeypatch, tmp_path, config,
                                                 conversions):
        monkeypatch.setattr(urlguard._opener, "open", fake_urlopen(b"\x00" * 100))
        monkeypatch.setattr(fetch, "has_audio", lambda path: False)
        fetch.download_items("https://instagram.com/reel/X", info_of(self.video()),
                             tmp_path, config)
        assert conversions == [(100, None)]
