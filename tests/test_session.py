"""How long Telegram is given to answer each kind of request."""

import asyncio

import pytest
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import (
    EditMessageMedia,
    EditMessageText,
    GetUpdates,
    SendMediaGroup,
    SendPhoto,
    SendVideo,
)
from aiogram.types import InputMediaPhoto

from src.core.limits import MEDIA_SEND_TIMEOUT_SECONDS
from src.telegram.session import PatientSession

PHOTO = InputMediaPhoto(media="x")


@pytest.fixture
def asked(monkeypatch):
    """The timeout each request reached aiogram's own session with."""
    timeouts = []

    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - aiogram's
        timeouts.append(timeout)

    monkeypatch.setattr(AiohttpSession, "make_request", make_request)
    return timeouts


def ask(method, **kwargs):
    asyncio.run(Bot("1:x", session=PatientSession())(method, **kwargs))


@pytest.mark.parametrize("method", [
    SendVideo(chat_id=1, video="x"),
    SendPhoto(chat_id=1, photo="x"),
    SendMediaGroup(chat_id=1, media=[PHOTO]),
    EditMessageMedia(media=PHOTO),
])
def test_media_gets_longer(asked, method):
    ask(method)
    assert asked == [MEDIA_SEND_TIMEOUT_SECONDS]


def test_text_keeps_the_usual_timeout(asked):
    ask(EditMessageText(text="x"))
    assert asked == [None]


def test_a_poll_keeps_the_timeout_it_was_given(asked):
    ask(GetUpdates(), request_timeout=70)
    assert asked == [70]
