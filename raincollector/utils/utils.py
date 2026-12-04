"""General utility helpers: event signals and sub-second randomized delays."""
import asyncio
import logging
import random
from typing import Any, Callable, List

logger = logging.getLogger("raincollector.utils")


def rand_float(low: float, high: float, precision: int = 2) -> float:
    """Return a random float in [low, high] rounded to the given decimal precision."""
    if high < low:
        low, high = high, low
    return round(random.uniform(low, high), precision)


async def random_sleep(low: float, high: float, precision: int = 2) -> float:
    """Sleep asynchronously for a randomized duration with sub-second precision."""
    duration = rand_float(low, high, precision=precision)
    if duration > 0:
        await asyncio.sleep(duration)
    return duration


class Signal:
    """Lightweight synchronous signal dispatcher."""

    def __init__(self) -> None:
        self._slots: List[Callable[..., Any]] = []

    def connect(self, slot: Callable[..., Any]) -> None:
        """Register a callback slot for this signal."""
        self._slots.append(slot)

    def emit(self, *args: Any, **kwargs: Any) -> None:
        """Invoke all connected slots, logging any raised exceptions."""
        for slot in list(self._slots):
            try:
                slot(*args, **kwargs)
            except Exception as exc:
                logger.error("Error in signal slot %s: %s", getattr(slot, "__name__", slot), exc)
