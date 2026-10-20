"""Placeholders the bot has posted but not yet turned into an answer.

A placeholder says "loading…" while a link is worked on. If the process dies
part-way, the work is gone but the placeholder is not: without a record of it,
it would say "loading…" forever. On the next start every row left here is a
link that was dropped, and the bot says so.
"""

import logging

from src.storage.database import Database

log = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_replies (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now')),
    PRIMARY KEY (chat_id, message_id)
);
"""


class PendingReplies:
    """Disables itself rather than crash the bot: no database, no cleanup."""

    def __init__(self, database: Database | None):
        self._database = database if database and database.create(_SCHEMA) else None
        if database is not None and self._database is None:
            log.warning("pending replies disabled: a restart may leave placeholders")

    def add(self, chat_id: int, message_id: int) -> None:
        if self._database is None:
            return
        self._database.execute(
            "INSERT OR REPLACE INTO pending_replies (chat_id, message_id) VALUES (?, ?)",
            (chat_id, message_id),
        )

    def remove(self, chat_id: int, message_id: int) -> None:
        if self._database is None:
            return
        self._database.execute(
            "DELETE FROM pending_replies WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )

    def take_all(self) -> list[tuple[int, int]]:
        """Every placeholder left by an earlier process, forgotten as it is read.

        Only called at startup, before polling, so nothing new can arrive
        between the read and the delete.
        """
        if self._database is None:
            return []
        rows = self._database.query(
            "SELECT chat_id, message_id FROM pending_replies ORDER BY created_at")
        self._database.execute("DELETE FROM pending_replies")
        return [(row["chat_id"], row["message_id"]) for row in rows]

    def close(self) -> None:
        if self._database is not None:
            self._database.close()
