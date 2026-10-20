"""How many links are worked on at once, and the line for the rest.

A plain semaphore did the limiting before. It could not say where a request
stood, and that is what lets the placeholder read "2 ahead" instead of looking
stuck.
"""

import asyncio
import contextlib
from collections.abc import Awaitable


class DownloadQueue:
    def __init__(self, slots: int):
        self.capacity = slots
        self._semaphore = asyncio.Semaphore(slots)
        self._busy = 0
        self._waiting = 0

    @property
    def free(self) -> int:
        return self.capacity - self._busy

    @property
    def waiting(self) -> int:
        return self._waiting

    def ahead(self) -> int | None:
        """How many are in line in front of a request joining now.

        None when it would start at once: there is no line to report.
        """
        if self._waiting == 0 and self.free > 0:
            return None
        return self._waiting

    @contextlib.asynccontextmanager
    async def slot(self, first: Awaitable | None = None):
        """Wait in line, then hold a slot for the body.

        `first` is awaited before asking for a slot — the platform's spacing — so
        a paced request is counted as waiting but does not occupy capacity.
        """
        self._waiting += 1
        try:
            if first is not None:
                await first
            await self._semaphore.acquire()
        finally:
            self._waiting -= 1
        self._busy += 1
        try:
            yield
        finally:
            self._busy -= 1
            self._semaphore.release()
