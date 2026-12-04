"""Cross-platform browser window wrapper."""
import asyncio
import logging
from typing import Optional

from raincollector.platform import PlatformWindow

default_logger = logging.getLogger("raincollector.window")


class pygetWindow:
    """Async window controller delegating OS operations to PlatformWindow."""

    def __init__(self, window: PlatformWindow, logger_instance: Optional[logging.Logger] = None) -> None:
        self.rain_connected = False
        self.window: PlatformWindow = window
        self.logger = logger_instance or default_logger

    async def focus_window(self) -> bool:
        """Focus and restore the window if minimized. Returns True if active."""
        try:
            if not self.window:
                self.logger.error("Window object is None; cannot set focus.")
                return False
            try:
                if not self.window.is_active:
                    if self.window.is_minimized:
                        self.window.restore()
                        await asyncio.sleep(0.1)
                self.window.activate()
                await asyncio.sleep(0.1)

                if self.window.is_active:
                    self.logger.debug("Window '%s' activated and focused.", self.window.title)
                    await asyncio.sleep(0.2)
                    return True
                self.logger.warning("Window '%s' did not report active after activate().", self.window.title)
            except Exception as exc:
                self.logger.warning("Error during window activate(): %s", exc)
        except Exception as exc:
            self.logger.error("Error setting window focus: %s", exc)
        await asyncio.sleep(0.2)
        return False

    async def refresh_page(self, wait_s: float = 3.0) -> None:
        """Refresh the active browser tab by sending F5 directly to the window."""
        try:
            self.logger.debug("Refreshing page via F5 keystroke...")
            self.window.send_key("F5")
            if wait_s > 0:
                await asyncio.sleep(wait_s)
        except Exception as exc:
            self.logger.error("Failed to refresh page: %s", exc)
