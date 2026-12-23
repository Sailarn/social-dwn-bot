"""Times after a link: the part of the video to send."""

import pytest

from src.core.config import Config
from src.core.errors import ClipRejected
from src.core.models import ClipInfo, MediaItem, MediaKind
from src.media.cut import Cut, find_cut, fit

LINK = "https://www.instagram.com/reel/ABC/?igsh=1"
CONFIG = Config(bot_token="x")   # 5 minutes


@pytest.mark.parametrize(("times", "expected"), [
    ("0 5", Cut(0, 5)),
    ("6 23", Cut(6, 23)),
    ("0 0:05", Cut(0, 5)),
    ("0 10:23", Cut(0, 623)),
    ("1:10 1:25", Cut(70, 85)),
    ("50 1:10", Cut(50, 70)),
    ("  0   5  look at this", Cut(0, 5)),
])
def test_reads_the_times(times, expected):
    assert find_cut(f"{LINK} {times}") == expected


@pytest.mark.parametrize("rest", [
    "", "5", "5 5", "23 6", "0 1:75", "a b", "2 friends", "look 0 5", "-1 5", "0 5s",
    "0 1:2:3", "0 5.5", "0,5",
])
def test_anything_else_means_the_whole_video(rest):
    assert find_cut(f"{LINK} {rest}") is None


def test_times_before_the_link_or_without_one_mean_nothing():
    assert find_cut(f"0 5 {LINK}") is None
    assert find_cut("0 5") is None


def video(seconds):
    return MediaItem(kind=MediaKind.VIDEO, duration_seconds=seconds)


def post(*items):
    return ClipInfo(key="k", title="t", items=items)


def test_the_end_is_limited_to_the_video():
    assert fit(post(video(20)), Cut(6, 60), CONFIG)[1] == Cut(6, 20)


def test_a_part_of_a_long_video_is_allowed():
    assert fit(post(video(1200)), Cut(600, 900), CONFIG)[1] == Cut(600, 900)


def test_a_part_over_the_limit_is_refused():
    with pytest.raises(ClipRejected) as caught:
        fit(post(video(1200)), Cut(0, 623), CONFIG)
    assert caught.value.reason == "cut_too_long"
    assert "10m23s" in str(caught.value)


@pytest.mark.parametrize("cut", [Cut(30, 40), Cut(0, 20), Cut(0, 99)])
def test_past_the_end_or_all_of_it_is_the_whole_video(cut):
    info = post(video(20))
    assert fit(info, cut, CONFIG) == (info, None)


def test_the_whole_of_a_long_video_is_still_too_long():
    with pytest.raises(ClipRejected) as caught:
        fit(post(video(400)), Cut(500, 510), CONFIG)
    assert caught.value.reason == "too_long"


def test_photos_and_albums_ignore_the_times():
    photo = MediaItem(kind=MediaKind.PHOTO, image_url="http://x/1.jpg")
    assert fit(post(photo), Cut(0, 5), CONFIG) == (post(photo), None)
    album = post(photo, video(10), video(900))
    assert fit(album, Cut(0, 5), CONFIG) == (post(photo, video(10)), None)


def test_an_unknown_length_is_settled_after_the_download():
    assert fit(post(video(0)), Cut(3, 9), CONFIG)[1] == Cut(3, 9)
