"""A post with several items, some of which will not download.

What arrived is sent, and the caption says how much is missing. The other ways
to get the whole post are tried first.
"""

import asyncio

import pytest
from fakes import FakeBot, FakeMessage, album_info, make_services

from src.core.config import Config
from src.core.errors import ClipRejected, ClipUnavailable
from src.core.models import ClipInfo, Source
from src.media import apify, extract, fetch, linking
from src.telegram import delivery
from src.telegram.outgoing import url_key

URL = "https://instagram.com/p/ABC/"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    class Rig:
        """The real download loop; only the fetch of one image is replaced."""

        def __init__(self):
            self.services = make_services(tmp_path)
            self.config = Config(bot_token="x", data_dir=tmp_path, min_free_disk_mb=0)
            self.fetched: list[str] = []

        def fail(self, failures: dict[str, Exception]):
            def fetch_image(item, destination, index):
                self.fetched.append(item.image_url)
                if item.image_url in failures:
                    raise failures[item.image_url]
                path = destination / f"image_{index}.jpg"
                path.write_bytes(b"jpeg")
                return path
            monkeypatch.setattr(fetch, "_download_image", fetch_image)

        def probe(self, info: ClipInfo):
            monkeypatch.setattr(extract, "probe", lambda *a, **k: info)

        def deliver(self) -> FakeMessage:
            message = FakeMessage(-100, 1, URL)
            asyncio.run(delivery.deliver_clip(message, FakeBot(), self.config,
                                              self.services, URL))
            return message

    rig = Rig()
    rig.probe(album_info(photos=3))
    return rig


def unavailable(reason="image_fetch_failed"):
    return ClipUnavailable("image fetch failed", reason)


def test_what_arrived_is_sent_and_the_rest_is_mentioned(rig):
    rig.fail({"http://x/1.jpg": unavailable()})
    message = rig.deliver()
    [album] = message.albums
    assert len(album) == 2
    assert album[0].caption == "⚠️ sent 2 of 3, the rest failed to download"
    assert message.replies == []


def test_an_item_too_big_to_send_is_mentioned_too(rig):
    rig.fail({"http://x/0.jpg": ClipRejected("too big", "photo_too_big")})
    [album] = rig.deliver().albums
    assert "2 of 3" in album[0].caption


def test_a_whole_album_has_no_caption(rig):
    rig.fail({})
    [album] = rig.deliver().albums
    assert len(album) == 3
    assert album[0].caption is None


def test_the_missing_item_is_tried_again_first(rig):
    rig.fail({"http://x/1.jpg": unavailable()})
    rig.deliver()
    assert rig.fetched.count("http://x/1.jpg") == rig.config.download_attempts


def test_one_item_left_is_sent_alone_and_never_cached(rig):
    """Cached, the incomplete post would be the answer for a month."""
    rig.fail({"http://x/0.jpg": unavailable(), "http://x/2.jpg": unavailable()})
    message = rig.deliver()
    assert len(message.photos) == 1
    assert "1 of 3" in message.captions[0]
    assert rig.services.cache.get("Instagram:album") is None
    assert rig.services.cache.get(url_key(URL)) is None


def test_nothing_arriving_is_still_a_failure(rig):
    rig.fail({f"http://x/{n}.jpg": unavailable() for n in range(3)})
    message = rig.deliver()
    assert message.sends == 0
    assert message.replies == ["⚠️ image fetch failed"]


def test_a_throttle_stops_the_asking(rig):
    """More requests within seconds would only deepen it."""
    rig.fail({"http://x/1.jpg": unavailable("site_throttled")})
    message = rig.deliver()
    assert rig.fetched == ["http://x/0.jpg", "http://x/1.jpg"]
    assert "1 of 3" in message.captions[0]


class TestAfterApify:
    @pytest.fixture(autouse=True)
    def apify_first(self, rig, monkeypatch, tmp_path):
        cookies = tmp_path / "cookies.txt"
        cookies.write_text("# Netscape HTTP Cookie File\n")
        rig.config = Config(bot_token="x", data_dir=tmp_path, min_free_disk_mb=0,
                            apify_token="t", cookies_file=cookies, download_attempts=1,
                            skip_anonymous_platforms=frozenset({"instagram"}))
        info = album_info(photos=3)
        monkeypatch.setattr(apify, "probe", lambda *a: ClipInfo(
            key=info.key, title="t", items=info.items, source=Source.APIFY))
        monkeypatch.setattr(linking, "link_items", lambda info: None)

    def test_cookies_are_tried_for_the_whole_post(self, rig):
        complete = album_info(photos=4)
        rig.probe(ClipInfo(key="k", title="t", items=complete.items[3:] * 3,
                           source=Source.COOKIES))
        rig.fail({"http://x/1.jpg": unavailable()})
        [album] = rig.deliver().albums
        assert len(album) == 3
        assert album[0].caption is None

    def test_apifys_part_is_sent_when_cookies_fail(self, rig, monkeypatch):
        def refused(*args, **kwargs):
            raise ClipUnavailable("needs a login", "needs_login")
        monkeypatch.setattr(extract, "probe", refused)
        rig.fail({"http://x/1.jpg": unavailable()})
        [album] = rig.deliver().albums
        assert "2 of 3" in album[0].caption
