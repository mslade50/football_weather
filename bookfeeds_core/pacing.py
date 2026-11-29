"""Request-start spacing and shared cooldowns for an asyncio event loop."""

import asyncio
from collections.abc import Awaitable, Callable


class RequestPacer:
    """Space starts within one async client/loop, even when requests overlap."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next_at = 0.0

    def defer(self, seconds: float) -> None:
        """Extend this loop's shared cooldown without moving it earlier."""
        clock = self._clock or asyncio.get_running_loop().time
        self._next_at = max(self._next_at, clock() + seconds)

    async def wait(self, interval: float) -> None:
        async with self._lock:
            clock = self._clock or asyncio.get_running_loop().time
            sleep = self._sleep or asyncio.sleep
            while (delay := self._next_at - clock()) > 0:
                await sleep(delay)
            self._next_at = clock() + max(0.0, interval)
