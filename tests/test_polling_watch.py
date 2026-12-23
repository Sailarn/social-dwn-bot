"""Noticing that Telegram has stopped answering, driven through aiogram's own
request path."""

import asyncio

import pytest
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetMe, GetUpdates

from src.telegram import polling_watch
from src.telegram.polling_watch import STUCK_AFTER_SECONDS, PollingWatch


class Clock:
    now = 1000.0

    def monotonic(self):
        return self.now


class FakeSession(BaseSession):
    error: Exception | None = None

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - aiogram's own signature
        if self.error:
            raise self.error
        return []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(polling_watch, "time", clock)
    return clock


@pytest.fixture
def session():
    return FakeSession()


@pytest.fixture
def watch(clock, session):
    watch = PollingWatch()
    session.middleware(watch)
    return watch


def ask(session, method):
    asyncio.run(Bot("1:x", session=session)(method))


def test_a_start_gets_time_to_connect(watch, clock):
    assert not watch.is_stuck()
    clock.now += STUCK_AFTER_SECONDS - 1
    assert not watch.is_stuck()


def test_silence_is_noticed(watch, clock):
    clock.now += STUCK_AFTER_SECONDS + 1
    assert watch.is_stuck()


def test_an_empty_answer_is_an_answer(watch, clock, session):
    """Nobody writing to the bot for hours is not a fault."""
    clock.now += STUCK_AFTER_SECONDS - 1
    ask(session, GetUpdates())
    clock.now += STUCK_AFTER_SECONDS - 1
    assert not watch.is_stuck()


def test_a_failed_poll_does_not_count(watch, clock, session):
    clock.now += STUCK_AFTER_SECONDS + 1
    session.error = TelegramNetworkError(method=GetUpdates(), message="down")
    with pytest.raises(TelegramNetworkError):
        ask(session, GetUpdates())
    assert watch.is_stuck()


def test_other_requests_do_not_count(watch, clock, session):
    """Sending can work while no updates arrive."""
    clock.now += STUCK_AFTER_SECONDS + 1
    ask(session, GetMe())
    assert watch.is_stuck()


def test_it_recovers(watch, clock, session):
    clock.now += STUCK_AFTER_SECONDS + 1
    ask(session, GetUpdates())
    assert not watch.is_stuck()
