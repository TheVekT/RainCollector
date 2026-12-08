"""
Cross-platform window management.

Windows: pygetwindow (Win32 API)
Linux: xdotool via subprocess
"""
from abc import ABC, abstractmethod
import logging
import subprocess
import sys
from typing import Optional

logger = logging.getLogger("raincollector.platform.window_manager")


class PlatformWindow(ABC):
    """Abstract window — unified interface for Win32Window and xdotool."""

    @property
    @abstractmethod
    def title(self) -> str: ...

    @property
    @abstractmethod
    def is_active(self) -> bool: ...

    @property
    @abstractmethod
    def is_minimized(self) -> bool: ...

    @abstractmethod
    def activate(self) -> None: ...

    @abstractmethod
    def restore(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def send_key(self, key: str) -> None:
        """Send a keystroke directly to the window."""
        ...


class WindowManager(ABC):
    """Abstract window manager."""

    @abstractmethod
    def get_windows_by_title(self, title: str) -> list[PlatformWindow]: ...


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------
if sys.platform == "win32":
    import pygetwindow as gw  # type: ignore[import-untyped]

    class _Win32PlatformWindow(PlatformWindow):
        def __init__(self, win: gw.Win32Window):
            self._win: gw.Win32Window = win

        @property
        def title(self) -> str:
            return self._win.title

        @property
        def is_active(self) -> bool:
            return self._win.isActive

        @property
        def is_minimized(self) -> bool:
            return self._win.isMinimized

        def activate(self) -> None:
            self._win.activate()

        def restore(self) -> None:
            self._win.restore()

        def close(self) -> None:
            self._win.close()

        def send_key(self, key: str) -> None:
            import ctypes

            wm_keydown = 0x0100
            wm_keyup = 0x0101

            vk_codes = {
                "F5": 0x74,
                "ENTER": 0x0D,
                "SPACE": 0x20,
            }

            vk_code = vk_codes.get(key.upper())
            if vk_code:
                hwnd = self._win._hWnd
                ctypes.windll.user32.PostMessageW(hwnd, wm_keydown, vk_code, 0)
                ctypes.windll.user32.PostMessageW(hwnd, wm_keyup, vk_code, 0)
            else:
                logger.warning("Key '%s' is not mapped in _Win32PlatformWindow", key)

    class Win32WindowManager(WindowManager):
        def get_windows_by_title(self, title: str) -> list[PlatformWindow]:
            raw = gw.getWindowsWithTitle(title)
            return [_Win32PlatformWindow(w) for w in raw]

# ---------------------------------------------------------------------------
# Linux
# ---------------------------------------------------------------------------
else:

    class _XdotoolPlatformWindow(PlatformWindow):
        """Wrapper around an xdotool window ID."""

        def __init__(self, window_id: str):
            self._wid = window_id
            self._title_cache: Optional[str] = None

        def _run(self, *args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["xdotool", *args],
                capture_output=True,
                text=True,
                check=check,
            )

        def _xprop(self, prop: str) -> str:
            """Read a window property via xprop."""
            result = subprocess.run(
                ["xprop", "-id", self._wid, prop],
                capture_output=True,
                text=True,
            )
            return result.stdout.strip()

        def send_key(self, key: str) -> None:
            """Activate the target window and dispatch the keystroke via xdotool."""
            self._run("windowactivate", "--sync", self._wid)
            self._run("key", "--clearmodifiers", key)

        @property
        def title(self) -> str:
            if self._title_cache is None:
                result = self._run("getwindowname", self._wid)
                self._title_cache = result.stdout.strip() or ""
            return self._title_cache

        @property
        def is_active(self) -> bool:
            result = self._run("getactivewindow")
            active_wid = result.stdout.strip()
            return active_wid == self._wid

        @property
        def is_minimized(self) -> bool:
            out = self._xprop("WM_STATE")
            return "Iconic" in out or "iconic" in out.lower()

        def activate(self) -> None:
            self._run("windowactivate", "--sync", self._wid)

        def restore(self) -> None:
            self._run("windowactivate", "--sync", self._wid)

        def close(self) -> None:
            self._run("windowclose", self._wid)

    _TERMINAL_CLASSES = (
        "terminal",
        "konsole",
        "xterm",
        "alacritty",
        "kitty",
        "urxvt",
        "tilix",
        "terminator",
        "wezterm",
    )
    _BROWSER_CLASSES = (
        "chrome",
        "chromium",
        "google-chrome",
        "brave",
        "vivaldi",
        "firefox",
    )

    class LinuxWindowManager(WindowManager):
        def _search_wids(self, title: str, only_visible: bool) -> list[str]:
            cmd = ["xdotool", "search"]
            if only_visible:
                cmd.append("--onlyvisible")
            cmd.extend(["--name", title])
            result = subprocess.run(cmd, capture_output=True, text=True)
            if not result.stdout.strip():
                return []
            return [wid for wid in result.stdout.strip().split("\n") if wid]

        def get_windows_by_title(self, title: str) -> list[PlatformWindow]:
            wids = self._search_wids(title, only_visible=True)
            if not wids:
                wids = self._search_wids(title, only_visible=False)
            if not wids:
                return []

            browser_windows: list[PlatformWindow] = []
            other_windows: list[PlatformWindow] = []
            for wid in wids:
                win = _XdotoolPlatformWindow(wid)
                wm_class = win._xprop("WM_CLASS").lower()
                if any(term in wm_class for term in _TERMINAL_CLASSES):
                    logger.debug("Skipping terminal window wid=%s (WM_CLASS=%s).", wid, wm_class)
                    continue
                if any(browser in wm_class for browser in _BROWSER_CLASSES):
                    browser_windows.append(win)
                else:
                    other_windows.append(win)

            return browser_windows + other_windows


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------
def get_window_manager() -> WindowManager:
    """Return the window manager appropriate for the current OS."""
    if sys.platform == "win32":
        return Win32WindowManager()
    return LinuxWindowManager()
