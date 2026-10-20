"""The line for downloads: capacity, and knowing where a request stands."""

import asyncio

import pytest

from src.core.queueing import DownloadQueue


def run(coro):
    return asyncio.run(coro)


class TestAhead:
    def test_nobody_ahead_and_a_free_slot_means_no_line(self):
        assert DownloadQueue(2).ahead() is None

    def test_all_slots_busy_means_next_up(self):
        async def check():
            queue = DownloadQueue(1)
            async with queue.slot():
                return queue.ahead()

        assert run(check()) == 0

    def test_counts_those_waiting_in_front(self):
        async def check():
            queue = DownloadQueue(1)
            release = asyncio.Event()

            async def hold():
                async with queue.slot():
                    await release.wait()

            tasks = [asyncio.create_task(hold()) for _ in range(3)]
            await asyncio.sleep(0)
            ahead = queue.ahead()
            release.set()
            await asyncio.gather(*tasks)
            return ahead, queue.waiting, queue.free

        assert run(check()) == (2, 0, 1)


class TestSlots:
    def test_never_more_at_once_than_capacity(self):
        async def check():
            queue = DownloadQueue(2)
            running = peak = 0

            async def work():
                nonlocal running, peak
                async with queue.slot():
                    running += 1
                    peak = max(peak, running)
                    await asyncio.sleep(0.01)
                    running -= 1

            await asyncio.gather(*(work() for _ in range(6)))
            return peak

        assert run(check()) == 2

    def test_a_paced_request_waits_without_taking_a_slot(self):
        """The platform's spacing must not occupy capacity."""
        async def check():
            queue = DownloadQueue(1)
            seen = {}

            async def pacing():
                seen["free"], seen["waiting"] = queue.free, queue.waiting

            async with queue.slot(pacing()):
                pass
            return seen

        assert run(check()) == {"free": 1, "waiting": 1}

    def test_a_failure_in_the_body_frees_the_slot(self):
        async def check():
            queue = DownloadQueue(1)
            with pytest.raises(RuntimeError):
                async with queue.slot():
                    raise RuntimeError("boom")
            return queue.free, queue.waiting

        assert run(check()) == (1, 0)

    def test_a_cancelled_waiter_leaves_the_line(self):
        async def check():
            queue = DownloadQueue(1)
            async with queue.slot():
                async def wait_in_line():
                    async with queue.slot():
                        pass

                waiter = asyncio.create_task(wait_in_line())
                await asyncio.sleep(0)
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
                waiting = queue.waiting
            return waiting, queue.free

        assert run(check()) == (0, 1)
