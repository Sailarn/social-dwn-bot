"""Retrying the operations that are worth retrying."""

import asyncio
import logging
import subprocess

from src.core.errors import ClipRejected, ClipUnavailable

log = logging.getLogger(__name__)

FIRST_DELAY_SECONDS = 2
THROTTLED = "site_throttled"
# The same link gives the same silent file; the pipeline moves on instead.
MISSING_AUDIO = "missing_audio"
# Minutes of ffmpeg that ran out of time would only run out of it again.
CONVERSION_TIMEOUT = "conversion_timeout"
NOT_WORTH_RETRYING = frozenset({THROTTLED, MISSING_AUDIO, CONVERSION_TIMEOUT})


async def with_retries(operation, attempts: int, label: str):
    """Retry a blocking operation with backoff.

    ClipRejected is never retried, and neither is a throttle: asking again
    within seconds is what deepens it. The platform cooldown handles it instead.
    Nor is anything that would end the same way: see NOT_WORTH_RETRYING.
    """
    delay_seconds = FIRST_DELAY_SECONDS
    last_error: Exception | None = None

    for attempt in range(1, attempts + 1):
        try:
            return await asyncio.to_thread(operation)
        except ClipRejected:
            raise
        except (ClipUnavailable, OSError, subprocess.SubprocessError) as error:
            if getattr(error, "reason", None) in NOT_WORTH_RETRYING:
                raise
            last_error = error
            log.warning("%s attempt %d/%d failed: %s", label, attempt, attempts, error)
            if attempt < attempts:
                await asyncio.sleep(delay_seconds)
                delay_seconds *= 2

    if isinstance(last_error, ClipUnavailable):
        raise last_error   # as it is: an incomplete album carries its files
    raise ClipUnavailable(
        str(last_error) if last_error else "gave up",
        getattr(last_error, "reason", None),
    )
