"""X posts read from FxTwitter: photos always, everything when X refuses us.

`fixtures/fxtwitter_posts.json` holds its recorded answers for a video, a GIF
and a post of six photos.
"""

import dataclasses
import json
import urllib.error
from pathlib import Path

import pytest

from src.core.errors import ClipRejected, ClipUnavailable
from src.core.models import MediaKind, Source
from src.media import fxtwitter

URL = "https://x.com/u/status/2137135783907647647"
POSTS = json.loads((Path(__file__).parent / "fixtures/fxtwitter_posts.json").read_text())


@pytest.fixture
def answer(monkeypatch):
    def apply(payload):
        def get_json(url):
            if isinstance(payload, Exception):
                raise payload
            return payload
        monkeypatch.setattr(fxtwitter, "_get_json", get_json)
    return apply


def post(*media, **tweet):
    return {"code": 200, "tweet": {"media": {"all": list(media)}, **tweet}}


def video(duration=10, **fields):
    return {"type": "video", "id": "V", "duration": duration,
            "url": "https://video.example/v.mp4", **fields}


def mp4(name, bitrate, codec="h264"):
    return {"url": f"https://video.example/{name}.mp4", "container": "mp4",
            "bitrate": bitrate, "codec": codec}


@pytest.mark.parametrize("url,expected", [
    ("https://x.com/503Vernn/status/2094307703338463301", "2094307703338463301"),
    ("https://twitter.com/u/status/123?s=20", "123"),
    ("https://x.com/u/statuses/456", "456"),
    ("https://x.com/u/", None),
    ("https://instagram.com/p/X/", None),
])
def test_tweet_id_extraction(url, expected):
    assert fxtwitter.tweet_id_from(url) == expected


@pytest.mark.parametrize("url,expected", [
    (URL, True),
    ("https://t.co/abc", False),
    ("https://www.instagram.com/u/status/1", False),
])
def test_applies_only_to_x_links_that_name_the_post(url, expected):
    assert fxtwitter.applies_to(url) is expected


class TestProbe:
    def test_a_video(self, answer, config):
        answer(POSTS["video"])
        info = fxtwitter.probe(URL, config)
        assert info.kind is MediaKind.VIDEO
        assert info.source == Source.FXTWITTER
        assert info.key == "Twitter:TESTVIDEO0", "the key yt-dlp gives, for the cache"
        assert info.only.video_url == "https://video.example/1080x616.mp4"
        assert (info.only.width, info.only.height) == (1080, 616)
        assert info.only.duration_seconds == 5

    def test_a_gif_may_be_silent(self, answer, config):
        answer(POSTS["gif"])
        info = fxtwitter.probe(URL, config)
        assert info.kind is MediaKind.VIDEO
        assert info.only.video_url == "https://video.example/gif.mp4"
        assert not info.only.expects_audio, "or it would be refused for having no sound"

    def test_photos(self, answer, config):
        answer(POSTS["photos"])
        info = fxtwitter.probe(URL, config)
        assert info.is_album and len(info.items) == 6
        assert info.key == "Twitter:2137135783907647647"
        assert info.items[0].image_url == "https://pbs.example/0.jpg?name=orig"

    def test_a_mixed_post_keeps_its_order(self, answer, config):
        answer(post({"type": "photo", "url": "https://pbs.example/a.jpg"}, video()))
        assert [item.kind for item in fxtwitter.probe(URL, config).items] == \
            [MediaKind.PHOTO, MediaKind.VIDEO]

    def test_a_quoted_posts_media_when_the_post_has_none(self, answer, config):
        """What yt-dlp does with a quote too."""
        answer(post(quote={"media": {"all": [video()]}}))
        assert fxtwitter.probe(URL, config).kind is MediaKind.VIDEO

    def test_too_long(self, answer, config):
        answer(post(video(duration=config.max_duration_seconds + 1)))
        with pytest.raises(ClipRejected, match="limit is") as caught:
            fxtwitter.probe(URL, config)
        assert caught.value.reason == "too_long"

    @pytest.mark.parametrize("payload", [
        {"tweet": {"media": None}}, {"tweet": {}}, post(), post({"type": "video"})])
    def test_a_post_without_media(self, answer, config, payload):
        answer(payload)
        with pytest.raises(ClipRejected, match="no video or image"):
            fxtwitter.probe(URL, config)

    @pytest.mark.parametrize("failure", [
        OSError("timed out"), ValueError("not json"),
        urllib.error.HTTPError(URL, 404, "Not Found", {}, None),
        {"code": 404, "tweet": None}, []])
    def test_a_breakdown_is_not_a_verdict(self, answer, config, failure):
        answer(failure)
        with pytest.raises(ClipUnavailable) as caught:
            fxtwitter.probe(URL, config)
        assert caught.value.reason == "fxtwitter_failed"


class TestQuality:
    """The best file that fits: re-encoding costs minutes on a small host."""

    def pick(self, answer, config, *formats, duration=100):
        answer(post(video(duration=duration, formats=list(formats))))
        return fxtwitter.probe(URL, config).only.video_url

    def test_the_best_that_fits_the_upload_limit(self, answer, config):
        config = dataclasses.replace(config, max_filesize_mb=48)
        assert self.pick(answer, config, mp4("small", 800_000), mp4("medium", 2_000_000),
                         mp4("huge", 10_000_000)) == "https://video.example/medium.mp4"

    def test_the_smallest_when_none_fits(self, answer, config):
        assert self.pick(answer, config, mp4("huge", 90_000_000),
                         mp4("big", 50_000_000)) == "https://video.example/big.mp4"

    def test_other_codecs_are_passed_over(self, answer, config):
        assert self.pick(answer, config, mp4("hevc", 3_000_000, "hevc"),
                         mp4("h264", 800_000)) == "https://video.example/h264.mp4"

    def test_the_main_link_when_no_file_is_listed(self, answer, config):
        assert self.pick(answer, config) == "https://video.example/v.mp4"


class TestPhotoUrls:
    """For a photo post yt-dlp could read, but exposes no media for."""

    def test_original_size_is_requested(self, answer):
        """pbs.twimg.com serves a downscaled variant unless asked otherwise."""
        answer(post({"type": "photo", "url": "https://pbs.example/a.jpg"},
                    {"type": "photo", "url": "https://pbs.example/b.jpg?format=jpg"},
                    {"type": "photo", "url": "https://pbs.example/c.jpg?name=large"},
                    {"type": "photo"}))
        assert fxtwitter.photo_urls(URL) == [
            "https://pbs.example/a.jpg?name=orig",
            "https://pbs.example/b.jpg?format=jpg&name=orig",
            "https://pbs.example/c.jpg?name=large"]

    @pytest.mark.parametrize("payload", [
        {}, {"tweet": None}, {"tweet": {"media": None}}, OSError("down"), ValueError("bad")])
    def test_a_failure_is_empty_not_an_exception(self, answer, payload):
        """The caller already has a good 'no media' message."""
        answer(payload)
        assert fxtwitter.photo_urls(URL) == []

    def test_a_url_without_a_tweet_id_does_no_requests(self, monkeypatch):
        monkeypatch.setattr(fxtwitter, "_get_json",
                            lambda url: pytest.fail("must not be called"))
        assert fxtwitter.photo_urls("https://x.com/someone") == []
