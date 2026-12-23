"""Whether Telegram still answers our requests for updates.

aiogram retries a failing poll for ever, so a process that receives nothing looks
perfectly alive from outside. `/health` asks here instead.
"""

import time

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.methods import GetUpdates

# A poll with nothing to report still ends within about a minute. Several missed in
# a row are a fault, and a restart by the host is the cure worth trying.
STUCK_AFTER_SECONDS = 300


class PollingWatch(BaseRequestMiddleware):
    """Added to the bot's session, where it sees every request go by."""

    def __init__(self):
        self._answered_at = time.monotonic()   # a start gets the same time

    async def __call__(self, make_request, bot, method):
        response = await make_request(bot, method)
        if isinstance(method, GetUpdates):
            self._answered_at = time.monotonic()
        return response

    def is_stuck(self) -> bool:
        return time.monotonic() - self._answered_at > STUCK_AFTER_SECONDS
