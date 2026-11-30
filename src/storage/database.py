"""One connection to wherever the bot keeps its state.

Locally that is a SQLite file. On a host whose disk is wiped on every deploy
(Render), it is a Turso database — SQLite over the network — so the re-send
cache and the stats survive. The SQL is the same for both.

Storage is a convenience, never a dependency: a failed query is logged and
answered with "nothing", so a database outage costs cache hits and stats, not
deliveries.
"""

import contextlib
import logging
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

# sqlite3 raises its own errors; libsql raises ValueError for everything,
# network failures included.
STORAGE_ERRORS = (sqlite3.Error, OSError, ValueError)


def _is_expired_stream(error: Exception) -> bool:
    """Turso closes a stream left idle; the connection keeps using its id and
    every call after that is a 404 "stream not found" until it is reopened."""
    return "stream not found" in str(error) or "stream expired" in str(error)


class Database:
    """Thread-safe, dict rows, and failures become warnings.

    Calls block: from async code, run them in a worker thread. A remote query
    that hangs must not freeze polling.

    `reconnect`, for a remote database, opens a new connection: a call that
    finds its stream expired reopens and runs once more.
    """

    def __init__(self, connection, label: str,
                 reconnect: Callable[[], object] | None = None):
        self._connection = connection
        self._label = label
        self._reconnect = reconnect
        self._lock = threading.Lock()
        self._closed = False

    @classmethod
    def local(cls, path: Path) -> "Database | None":
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(path, check_same_thread=False)
        except STORAGE_ERRORS as error:
            log.warning("storage disabled (%s): %s", path, error)
            return None
        return cls(connection, str(path))

    @classmethod
    def turso(cls, url: str, auth_token: str) -> "Database | None":
        """Remote only: every query goes to Turso, nothing is kept on disk."""
        try:
            # Imported here: only Turso hosts need it, and it has no wheel for
            # the Pi's ARM Python.
            import libsql

            def connect():
                connection = libsql.connect(database=url, auth_token=auth_token)
                # Connecting is lazy; a bad URL or token only shows on first use.
                connection.execute("SELECT 1").fetchall()
                return connection

            connection = connect()
        except ImportError:
            log.warning("TURSO_DATABASE_URL is set but the libsql package is "
                        "not installed")
            return None
        except STORAGE_ERRORS as error:
            log.warning("could not reach Turso at %s: %s", url, error)
            return None
        return cls(connection, url, reconnect=connect)

    @property
    def label(self) -> str:
        return self._label

    def create(self, schema: str) -> bool:
        """Run CREATE ... IF NOT EXISTS statements. False if it failed."""
        def run(connection):
            connection.executescript(schema)
            connection.commit()
            return True

        return self._run(run, "could not create tables in %s: %s", False)

    def execute(self, sql: str, parameters: tuple = ()) -> int | None:
        """Run a write and commit it. Rows affected, or None if it failed."""
        def run(connection):
            cursor = connection.execute(sql, parameters)
            connection.commit()
            return cursor.rowcount

        return self._run(run, "storage write failed (%s): %s", None)

    def query(self, sql: str, parameters: tuple = ()) -> list[dict]:
        def run(connection):
            cursor = connection.execute(sql, parameters)
            columns = [column[0] for column in cursor.description or ()]
            return [dict(zip(columns, row, strict=True))
                    for row in cursor.fetchall()]

        return self._run(run, "storage read failed (%s): %s", [])

    def _run(self, operation, failure: str, nothing):
        """`operation(connection)`, with one reopen and retry when the remote
        stream has expired. A failure is logged and answered with `nothing`."""
        with self._lock:
            try:
                try:
                    return operation(self._connection)
                except STORAGE_ERRORS as error:
                    if self._reconnect is None or not _is_expired_stream(error):
                        raise
                    log.info("storage stream expired (%s); reconnecting", self._label)
                    # Opened before the old one is closed: if Turso is down too,
                    # the next call still sees the expired stream and tries again.
                    fresh = self._reconnect()
                    with contextlib.suppress(*STORAGE_ERRORS):
                        self._connection.close()
                    self._connection = fresh
                    return operation(fresh)
            except STORAGE_ERRORS as error:
                log.warning(failure, self._label, error)
                return nothing

    def close(self) -> None:
        """Idempotent: the cache and the event log may share one database."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            with contextlib.suppress(*STORAGE_ERRORS):
                self._connection.close()
