"""Recording an unexpected failure, and telling the operator if it is a new one."""

import asyncio
import logging

from src.core.tracing import current_request_id
from src.telegram import notify
from src.telegram.services import Services

log = logging.getLogger(__name__)


async def register(services: Services, error: Exception, *, platform: str,
                   url: str, detail: str) -> None:
    """Only the first occurrence alerts, so a broken platform is one message
    rather than one per affected post."""
    fingerprint, is_new = await asyncio.to_thread(
        services.events.record_error,
        platform=platform,
        error_type=type(error).__name__,
        message=str(error),
        url=url,
        detail=detail,
        request_id=current_request_id.get(),
    )
    if not is_new:
        return
    log.warning("new unique error %s on %s: %s", fingerprint, platform, error)
    await services.notifier.send(
        notify.new_error_alert(fingerprint, platform, str(error)))
