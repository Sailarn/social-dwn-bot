"""A dead-man's switch, so silence is noticed.

Alerts can only fire while the bot is alive. If the host goes down, the internet
drops, or the process hangs, nothing reports it — the bot simply stops existing
and the failure looks identical to nobody sending links.

This pings a URL on a schedule. A monitoring service (Healthchecks.io, Better
Stack, cron-job.org) notifies you when the pings stop. Outbound only, so it adds
no inbound exposure.

The same loop keeps a free Render service awake by pinging its own public URL.
"""

import asyncio
import logging
import time

import aiohttp

from src.core.config import Config

log = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 15
# Often enough to see in the log when the pings stopped, rare enough to ignore.
REPORT_INTERVAL_SECONDS = 3600


def start(config: Config) -> list[asyncio.Task]:
    """The pings this host needs, already running. Cancel them to stop."""
    pingers = []
    if config.heartbeat_url:
        pingers.append(asyncio.create_task(
            run(config.heartbeat_url, config.heartbeat_interval_seconds)))
    else:
        log.info("no HEARTBEAT_URL: nothing will notice if this process stops")
    if config.keep_awake_url:
        pingers.append(asyncio.create_task(run(
            config.keep_awake_url, config.keep_awake_interval_seconds, name="keep-awake")))
    return pingers


async def run(url: str, interval_seconds: float, name: str = "heartbeat") -> None:
    """Ping forever. Never raises: a monitoring failure must not stop the bot."""
    log.info("%s every %.0fs", name, interval_seconds)
    answered = 0
    reported_at = time.monotonic()
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
                ) as response:
                    if response.status >= 400:
                        log.warning("%s returned %s", name, response.status)
                    else:
                        answered += 1
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                log.warning("%s failed: %s", name, error)
            if time.monotonic() - reported_at >= REPORT_INTERVAL_SECONDS:
                log.info("%s: %d pings answered since the last report", name, answered)
                answered, reported_at = 0, time.monotonic()
            await asyncio.sleep(interval_seconds)
