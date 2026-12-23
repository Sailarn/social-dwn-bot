"""Choosing where state lives, and clearing out what has expired."""

import logging
from dataclasses import dataclass

from src.core.config import Config
from src.storage.cache import FileIdCache
from src.storage.database import Database
from src.storage.pending import PendingReplies
from src.storage.stats import EventLog

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Storage:
    cache: FileIdCache
    events: EventLog
    pending: PendingReplies

    def close(self) -> None:
        """`pending` shares the cache's database, so it closes with it."""
        self.cache.close()
        self.events.close()


def open_databases(config: Config) -> tuple[Database | None, Database | None]:
    """(cache, events). Turso holds both when configured, so they survive a
    host whose disk is wiped on deploy; otherwise one local file each."""
    if config.turso_database_url:
        remote = Database.turso(config.turso_database_url, config.turso_auth_token)
        if remote is not None:
            log.info("storage: turso (%s)", config.turso_database_url)
            return remote, remote
        log.warning("storage: turso unavailable, falling back to local files; "
                    "stats and cache will not survive a redeploy")
    return (Database.local(config.data_dir / "sent_clips.db"),
            Database.local(config.data_dir / "events.db"))


def open_storage(config: Config) -> Storage:
    cache_database, events_database = open_databases(config)
    cache = FileIdCache(cache_database, config.cache_ttl_days)
    expired = cache.prune()
    if expired:
        log.info("pruned %d cache entries older than %d days",
                 expired, config.cache_ttl_days)

    events = EventLog(events_database, config.stats_retention_days, config.event_salt)
    dropped = events.prune()
    if dropped:
        log.info("pruned %d events older than %d days",
                 dropped, config.stats_retention_days)
    # Beside the cache: on Turso it survives a redeploy, which is when it matters.
    return Storage(cache, events, PendingReplies(cache_database))
