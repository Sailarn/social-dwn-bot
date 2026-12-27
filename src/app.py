"""Startup, shutdown, and the health endpoint some hosts insist on."""

import asyncio
import contextlib
import logging
import os
import signal
import time

from aiogram import Bot, Dispatcher
from aiohttp import web

from src import startup_report
from src.core import heartbeat
from src.core.config import Config, load_config
from src.core.pacing import Pacer, PlatformPacer
from src.core.queueing import DownloadQueue
from src.core.tracing import RequestIdFilter
from src.media import transcode
from src.storage.opening import Storage, open_storage
from src.storage.ratelimit import RateLimiter
from src.telegram import admin, failures, handlers, reply
from src.telegram.notify import Notifier
from src.telegram.polling_watch import PollingWatch
from src.telegram.services import Services
from src.telegram.session import PatientSession

log = logging.getLogger("socialdl")

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(request_id)s]: %(message)s"


def _configure_logging() -> None:
    """Every line carries the request id, so /errors leads straight to the log."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(), format=LOG_FORMAT
    )
    for handler in logging.getLogger().handlers:
        handler.addFilter(RequestIdFilter())


async def _answer_ok(request: web.Request) -> web.Response:
    return web.Response(text="ok")


async def _start_health_server(host: str, port: int,
                               watch: PollingWatch) -> web.AppRunner:
    """Some free hosts kill a service that never binds a port, and restart one
    whose health check fails."""
    async def answer_health(request: web.Request) -> web.Response:
        if watch.is_stuck():
            log.error("no answer from Telegram for updates: reporting unhealthy")
            return web.Response(status=503, text="not receiving updates")
        return await _answer_ok(request)

    app = web.Application()
    app.router.add_get("/", _answer_ok)
    app.router.add_get("/health", answer_health)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    log.info("health endpoint on %s:%d", host, port)
    return runner


def _build_dispatcher() -> Dispatcher:
    """Admin router first: a catch-all in a router is still checked after it."""
    dispatcher = Dispatcher()
    dispatcher.include_router(admin.router)
    dispatcher.include_router(handlers.router)
    dispatcher.include_router(failures.router)
    return dispatcher


def _build_services(config: Config, bot: Bot, storage: Storage) -> Services:
    return Services(
        cache=storage.cache,
        events=storage.events,
        chat_pacer=Pacer(config.chat_send_interval_seconds),
        platform_pacer=PlatformPacer(config.platform_interval_seconds,
                                     config.platform_cooldown_seconds),
        notifier=Notifier(bot, config.alert_chat_id),
        queue=DownloadQueue(config.max_concurrent_downloads),
        pending=storage.pending,
    )


async def _greet(bot: Bot, config: Config, services: Services,
                 cookies_expire_in: float | None) -> None:
    """What has to be said, and cleared up, before the first update."""
    # Clears any webhook left over from another host. On a home machine the
    # backlog from a long outage is stale; on a host that restarts on its own,
    # it is links people are still waiting for (DROP_PENDING_UPDATES=false).
    await bot.delete_webhook(drop_pending_updates=config.drop_pending_updates)

    abandoned = await reply.abandon_leftovers(bot, services.pending)
    if abandoned:
        log.info("told %d chat(s) their link was dropped by the restart", abandoned)

    if cookies_expire_in is not None:
        await services.notifier.send(
            f"🍪 Instagram session expires in {cookies_expire_in:.0f} days. "
            f"Export cookies again before login-walled posts start failing.")


async def main() -> None:
    _configure_logging()
    config = load_config()
    startup_report.warn_about_access(config)
    cookies_expire_in = startup_report.report_cookies(config)
    # Re-encodes are the one CPU-heavy thing here; keep them serialised.
    transcode.configure(config.max_concurrent_transcodes)

    # Each clean-up is registered as soon as there is something to clean up, so
    # a start that fails half-way still closes what it opened.
    async with contextlib.AsyncExitStack() as cleanup:
        storage = open_storage(config)
        cleanup.callback(storage.close)
        bot = Bot(config.bot_token, session=PatientSession())
        cleanup.push_async_callback(bot.session.close)
        services = _build_services(config, bot, storage)
        watch = PollingWatch()
        bot.session.middleware(watch)
        health_runner = await _start_health_server(
            config.health_host, config.health_port, watch)
        cleanup.push_async_callback(health_runner.cleanup)

        startup_report.log_settings(config)
        await _greet(bot, config, services, cookies_expire_in)
        for pinger in heartbeat.start(config):
            cleanup.callback(pinger.cancel)

        await _build_dispatcher().start_polling(
            bot,
            config=config,
            services=services,
            rate_limiter=RateLimiter(config.rate_limit_per_hour),
            started_at=time.time(),
            handle_signals=False,
        )


def run() -> None:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    task = loop.create_task(main())
    for received in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(received, task.cancel)
    try:
        loop.run_until_complete(task)
    except asyncio.CancelledError:
        log.info("shutting down")
    finally:
        _cancel_leftovers(loop)
        loop.close()


def _cancel_leftovers(loop: asyncio.AbstractEventLoop) -> None:
    """aiogram leaves a few internal waits behind; closing the loop over them
    logs "Task was destroyed but it is pending!" on every shutdown."""
    leftovers = asyncio.all_tasks(loop)
    for leftover in leftovers:
        leftover.cancel()
    loop.run_until_complete(asyncio.gather(*leftovers, return_exceptions=True))
