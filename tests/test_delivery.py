"""The core flow: cache, download, send, record, and what happens when it fails.

This is the path every request takes, and it was the least covered code in the
project — exercised by the load harness but never asserted.
"""

import asyncio
import dataclasses
import time

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMediaGroup
from fakes import FakeBot, FakeMessage, album_info, make_download, make_probe, make_services

from src.core.config import Config
from src.core.errors import ClipRejected, ClipUnavailable
from src.core.pacing import Pacer, PlatformPacer
from src.core.queueing import DownloadQueue
from src.media import extract, fetch
from src.storage.reports import Reports
from src.telegram import delivery, progress
from src.telegram.reply import LOADING_TEXT, NEXT_UP_TEXT

URL = "https://instagram.com/p/ABC/"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    class Rig:
        def __init__(self):
            self.config = Config(bot_token="x", data_dir=tmp_path)
            self.services = make_services(tmp_path)
            self.cache = self.services.cache
            self.events = self.services.events
            self.bot = FakeBot()
            self.probe_calls: list[str] = []
            self.download_calls: list[str] = []

        def stub(self, probe_error=None, download_error=None, info=None, size=2048,
                 probe_seconds=0.0):
            monkeypatch.setattr(extract, "probe", make_probe(
                delay_seconds=probe_seconds, error=probe_error, info=info,
                calls=self.probe_calls))
            monkeypatch.setattr(fetch, "download_items", make_download(
                size_bytes=size, error=download_error, calls=self.download_calls))

        async def deliver(self, url=URL, chat_id=-100, user_id=1):
            message = FakeMessage(chat_id, user_id, url)
            await delivery.deliver_clip(message, self.bot, self.config,
                                        self.services, url)
            return message

        def events_recorded(self):
            return self.events.query("SELECT * FROM events ORDER BY id")

    return Rig()


def run(coro):
    return asyncio.run(coro)


class TestHappyPath:
    def test_downloads_sends_and_caches(self, rig):
        rig.stub()
        message = run(rig.deliver())
        assert message.sends == 1
        assert rig.probe_calls == [URL] and rig.download_calls == [URL]
        # Both keys are written: the URL for an instant repeat, the clip id for
        # the same post arriving as a different link.
        assert rig.cache.get(f"url:{delivery.links.normalize_url(URL)}")
        assert rig.cache.get("Fake:ABC")

    def test_records_a_sent_event(self, rig):
        rig.stub(size=4096)
        run(rig.deliver())
        row = rig.events_recorded()[0]
        assert row["outcome"] == "sent"
        assert row["platform"] == "instagram"
        assert row["kind"] == "video"
        assert row["bytes"] == 4096
        assert row["total_ms"] >= 0
        assert row["request_id"]

    def test_an_album_is_sent_whole_but_not_cached(self, rig):
        """Each image has its own file_id, so there is nothing single to cache."""
        rig.stub(info=album_info(photos=3))
        message = run(rig.deliver())
        assert len(message.albums) == 1
        assert rig.cache.get("Instagram:album") is None


class TestCache:
    def test_url_hit_skips_the_probe_entirely(self, rig):
        """This is what makes a repeat post instant rather than merely faster."""
        rig.stub()
        run(rig.deliver())
        rig.probe_calls.clear()
        rig.download_calls.clear()

        message = run(rig.deliver())
        assert rig.probe_calls == [], "a repeat must not touch the network"
        assert rig.download_calls == []
        assert message.sends == 1
        assert rig.events_recorded()[-1]["outcome"] == "cache_hit"

    def test_clip_hit_probes_but_does_not_download(self, rig):
        """A different link for a post already sent."""
        rig.stub()
        run(rig.deliver(url="https://instagram.com/p/ABC/?igsi=1"))
        rig.download_calls.clear()

        run(rig.deliver(url="https://instagram.com/reel/ABC/"))
        assert rig.download_calls == [], "already have the file_id"

    def test_an_album_starting_with_a_known_clip_is_still_sent_whole(self, rig):
        """X names a video by its own id, so a post that opens with a video sent
        before from another post has the same key."""
        rig.cache.put("Twitter:known", "video:file-id")
        rig.stub(info=album_info(key="Twitter:known", photos=3))
        message = run(rig.deliver())
        assert len(message.albums) == 1


class TestFailures:
    def test_rejection_replies_and_is_counted_but_not_registered(self, rig):
        """Rejections are normal operation; the register is for bugs."""
        rig.stub(probe_error=ClipRejected("needs a login", "needs_login"))
        message = run(rig.deliver())
        assert message.replies == ["⚠️ needs a login"]
        row = rig.events_recorded()[0]
        assert (row["outcome"], row["reason"]) == ("rejected", "needs_login")
        assert Reports(rig.events).recent_errors() == []

    def test_unavailable_is_registered(self, rig):
        rig.stub(probe_error=ClipUnavailable("network problem", "network"))
        run(rig.deliver())
        assert rig.events_recorded()[0]["outcome"] == "unavailable"
        assert len(Reports(rig.events).recent_errors()) == 1

    def test_an_unexpected_error_does_not_leak_details_to_the_chat(self, rig):
        rig.stub(probe_error=RuntimeError("secret internal detail"))
        message = run(rig.deliver())
        assert message.replies == ["⚠️ something went wrong, try again"]
        assert "secret internal detail" not in message.replies[0]
        row = rig.events_recorded()[0]
        assert (row["outcome"], row["reason"]) == ("error", "unhandled")
        assert len(Reports(rig.events).recent_errors()) == 1

    def test_a_silent_telegram_is_not_reported_as_a_failed_post(self, rig, monkeypatch):
        """The post may still arrive, so the reply must not say that it will not."""
        async def unanswered(self, media, **kwargs):
            raise TelegramNetworkError(method=SendMediaGroup(chat_id=1, media=[]),
                                       message="Request timeout error")

        monkeypatch.setattr(FakeMessage, "reply_media_group", unanswered)
        rig.stub(info=album_info(photos=3))
        message = run(rig.deliver())
        assert message.replies == [delivery.UNANSWERED_TEXT]
        row = rig.events_recorded()[0]
        assert (row["outcome"], row["reason"]) == ("error", "telegram_unanswered")
        assert len(Reports(rig.events).recent_errors()) == 1

    def test_a_throttling_platform_is_put_in_cooldown(self, rig):
        """The protection against getting the home IP banned."""
        rig.stub(probe_error=ClipUnavailable("rate limited", "site_throttled"))
        run(rig.deliver())
        assert "instagram" in rig.services.platform_pacer._next_allowed

    def test_other_failures_do_not_trigger_a_cooldown(self, rig):
        rig.stub(probe_error=ClipUnavailable("network problem", "network"))
        run(rig.deliver())
        assert rig.services.platform_pacer._next_allowed == {}

    def test_a_download_failure_still_records_an_event(self, rig):
        rig.stub(download_error=ClipUnavailable("no file", "no_file"))
        run(rig.deliver())
        assert rig.events_recorded()[0]["outcome"] == "unavailable"


class TestPacing:
    def test_the_chat_is_paced_before_sending(self, rig):
        rig.stub()
        rig.services = dataclasses.replace(rig.services, chat_pacer=Pacer(0.05))
        run(rig.deliver())
        assert -100 in rig.services.chat_pacer._next_allowed


class TestPrivacy:
    def test_identifiers_are_hashed_in_the_event_log(self, rig):
        rig.stub()
        run(rig.deliver(chat_id=-1001234567890, user_id=111111111))
        row = rig.events_recorded()[0]
        assert "1001234567890" not in str(row["chat_hash"])
        assert "111111111" not in str(row["user_hash"])


class TestAlerting:
    """A broken platform should be one message, not one per affected post."""

    def test_a_new_failure_alerts(self, rig):
        rig.stub(probe_error=ClipUnavailable("network problem", "network"))
        run(rig.deliver())
        assert len(rig.services.notifier.sent) == 1
        assert "/errors" in rig.services.notifier.sent[0]

    def test_the_same_failure_again_stays_quiet(self, rig):
        rig.stub(probe_error=ClipUnavailable("network problem", "network"))
        for _ in range(4):
            run(rig.deliver())
        assert len(rig.services.notifier.sent) == 1, "only the first occurrence"

    def test_a_rejection_never_alerts(self, rig):
        """Needing a login is normal operation, not something to wake you for."""
        rig.stub(probe_error=ClipRejected("needs a login", "needs_login"))
        run(rig.deliver())
        assert rig.services.notifier.sent == []

    def test_an_unexpected_error_alerts(self, rig):
        rig.stub(probe_error=RuntimeError("boom"))
        run(rig.deliver())
        assert len(rig.services.notifier.sent) == 1

    def test_a_successful_download_is_silent(self, rig):
        rig.stub()
        run(rig.deliver())
        assert rig.services.notifier.sent == []


class TestProgress:
    """The "sending video…" indicator lasts as long as the work."""

    class Bot:
        def __init__(self, fail=False):
            self.actions = 0
            self.fail = fail

        async def send_chat_action(self, chat_id, action):
            self.actions += 1
            if self.fail:
                raise RuntimeError("Too Many Requests")

    def test_repeats_while_the_work_runs_and_stops_after(self, monkeypatch):
        monkeypatch.setattr(progress, "CHAT_ACTION_REFRESH_SECONDS", 0.01)
        bot = self.Bot()

        async def slow_work():
            async with progress.showing_progress(bot, 1):
                await asyncio.sleep(0.05)
            after = bot.actions
            await asyncio.sleep(0.03)
            return after

        after = run(slow_work())
        assert after >= 3, "must be refreshed, not sent once"
        assert bot.actions == after, "must stop when the work is done"

    def test_a_failing_action_never_fails_the_delivery(self, monkeypatch):
        monkeypatch.setattr(progress, "CHAT_ACTION_REFRESH_SECONDS", 0.01)

        async def work():
            async with progress.showing_progress(self.Bot(fail=True), 1):
                await asyncio.sleep(0.03)
            return "done"

        assert run(work()) == "done"


class TestPlaceholder:
    """The link is answered at once; the answer becomes the media later."""

    def test_the_placeholder_becomes_the_video(self, rig):
        rig.stub()
        message = run(rig.deliver())
        assert message.placeholders == [[LOADING_TEXT]]
        assert message.videos and message.replies == [], "only the video is left"
        assert rig.services.pending.take_all() == []

    def test_the_placeholder_becomes_the_error(self, rig):
        """One message on screen, not a placeholder and an error beside it."""
        rig.stub(probe_error=ClipRejected("needs a login", "needs_login"))
        message = run(rig.deliver())
        assert message.placeholders == [[LOADING_TEXT, "⚠️ needs a login"]]
        assert rig.services.pending.take_all() == []

    def test_an_album_replaces_the_placeholder_by_deleting_it(self, rig):
        rig.stub(info=album_info(photos=2))
        message = run(rig.deliver())
        assert len(message.albums) == 1
        assert message.texts[0].deleted

    def test_a_cache_hit_is_too_quick_to_need_one(self, rig):
        rig.stub()
        run(rig.deliver())
        message = run(rig.deliver())
        assert message.sends == 1
        assert message.texts == []

    def test_a_crash_mid_way_leaves_no_placeholder_behind(self, rig):
        rig.stub(probe_error=RuntimeError("boom"))
        message = run(rig.deliver())
        assert message.replies == ["⚠️ something went wrong, try again"]
        assert rig.services.pending.take_all() == []

    def test_a_placeholder_is_remembered_while_the_work_runs(self, rig):
        """What the next start uses to tell people their link was dropped."""
        seen = []
        rig.stub()

        async def go():
            original = delivery._fetch_and_send

            async def spying(*args):
                seen.extend(rig.services.pending.take_all())
                return await original(*args)

            delivery._fetch_and_send = spying
            try:
                return await rig.deliver()
            finally:
                delivery._fetch_and_send = original

        message = run(go())
        assert seen == [(-100, message.texts[0].message_id)]


    def test_a_shutdown_mid_way_leaves_the_placeholder_for_the_next_start(self, rig):
        rig.stub(probe_seconds=0.2)

        async def stopped_mid_way():
            message = FakeMessage(-100, 1, URL)
            task = asyncio.create_task(delivery.deliver_clip(
                message, rig.bot, rig.config, rig.services, URL))
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return message

        message = run(stopped_mid_way())
        assert not message.texts[0].deleted
        assert rig.services.pending.take_all() == [(-100, message.texts[0].message_id)]


class TestQueue:
    def test_a_link_behind_another_says_so_then_loads(self, rig):
        rig.stub(probe_seconds=0.05)
        rig.services = dataclasses.replace(rig.services, queue=DownloadQueue(1))

        async def two_at_once():
            first = asyncio.create_task(rig.deliver(url="https://instagram.com/p/ONE/"))
            await asyncio.sleep(0.01)
            second = await rig.deliver(url="https://instagram.com/p/TWO/")
            return await first, second

        first, second = run(two_at_once())
        assert first.placeholders == [[LOADING_TEXT]]
        assert second.placeholders == [[NEXT_UP_TEXT, LOADING_TEXT]]
        assert first.sends == second.sends == 1, "nothing lost in the line"

    def test_a_burst_is_all_delivered(self, rig):
        rig.stub(probe_seconds=0.01)
        rig.services = dataclasses.replace(rig.services, queue=DownloadQueue(2))

        async def burst():
            return await asyncio.gather(*(
                rig.deliver(url=f"https://instagram.com/p/P{index}/")
                for index in range(6)))

        messages = run(burst())
        assert all(message.sends == 1 for message in messages)
        assert rig.services.queue.free == 2 and rig.services.queue.waiting == 0


class TestPlatformPacing:
    def test_the_platform_is_paced(self, rig):
        rig.stub()
        rig.services = dataclasses.replace(
            rig.services, platform_pacer=PlatformPacer(0.05, 60))
        run(rig.deliver())
        assert "instagram" in rig.services.platform_pacer._next_allowed

    def test_a_cooldown_delays_the_next_request(self, rig):
        """A throttling platform must actually slow us down."""
        rig.stub()
        pacer = PlatformPacer(0, cooldown_seconds=0.08)
        pacer.penalise("instagram")
        rig.services = dataclasses.replace(rig.services, platform_pacer=pacer)

        async def timed():
            started = time.monotonic()
            await rig.deliver()
            return time.monotonic() - started

        assert run(timed()) >= 0.05

    def test_a_cache_hit_does_not_wait_for_the_platform(self, rig):
        """It never asks the platform anything, so a cooldown is no reason to wait."""
        rig.stub()
        run(rig.deliver())
        pacer = PlatformPacer(0, cooldown_seconds=5)
        pacer.penalise("instagram")
        rig.services = dataclasses.replace(rig.services, platform_pacer=pacer)

        async def timed():
            started = time.monotonic()
            await rig.deliver()
            return time.monotonic() - started

        assert run(timed()) < 1
