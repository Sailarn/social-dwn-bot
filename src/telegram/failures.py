"""Catch-all for handler bugs, so they show up in /errors rather than only in the log.

The delivery path records its own failures. Everything else — a command handler
raising, a Telegram API rejection — used to surface only in the Pi log, which is
exactly where a bug hides when nobody is grepping.
"""

import logging
import traceback

from aiogram import Router
from aiogram.types import ErrorEvent

from src.telegram import error_register
from src.telegram.services import Services

log = logging.getLogger(__name__)
router = Router()


@router.errors()
async def record_unhandled(event: ErrorEvent, services: Services) -> bool:
    """Returning True marks it handled; polling continues either way."""
    error = event.exception
    log.exception("unhandled error while processing an update: %s", error)
    try:
        await error_register.register(services, error, platform="bot", url="",
                                      detail=traceback.format_exc())
    except Exception:
        # The error handler must never raise.
        log.exception("could not record the error above")
    return True
