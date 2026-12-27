"""Startup and shutdown: what is opened, in which order, and that it is closed."""

import asyncio
import dataclasses
import socket

import aiohttp
import pytest

from src import app
from src.core.config import Config
from src.storage.opening import open_storage


class FakeSession:
    def __init__(self):
        self.closed = False
        self.middleware = lambda middleware: None

    async def close(self):
        self.closed = True


class FakeBot:
    def __init__(self, token):
        self.session = FakeSession()
        self.sent: list[str] = []
        self.edited: list[tuple[int, int]] = []
        self.dropped_pending = None

    async def delete_webhook(self, drop_pending_updates):
        self.dropped_pending = drop_pending_updates

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append(text)

    async def edit_message_text(self, text, chat_id, message_id):
        self.edited.append((chat_id, message_id))


class FakeDispatcher:
    def __init__(self, poll):
        self.poll = poll
        self.arguments = None

    async def start_polling(self, bot, **arguments):
        self.arguments = arguments
        await self.poll()


@pytest.fixture
def rig(tmp_path, monkeypatch, unused_port):
    class Rig:
        config = Config(bot_token="1:x", data_dir=tmp_path, health_host="127.0.0.1",
                        health_port=unused_port, admin_user_ids=frozenset({7}))
        bot = FakeBot("1:x")
        storage = None
        dispatcher = None

        def start(self, poll=lambda: asyncio.sleep(0)):
            def opened(config):
                self.storage = open_storage(config)
                return self.storage

            self.dispatcher = FakeDispatcher(poll)
            monkeypatch.setattr(app, "load_config", lambda: self.config)
            monkeypatch.setattr(app, "Bot", lambda token, session: self.bot)
            monkeypatch.setattr(app, "open_storage", opened)
            monkeypatch.setattr(app, "_build_dispatcher", lambda: self.dispatcher)
            return asyncio.run(app.main())

        async def health(self):
            url = f"http://127.0.0.1:{unused_port}/health"
            async with aiohttp.ClientSession() as session, session.get(url) as response:
                return response.status, await response.text()

        def is_closed(self):
            return self.bot.session.closed and self.storage.cache._database._closed

    return Rig()


@pytest.fixture
def unused_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_health_answers_while_polling(rig):
    answers = []

    async def poll():
        answers.append(await rig.health())

    rig.start(poll)
    assert answers == [(200, "ok")]


def test_health_fails_when_no_updates_arrive(rig, monkeypatch):
    """The process is alive, and the bot is no use to anyone: 503 is what makes
    the host and the watchdog restart it."""
    monkeypatch.setattr(app.PollingWatch, "is_stuck", lambda self: True)
    answers = []

    async def poll():
        answers.append(await rig.health())

    rig.start(poll)
    assert answers == [(503, "not receiving updates")]


def test_the_bots_requests_are_watched(rig):
    watched = []
    rig.bot.session.middleware = watched.append
    rig.start()
    assert [type(watch) for watch in watched] == [app.PollingWatch]


def test_everything_is_closed_afterwards(rig):
    rig.start()
    assert rig.is_closed()


def test_a_start_that_fails_half_way_closes_what_it_opened(rig):
    """Telegram being unreachable at startup used to skip the clean-up."""
    async def refuse(drop_pending_updates):
        raise ConnectionError("telegram is down")

    rig.bot.delete_webhook = refuse
    with pytest.raises(ConnectionError):
        rig.start()
    assert rig.is_closed()


def test_a_cancelled_run_is_closed_too(rig):
    async def poll():
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        rig.start(poll)
    assert rig.is_closed()


def test_links_dropped_by_the_restart_are_reported(rig):
    storage = open_storage(rig.config)
    storage.pending.add(-100, 5)
    storage.close()

    rig.start()

    assert rig.bot.edited == [(-100, 5)]


@pytest.mark.parametrize("drop", [True, False])
def test_the_backlog_is_kept_or_dropped_as_configured(rig, drop):
    rig.config = dataclasses.replace(rig.config, drop_pending_updates=drop)
    rig.start()
    assert rig.bot.dropped_pending is drop


def test_handlers_get_what_they_ask_for(rig):
    rig.start()
    assert set(rig.dispatcher.arguments) >= {
        "config", "services", "rate_limiter", "started_at"}


def test_admin_commands_are_matched_before_links():
    names = [router.name for router in (app.admin.router, app.handlers.router,
                                        app.failures.router)]
    dispatcher = app._build_dispatcher()
    assert [router.name for router in dispatcher.sub_routers] == names
