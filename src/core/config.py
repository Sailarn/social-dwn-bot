"""Runtime configuration, read once from the environment."""

import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from src.core import cookies
from src.core.limits import TELEGRAM_UPLOAD_LIMIT_MB

log = logging.getLogger(__name__)

def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    return raw in {"1", "true", "yes", "on"} if raw else default


def _keep_awake_url() -> str:
    """KEEP_AWAKE_URL if set ("off" disables it); on Render, its own /health.

    Render sets RENDER_EXTERNAL_URL itself, so on Render this needs no config.
    """
    raw = os.environ.get("KEEP_AWAKE_URL", "").strip()
    if raw.lower() in {"off", "false", "0", "no"}:
        return ""
    if raw:
        return raw
    external = os.environ.get("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
    return f"{external}/health" if external else ""


def _id_set_env(name: str) -> set[int]:
    raw = os.environ.get(name, "").strip()
    return {int(part) for part in raw.replace(",", " ").split()} if raw else set()


@dataclass(frozen=True)
class Config:
    bot_token: str
    allowed_user_ids: set[int] = field(default_factory=set)
    allowed_chat_ids: set[int] = field(default_factory=set)
    admin_user_ids: set[int] = field(default_factory=set)
    alert_chat_id: int | None = None
    max_duration_seconds: int = 300
    max_filesize_mb: int = TELEGRAM_UPLOAD_LIMIT_MB
    max_concurrent_downloads: int = 3
    max_concurrent_transcodes: int = 1
    chat_send_interval_seconds: float = 3.0
    platform_interval_seconds: float = 2.0
    platform_cooldown_seconds: float = 60.0
    min_free_disk_mb: int = 500
    min_free_memory_mb: int = 200
    cache_ttl_days: int = 30
    stats_retention_days: int = 90
    rate_limit_per_hour: int = 30
    download_attempts: int = 3
    data_dir: Path = Path("data")
    cookies_file: Path | None = None
    health_port: int = 7860
    health_host: str = "0.0.0.0"
    heartbeat_url: str = ""
    heartbeat_interval_seconds: float = 300.0
    keep_awake_url: str = ""
    keep_awake_interval_seconds: float = 300.0
    cookie_warn_days: float = 14.0
    event_salt: str = ""
    drop_pending_updates: bool = True
    on_render: bool = False
    cookies_on_throttle: bool = False
    turso_database_url: str = ""
    turso_auth_token: str = ""
    apify_token: str = ""
    skip_anonymous_platforms: frozenset[str] = frozenset()

    @property
    def max_filesize_bytes(self) -> int:
        return self.max_filesize_mb * 1024 * 1024

    @property
    def is_open_to_everyone(self) -> bool:
        return not self.allowed_user_ids and not self.allowed_chat_ids

    def is_admin(self, user_id: int) -> bool:
        """Admin commands fail closed: with no admins set, nobody qualifies.

        The bot may be open to everyone, so an ungated /stats would hand usage
        data to strangers.
        """
        return user_id in self.admin_user_ids

    def is_allowed(self, user_id: int, chat_id: int) -> bool:
        """A user may be trusted directly, or by being in a trusted chat."""
        if self.is_open_to_everyone:
            return True
        return user_id in self.allowed_user_ids or chat_id in self.allowed_chat_ids


def _resolve_cookies(configured_path: str, data_dir: Path) -> Path | None:
    """A cookies file that was asked for but is missing must not pass silently.

    Hosts with an ephemeral disk cannot keep a file between restarts, so the
    cookies may instead arrive base64-encoded in COOKIES_B64 and are written
    out on every start.
    """
    if not configured_path:
        encoded = os.environ.get("COOKIES_B64", "").strip()
        if not encoded:
            return None
        return cookies.write_from_base64(encoded, data_dir / "cookies.txt")
    path = Path(configured_path)
    if not path.is_file():
        log.warning("COOKIES_FILE is set to %s but there is no file there; "
                    "continuing without cookies", path)
        return None
    return path


def load_config() -> Config:
    # Docker and systemd load .env for us; PM2 and a bare shell do not.
    # Real environment variables still win over the file.
    load_dotenv()

    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        # The first thing a new user can get wrong, so say it plainly rather
        # than showing them a traceback.
        print("BOT_TOKEN is not set.\n"
              "  cp .env.example .env   then put your @BotFather token in it",
              file=sys.stderr)
        raise SystemExit(1)

    data_dir = Path(os.environ.get("DATA_DIR", "data"))
    cookies_file = _resolve_cookies(os.environ.get("COOKIES_FILE", "").strip(), data_dir)

    admins = _id_set_env("ADMIN_USER_IDS")
    requested_mb = _int_env("MAX_FILESIZE_MB", TELEGRAM_UPLOAD_LIMIT_MB)

    return Config(
        bot_token=token,
        allowed_user_ids=_id_set_env("ALLOWED_USER_IDS"),
        allowed_chat_ids=_id_set_env("ALLOWED_CHAT_IDS"),
        admin_user_ids=admins,
        # Alerts go to ALERT_CHAT_ID, or to the single admin if there is
        # one, so the common case needs no extra configuration.
        alert_chat_id=_int_env("ALERT_CHAT_ID", 0) or (min(admins) if admins else None),
        max_duration_seconds=_int_env("MAX_DURATION_SECONDS", 300),
        max_filesize_mb=min(requested_mb, TELEGRAM_UPLOAD_LIMIT_MB),
        # No slots would leave every link waiting for ever.
        max_concurrent_downloads=max(_int_env("MAX_CONCURRENT_DOWNLOADS", 3), 1),
        max_concurrent_transcodes=_int_env("MAX_CONCURRENT_TRANSCODES", 1),
        chat_send_interval_seconds=_float_env("CHAT_SEND_INTERVAL_SECONDS", 3.0),
        platform_interval_seconds=_float_env("PLATFORM_INTERVAL_SECONDS", 2.0),
        platform_cooldown_seconds=_float_env("PLATFORM_COOLDOWN_SECONDS", 60.0),
        min_free_disk_mb=_int_env("MIN_FREE_DISK_MB", 500),
        min_free_memory_mb=_int_env("MIN_FREE_MEMORY_MB", 200),
        cache_ttl_days=_int_env("CACHE_TTL_DAYS", 30),
        stats_retention_days=_int_env("STATS_RETENTION_DAYS", 90),
        rate_limit_per_hour=_int_env("RATE_LIMIT_PER_HOUR", 30),
        download_attempts=_int_env("DOWNLOAD_ATTEMPTS", 3),
        data_dir=data_dir,
        cookies_file=cookies_file,
        health_port=_int_env("PORT", 7860),
        health_host=os.environ.get("HEALTH_HOST", "0.0.0.0").strip() or "0.0.0.0",
        # Identifiers in the event log are hashed, never stored raw. Deriving the
        # salt from the token keeps it stable across restarts with no extra config.
        event_salt=os.environ.get("EVENT_SALT", "").strip() or token,
        heartbeat_url=os.environ.get("HEARTBEAT_URL", "").strip(),
        heartbeat_interval_seconds=_float_env("HEARTBEAT_INTERVAL_SECONDS", 300.0),
        # A free Render service sleeps after 15 minutes with no inbound request.
        # Its own public URL goes out through Render's edge and back in, so it
        # counts; every 5 minutes leaves room for a missed ping or two.
        keep_awake_url=_keep_awake_url(),
        keep_awake_interval_seconds=_float_env("KEEP_AWAKE_INTERVAL_SECONDS", 300.0),
        cookie_warn_days=_float_env("COOKIE_WARN_DAYS", 14.0),
        drop_pending_updates=_bool_env("DROP_PENDING_UPDATES", True),
        # Render sets this itself; it decides where /errors points for the log.
        on_render=_bool_env("RENDER", False),
        cookies_on_throttle=_bool_env("COOKIES_ON_THROTTLE", False),
        turso_database_url=os.environ.get("TURSO_DATABASE_URL", "").strip(),
        turso_auth_token=os.environ.get("TURSO_AUTH_TOKEN", "").strip(),
        apify_token=os.environ.get("APIFY_TOKEN", "").strip(),
        skip_anonymous_platforms=frozenset(
            os.environ.get("SKIP_ANONYMOUS_PLATFORMS", "").replace(",", " ").lower().split()),
    )
