"""Application entrypoint for the RainCollector daemon."""
from __future__ import annotations

import asyncio
import faulthandler
import logging
from pathlib import Path
import signal
import sys
import threading
import traceback
from typing import Any, List, Optional, TextIO

from raincollector.api.sse_client import RainSSEClient
from raincollector.config import ConfigManager
from raincollector.main.rain_controller import RainController
from raincollector.models.account import AccountWindow
from raincollector.models.websocket_client import Websocket_client
from raincollector.models.window import pygetWindow
from raincollector.platform import get_window_manager
from raincollector.storage.history import HistoryStorage
from raincollector.utils.logger import setup_logging
from raincollector.utils.vision import DetectionModel
from raincollector.websocket import WebSocketServer


def _install_crash_hooks(log_dir: Path, logger: logging.Logger) -> Optional[TextIO]:
    """Enable native faulthandler and global Python/thread/asyncio exception hooks."""
    crash_file: Optional[TextIO] = None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        crash_file = open(log_dir / "crash.log", "a", encoding="utf-8")
        faulthandler.enable(file=crash_file, all_threads=True)
    except Exception as exc:
        logger.warning("Could not enable faulthandler crash log: %s", exc)

    def _sys_excepthook(exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            return
        logger.critical("Uncaught exception in main thread", exc_info=(exc_type, exc_value, exc_tb))

    def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
        if issubclass(args.exc_type, SystemExit):
            return
        logger.critical(
            "Uncaught exception in thread '%s'",
            args.thread.name if args.thread else "unknown",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _sys_excepthook
    threading.excepthook = _thread_excepthook
    return crash_file


async def pair_window(
    client: Websocket_client,
    paired_accounts: List[AccountWindow],
    logger: logging.Logger,
) -> None:
    """Match an initialized browser extension client with its OS window."""
    profile_name = client.profile_name
    if not profile_name:
        logger.warning("Cannot pair client %s without profileName.", client.client_id)
        return

    try:
        wm = get_window_manager()
        windows = []
        for attempt in range(6):
            await asyncio.sleep(0.5 if attempt > 0 else 0.8)
            windows = wm.get_windows_by_title(profile_name)
            if windows:
                break
            logger.debug(
                "Window lookup for '%s' returned empty (attempt %d/6).",
                profile_name,
                attempt + 1,
            )

        if not windows:
            logger.error("No window found matching profile title '%s'.", profile_name)
            return

        win = windows[0]
        window = pygetWindow(win, logger_instance=logger)
        account_window = AccountWindow(client, window, logger_instance=logger)

        logger.info("Paired profile '%s' with window '%s'.", profile_name, win.title)
        await account_window.extension.pair_successful()

        # Replace any stale entry for the same profile name
        paired_accounts[:] = [
            acc for acc in paired_accounts if acc.extension.profile_name != profile_name
        ]
        paired_accounts.append(account_window)
    except Exception as exc:
        logger.error(
            "Failed pairing client '%s': %s\n%s",
            profile_name,
            exc,
            traceback.format_exc(),
        )


def handle_client_disconnect(
    client: Websocket_client,
    paired_accounts: List[AccountWindow],
    logger: logging.Logger,
) -> None:
    """Remove a disconnected extension client from the paired accounts list."""
    before = len(paired_accounts)
    paired_accounts[:] = [
        acc for acc in paired_accounts if acc.extension.client_id != client.client_id
    ]
    if len(paired_accounts) != before:
        logger.debug(
            "Removed disconnected client '%s' from paired accounts.",
            client.profile_name or client.client_id,
        )


async def run_collector(config_path: str | Path = "config.yaml") -> None:
    """Initialize services and run the RainCollector event loop indefinitely."""
    root_dir = Path(__file__).resolve().parent
    config_manager = ConfigManager(
        config_path=root_dir / config_path,
        example_path=root_dir / "config.example.yaml",
    )
    cfg = config_manager.load()

    log_dir = root_dir / cfg.logging.dir
    logger = setup_logging(
        log_dir=log_dir,
        level=cfg.logging.level,
        max_bytes=cfg.logging.max_bytes,
        backup_count=cfg.logging.backup_count,
    )
    crash_file = _install_crash_hooks(log_dir, logger)

    loop = asyncio.get_running_loop()

    def _asyncio_exception_handler(_loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        exc = context.get("exception")
        msg = context.get("message", "Unhandled asyncio exception")
        if exc is not None:
            logger.error("Asyncio loop error (%s): %s", msg, exc, exc_info=exc)
        else:
            logger.error("Asyncio loop error: %s", msg)

    loop.set_exception_handler(_asyncio_exception_handler)

    stop_event = asyncio.Event()

    def _on_signal(sig_name: str) -> None:
        logger.warning("Received OS signal %s; shutting down RainCollector...", sig_name)
        stop_event.set()

    for sig_attr in ("SIGTERM", "SIGINT", "SIGHUP"):
        sig_obj = getattr(signal, sig_attr, None)
        if sig_obj is None:
            continue
        try:
            loop.add_signal_handler(sig_obj, _on_signal, sig_attr)
        except (NotImplementedError, RuntimeError):
            # Windows ProactorEventLoop does not support add_signal_handler
            pass

    logger.info("Starting RainCollector...")

    yolo_model = DetectionModel(str(root_dir / "best.pt"), logger_instance=logger)
    history = HistoryStorage(root_dir / cfg.storage.history_db)

    server = WebSocketServer(
        logger_instance=logger,
        host=cfg.browser.ws_host,
        port=cfg.browser.ws_port,
    )
    await server.start()

    rain_api = RainSSEClient(
        url=cfg.sse.url,
        heartbeat_timeout_s=cfg.sse.heartbeat_timeout_s,
        connect_timeout_s=cfg.sse.connect_timeout_s,
        reconnect_min_delay_s=cfg.sse.reconnect_min_delay_s,
        reconnect_max_delay_s=cfg.sse.reconnect_max_delay_s,
    )

    paired_accounts: List[AccountWindow] = []
    controller = RainController(
        config_manager=config_manager,
        yolo_model=yolo_model,
        paired_accounts=paired_accounts,
        rain_api=rain_api,
        history=history,
        accounts_dir=root_dir / "accounts",
        logger_instance=logger,
    )

    server.on_client_init = lambda client: pair_window(client, paired_accounts, logger)
    server.on_disconnect = lambda client: handle_client_disconnect(client, paired_accounts, logger)
    server.on_tabs_list = lambda profile_name, tabs: controller.update_tabs_info(profile_name, tabs)

    rain_api.start()
    logger.info(
        "Initialization complete. Extension WS on ws://%s:%d, SSE stream: %s",
        cfg.browser.ws_host,
        cfg.browser.ws_port,
        cfg.sse.url,
    )

    try:
        await stop_event.wait()
    finally:
        logger.info("Stopping RainCollector services...")
        await rain_api.stop()
        await server.stop()
        if crash_file is not None:
            try:
                faulthandler.disable()
                crash_file.close()
            except Exception:
                pass


def main() -> None:
    try:
        asyncio.run(run_collector())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
