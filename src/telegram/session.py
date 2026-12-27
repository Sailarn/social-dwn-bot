"""The connection to Telegram, patient with media.

aiogram gives every request 60 seconds in all. For media that has to cover our
upload, or Telegram fetching the file itself, so a slow minute looked like a failure
although the post arrived. Everything else keeps the short limit.
"""

from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import EditMessageMedia, SendMediaGroup, SendPhoto, SendVideo

from src.core.limits import MEDIA_SEND_TIMEOUT_SECONDS

_MEDIA_METHODS = (EditMessageMedia, SendMediaGroup, SendPhoto, SendVideo)


class PatientSession(AiohttpSession):
    async def make_request(self, bot, method, timeout=None):  # noqa: ASYNC109 - aiogram's
        if isinstance(method, _MEDIA_METHODS):
            timeout = MEDIA_SEND_TIMEOUT_SECONDS
        return await super().make_request(bot, method, timeout=timeout)
