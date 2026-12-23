"""What the log says at startup: the settings in force, and what is missing."""

import logging
from pathlib import Path

import yt_dlp

import src
from src.core import cookies
from src.core.config import Config

log = logging.getLogger("socialdl")


def report_cookies(config: Config) -> float | None:
    """Days remaining when the session is close enough to expiry to say so.

    Read from the cookie file's own expiry fields rather than its age: a freshly
    exported file can still hold a nearly-dead session.
    """
    if config.cookies_file is None:
        log.info("no cookies file: login-walled posts will be refused")
        return None

    remaining = cookies.days_until_expiry(Path(config.cookies_file))
    if remaining is None:
        log.info("cookies loaded from %s (no expiry found)", config.cookies_file)
        return None

    log.info("cookies loaded from %s (session expires in %.0f days)",
             config.cookies_file, remaining)
    if remaining <= config.cookie_warn_days:
        log.warning("instagram session expires in %.0f days; export cookies again",
                    remaining)
        return remaining
    return None


def warn_about_access(config: Config) -> None:
    if config.is_open_to_everyone:
        log.warning(
            "open to everyone: any user in any chat may use this bot. The %d/hour "
            "per-user rate limit is the only brake. Set ALLOWED_USER_IDS or "
            "ALLOWED_CHAT_IDS in .env to restrict it.",
            config.rate_limit_per_hour,
        )
    if not config.admin_user_ids:
        log.warning("ADMIN_USER_IDS is empty: /stats, /errors and /health are disabled")


def log_settings(config: Config) -> None:
    # yt-dlp's version, because a stale one is the first suspect when a site breaks.
    log.info("social-download-tg v%s, yt-dlp %s",
             src.__version__, yt_dlp.version.__version__)
    log.info(
        "polling: max %ds, max %dMB, %d concurrent, %d/hour, cache ttl %dd, stats %dd",
        config.max_duration_seconds, config.max_filesize_mb,
        config.max_concurrent_downloads, config.rate_limit_per_hour,
        config.cache_ttl_days, config.stats_retention_days,
    )
    log.info(
        "limits: %.0fs per chat, %.0fs per platform, %.0fs cooldown, "
        "%d transcode(s), floors %dMB disk / %dMB ram",
        config.chat_send_interval_seconds, config.platform_interval_seconds,
        config.platform_cooldown_seconds, config.max_concurrent_transcodes,
        config.min_free_disk_mb, config.min_free_memory_mb,
    )
