"""
Cross-platform browser profile shortcut / script launcher.

Windows: os.startfile() for .lnk shortcuts
Linux: subprocess.Popen(["bash", path]) for .sh scripts
"""
from abc import ABC, abstractmethod
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Optional

logger = logging.getLogger("raincollector.platform.launcher")


class Launcher(ABC):
    """Abstract shortcut launcher."""

    @abstractmethod
    def launch(self, path: Path) -> Optional[subprocess.Popen]:
        """Launch a shortcut/script as a separate process. Returns Popen or None."""
        ...

    @abstractmethod
    def terminate(self, proc: Optional[subprocess.Popen], grace_s: float = 3.0) -> None:
        """Terminate a previously launched process gracefully, escalating if needed."""
        ...

    @abstractmethod
    def get_shortcut_glob(self) -> str:
        """Return a glob pattern for shortcuts (e.g. '*.lnk' or '*.sh')."""
        ...


class WindowsLauncher(Launcher):
    """Windows: os.startfile() for .lnk shortcuts."""

    def launch(self, path: Path) -> Optional[subprocess.Popen]:
        os.startfile(str(path))  # type: ignore[attr-defined]
        # os.startfile does not return a process handle; window.close() handles closing.
        return None

    def terminate(self, proc: Optional[subprocess.Popen], grace_s: float = 3.0) -> None:
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
        except OSError as exc:
            logger.debug("Error terminating Windows process: %s", exc)

    def get_shortcut_glob(self) -> str:
        return "*.lnk"


class LinuxLauncher(Launcher):
    """Linux: bash for .sh scripts with automatic chmod and session isolation."""

    def launch(self, path: Path) -> Optional[subprocess.Popen]:
        if not os.access(str(path), os.X_OK):
            os.chmod(str(path), 0o755)
        env = os.environ.copy()
        env["RAINCOLLECTOR_MANAGED"] = "1"
        return subprocess.Popen(
            ["bash", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )

    def terminate(self, proc: Optional[subprocess.Popen], grace_s: float = 3.0) -> None:
        if proc is None:
            return

        if proc.poll() is not None:
            logger.debug("Launched process pid=%d already exited (rc=%s).", proc.pid, proc.returncode)
            return

        pgid = proc.pid
        try:
            getpgid = getattr(os, "getpgid", None)
            if callable(getpgid):
                target_pgid = getpgid(proc.pid)
                self_pgid = getpgid(0)
                if target_pgid == self_pgid:
                    logger.warning(
                        "Refusing to killpg pid=%d because it shares our own process group (%d).",
                        proc.pid,
                        self_pgid,
                    )
                    return
                pgid = target_pgid
        except ProcessLookupError:
            return
        except OSError as exc:
            logger.debug("getpgid lookup failed for pid=%d: %s", proc.pid, exc)

        try:
            logger.debug("Sending SIGTERM to process group pgid=%d.", pgid)
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except PermissionError as exc:
            logger.warning("Permission denied sending SIGTERM to pgid %d: %s", pgid, exc)
            return

        try:
            proc.wait(timeout=grace_s)
            return
        except subprocess.TimeoutExpired:
            pass

        try:
            logger.debug("Process group pgid=%d did not exit in %.1fs; sending SIGKILL.", pgid, grace_s)
            sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
            os.killpg(pgid, sigkill)
        except ProcessLookupError:
            return
        except PermissionError as exc:
            logger.warning("Permission denied sending SIGKILL to pgid %d: %s", pgid, exc)
            return

        try:
            proc.wait(timeout=2)
        except (subprocess.TimeoutExpired, OSError):
            pass

    def get_shortcut_glob(self) -> str:
        return "*.sh"


def get_launcher() -> Launcher:
    """Return the launcher appropriate for the current OS."""
    if sys.platform == "win32":
        return WindowsLauncher()
    return LinuxLauncher()
