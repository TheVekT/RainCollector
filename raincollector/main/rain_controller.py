"""Main orchestration controller for RainBot SSE events and browser collection."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import random
import subprocess
import time
from typing import List, Optional, Tuple

import pyautogui

from raincollector.api.sse_client import RainEvent, RainSSEClient
from raincollector.config import AppConfig, ConfigManager, get_chance
from raincollector.humanizer.humanized_move import Speed, human_moveTo
from raincollector.models.account import AccountWindow
from raincollector.platform import Launcher, get_launcher
from raincollector.storage.history import HistoryStorage
from raincollector.utils.utils import rand_float, random_sleep
from raincollector.utils.vision import DetectionMap, DetectionModel

logger = logging.getLogger("raincollector.controller")


class RainController:
    """Coordinates rain event triggers, chance checks, delays, browser lifecycle, and retries."""

    def __init__(
        self,
        config_manager: ConfigManager,
        yolo_model: DetectionModel,
        paired_accounts: List[AccountWindow],
        rain_api: RainSSEClient,
        history: HistoryStorage,
        accounts_dir: Optional[Path] = None,
        launcher: Optional[Launcher] = None,
        logger_instance: Optional[logging.Logger] = None,
    ) -> None:
        self.config_manager = config_manager
        self.yolo_model = yolo_model
        self.paired_accounts = paired_accounts
        self.rain_api = rain_api
        self.history = history
        self.accounts_dir = accounts_dir or (Path(__file__).resolve().parents[2] / "accounts")
        self.launcher = launcher or get_launcher()
        self.logger = logger_instance or logger

        self.current_account: Optional[AccountWindow] = None
        self.rain_now = False
        self._browsers_started = False
        self._launched_processes: List[subprocess.Popen] = []
        self._collect_task: Optional[asyncio.Task[None]] = None
        self._rain_start_monotonic: Optional[float] = None
        self._current_rain_id: Optional[int] = None

        # Single-ticket dynamic chance tracking per rain
        self._current_rain_roll: Optional[float] = None
        self._collection_triggered: bool = False
        self._last_evaluated_scrap: float = -1.0
        self._last_evaluated_chance: float = -1.0
        self._last_eval_monotonic: float = 0.0
        self._late_upgrade_logged: bool = False

        self.current_rain_scrap: float = -1.0
        self.current_user_count: int = -1

        self._account_tabs: dict[str, list] = {}
        self._tabs_ready_event: dict[str, asyncio.Event] = {}

        self.rain_api.rain_start.connect(self._on_rain_start)
        self.rain_api.rain_now.connect(self._on_rain_now)
        self.rain_api.rain_ended.connect(
            lambda event: asyncio.create_task(self._on_rain_ended(event))
        )

    def _begin_rain_tracking(self, event: RainEvent, initial_status: str = "PENDING") -> int:
        self.current_rain_scrap = event.scrap
        self.current_user_count = event.users
        self.rain_now = True
        self._rain_start_monotonic = time.monotonic()
        self._current_rain_roll = random.random()
        self._collection_triggered = False
        self._last_evaluated_scrap = -1.0
        self._last_evaluated_chance = -1.0
        self._last_eval_monotonic = 0.0
        self._late_upgrade_logged = False

        rain_id = self.history.record_rain_start(
            scrap=event.scrap,
            users=event.users,
            status=initial_status,
        )
        self._current_rain_id = rain_id
        return rain_id

    def _on_rain_start(self, event: RainEvent) -> None:
        self._begin_rain_tracking(event, initial_status="PENDING")
        self._evaluate_ticket(trigger="rain_start")

    def _on_rain_now(self, event: RainEvent) -> None:
        self.current_rain_scrap = event.scrap
        self.current_user_count = event.users

        if not self.rain_now:
            self.logger.info(
                "Mid-rain fallback tracking started from rain_now (scrap=%.2f, users=%d).",
                event.scrap,
                event.users,
            )
            self._begin_rain_tracking(event, initial_status="PENDING")
            self._evaluate_ticket(trigger="rain_now_fallback")
            return

        if self._collection_triggered:
            return

        now = time.monotonic()
        if event.scrap > self._last_evaluated_scrap or (now - self._last_eval_monotonic) >= 2.0:
            self._evaluate_ticket(trigger="rain_now_upgrade")

    def _evaluate_ticket(self, trigger: str) -> None:
        """Evaluate the fixed rain ticket against current scrap/time thresholds."""
        if (
            self._collection_triggered
            or self._current_rain_id is None
            or self._current_rain_roll is None
        ):
            return

        now = time.monotonic()
        self._last_eval_monotonic = now

        self.config_manager.reload_if_changed()
        cfg = self.config_manager.current
        pyautogui.FAILSAFE = cfg.browser.pyautogui_failsafe
        self.rain_api.update_settings(
            url=cfg.sse.url,
            heartbeat_timeout_s=cfg.sse.heartbeat_timeout_s,
            connect_timeout_s=cfg.sse.connect_timeout_s,
            reconnect_min_delay_s=cfg.sse.reconnect_min_delay_s,
            reconnect_max_delay_s=cfg.sse.reconnect_max_delay_s,
        )

        scrap = self.current_rain_scrap
        raw_roll = self._current_rain_roll
        roll_display = round(raw_roll, 4)

        if scrap < cfg.rain.min_scrap:
            if scrap != self._last_evaluated_scrap or self._last_evaluated_chance != 0.0:
                msg = f"Below min_scrap ({scrap:.2f} < {cfg.rain.min_scrap:.2f})"
                self.logger.info("Ticket waiting/skipped (%s): %s", trigger, msg)
                self.history.update_rain_decision(
                    self._current_rain_id,
                    chance=0.0,
                    roll=roll_display,
                    status="SKIPPED",
                    summary=msg,
                )
            self._last_evaluated_scrap = scrap
            self._last_evaluated_chance = 0.0
            return

        chance = get_chance(scrap, cfg)
        won = (chance >= 1.0) or (chance > 0.0 and raw_roll < chance)

        if not won:
            if chance != self._last_evaluated_chance or self._last_evaluated_scrap < 0:
                msg = f"Skipped by ticket (roll {roll_display:.2f} >= chance {chance:.2f} at {scrap:.2f})"
                self.logger.info("Ticket check (%s): %s", trigger, msg)
                self.history.update_rain_decision(
                    self._current_rain_id,
                    chance=chance,
                    roll=roll_display,
                    status="SKIPPED",
                    summary=msg,
                )
            self._last_evaluated_scrap = scrap
            self._last_evaluated_chance = chance
            return

        elapsed = (now - self._rain_start_monotonic) if self._rain_start_monotonic is not None else 0.0
        remaining = max(0.0, cfg.rain.duration_s - elapsed)
        if remaining < cfg.rain.min_remaining_to_start_s:
            if not self._late_upgrade_logged:
                msg = (
                    f"Ticket won too late ({remaining:.1f}s left < "
                    f"{cfg.rain.min_remaining_to_start_s:.1f}s)"
                )
                self.logger.warning("%s; skipping launch.", msg)
                self.history.update_rain_decision(
                    self._current_rain_id,
                    chance=chance,
                    roll=roll_display,
                    status="SKIPPED",
                    summary=msg,
                )
                self._late_upgrade_logged = True
            self._last_evaluated_scrap = scrap
            self._last_evaluated_chance = chance
            return

        self._collection_triggered = True
        self._last_evaluated_scrap = scrap
        self._last_evaluated_chance = chance
        summary = f"Collecting ({trigger}: roll {roll_display:.2f} < chance {chance:.2f} at {scrap:.2f})"
        self.logger.info(
            "Ticket WON (%s): roll %.2f < chance %.2f at scrap %.2f (users=%d); starting collection.",
            trigger,
            roll_display,
            chance,
            scrap,
            self.current_user_count,
        )
        self.history.update_rain_decision(
            self._current_rain_id,
            chance=chance,
            roll=roll_display,
            status="PENDING",
            summary=summary,
        )
        self._request_collection(trigger, self._current_rain_id)

    def _request_collection(self, trigger: str, rain_id: int) -> None:
        if self._collect_task and not self._collect_task.done():
            self.logger.info(
                "Collection already in progress; ignoring trigger '%s'.", trigger
            )
            return
        self._collect_task = asyncio.create_task(
            self.collect_rain(trigger=trigger, rain_id=rain_id)
        )

    def _get_profile_shortcuts(self) -> List[Path]:
        """Return launchable profile shortcuts, excluding example templates."""
        all_matches = sorted(self.accounts_dir.glob(self.launcher.get_shortcut_glob()))
        return [
            p
            for p in all_matches
            if not p.stem.lower().startswith("example_") and p.stem.lower() != "example"
        ]

    async def _ensure_browsers_started(self, cfg: AppConfig) -> bool:
        if self._browsers_started and self.paired_accounts:
            return True

        shortcuts = self._get_profile_shortcuts()
        if not shortcuts:
            self.logger.error(
                "No browser shortcuts (%s) found in %s (template files like example_profile.sh are ignored)",
                self.launcher.get_shortcut_glob(),
                self.accounts_dir,
            )
            return False

        names = ", ".join(p.name for p in shortcuts)
        self.logger.info("Launching %d browser profile(s): %s", len(shortcuts), names)
        for idx, shortcut in enumerate(shortcuts):
            try:
                proc = self.launcher.launch(shortcut)
                if proc is not None:
                    self._launched_processes.append(proc)
            except Exception as exc:
                self.logger.error("Failed to launch profile %s: %s", shortcut.name, exc)
            if idx < len(shortcuts) - 1:
                await random_sleep(*cfg.browser.launch_stagger_s)

        self._browsers_started = True
        expected_accounts = len(shortcuts)
        wait_until = time.monotonic() + cfg.browser.connect_timeout_s

        while time.monotonic() < wait_until:
            if len(self.paired_accounts) >= expected_accounts:
                self.logger.info(
                    "All browser profiles connected (%d/%d).",
                    len(self.paired_accounts),
                    expected_accounts,
                )
                return True
            await asyncio.sleep(1.0)

        if not self.paired_accounts:
            self.logger.error(
                "No browser profiles connected to WebSocket server within %.1fs.",
                cfg.browser.connect_timeout_s,
            )
            return False

        self.logger.warning(
            "Only %d/%d browser profiles connected before timeout; continuing with available profiles.",
            len(self.paired_accounts),
            expected_accounts,
        )
        return True

    async def _shutdown_browsers(self, grace_s: float = 3.0) -> None:
        if not self._browsers_started and not self.paired_accounts and not self._launched_processes:
            return

        self.logger.info(
            "Shutting down browsers after rain cycle (paired=%d, tracked_procs=%d)...",
            len(self.paired_accounts),
            len(self._launched_processes),
        )

        for account in list(self.paired_accounts):
            try:
                if account.window and account.window.window:
                    win_title = account.window.window.title
                    self.logger.debug(
                        "Closing window '%s' for profile '%s'.",
                        win_title,
                        account.extension.profile_name,
                    )
                    await asyncio.to_thread(account.window.window.close)
            except Exception as exc:
                self.logger.warning(
                    "Window close failed for %s: %s", account.extension.profile_name, exc
                )

        if self._launched_processes:
            await asyncio.sleep(min(grace_s, 1.5))
            for proc in list(self._launched_processes):
                try:
                    await asyncio.to_thread(self.launcher.terminate, proc, grace_s)
                except Exception as exc:
                    self.logger.warning("Process termination error: %s", exc)
            self._launched_processes.clear()
        else:
            await asyncio.sleep(1.0)

        self.paired_accounts.clear()
        self.current_account = None
        self._browsers_started = False
        self.logger.info("Browsers shutdown complete.")

    async def _get_tabs(self, account: AccountWindow, timeout: float = 5.0) -> list:
        profile_name = account.extension.profile_name or ""
        if profile_name not in self._tabs_ready_event:
            self._tabs_ready_event[profile_name] = asyncio.Event()

        event = self._tabs_ready_event[profile_name]
        event.clear()

        await account.extension.get_tabs()
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return self._account_tabs.get(profile_name, [])
        except asyncio.TimeoutError:
            self.logger.warning("Timed out waiting for tab list for '%s'.", profile_name)
            return []

    def update_tabs_info(self, profile_name: str, tabs: list) -> None:
        """Store latest tab list reported by the extension and unblock waiters."""
        self._account_tabs[profile_name] = tabs
        if profile_name in self._tabs_ready_event:
            self._tabs_ready_event[profile_name].set()

    async def _navigate_to_bandit_camp(self, account: AccountWindow, bandit_url: str) -> None:
        profile_name = account.extension.profile_name or "unknown"
        try:
            tabs = await self._get_tabs(account, timeout=3.0)
            bandit_tab_id = None

            for tab in tabs:
                if bandit_url in tab.get("url", ""):
                    bandit_tab_id = tab.get("id")
                    break

            if bandit_tab_id is not None:
                self.logger.info("%s: switching to existing bandit.camp tab (id=%s).", profile_name, bandit_tab_id)
                await account.extension.switch_tab(bandit_tab_id)
                return

            self.logger.info("%s: opening new bandit.camp tab...", profile_name)
            await account.extension.open_tab(bandit_url)
            await random_sleep(0.80, 1.30)

            for attempt in range(5):
                tabs = await self._get_tabs(account, timeout=3.0)
                for tab in tabs:
                    if bandit_url in tab.get("url", ""):
                        bandit_tab_id = tab.get("id")
                        break
                if bandit_tab_id is not None:
                    self.logger.info(
                        "%s: switching to opened bandit.camp tab (id=%s, attempt %d/5).",
                        profile_name,
                        bandit_tab_id,
                        attempt + 1,
                    )
                    await account.extension.switch_tab(bandit_tab_id)
                    return
                if attempt < 4:
                    await random_sleep(0.70, 1.20)

            self.logger.error("%s: failed to locate or open bandit.camp tab.", profile_name)
        except Exception as exc:
            self.logger.error("Error navigating to bandit.camp for %s: %s", profile_name, exc)

    @staticmethod
    def _extract_coords_from_detections(
        detections: DetectionMap, target_name: str
    ) -> Optional[Tuple[int, int]]:
        if target_name not in detections:
            return None
        coords = detections[target_name]
        if isinstance(coords, list):
            coords = coords[0]
        x, y, width, height = coords
        return (x + width // 2, y + height // 2)

    def _human_move_sync(
        self,
        x: int,
        y: int,
        speed: Speed = Speed.MEDIUM,
        jitter_range: Tuple[int, int] = (3, 3),
    ) -> None:
        human_moveTo(x, y, speed=speed, jitter_range=jitter_range, debug=False)

    def _move_cursor_away_sync(self) -> None:
        """Move cursor to a neutral desktop region away from UI buttons and modals."""
        try:
            screen_w, screen_h = pyautogui.size()
            target_x = random.randint(int(screen_w * 0.66), int(screen_w * 0.90))
            target_y = random.randint(int(screen_h * 0.18), int(screen_h * 0.82))
            human_moveTo(target_x, target_y, speed=Speed.FAST, jitter_range=(20, 20), debug=False)
        except Exception as exc:
            self.logger.debug("Post-click move-away skipped: %s", exc)

    def _human_click_sync(
        self,
        x: int,
        y: int,
        speed: Speed = Speed.MEDIUM,
        jitter_range: Tuple[int, int] = (3, 3),
        move_away: bool = True,
    ) -> None:
        human_moveTo(x, y, speed=speed, jitter_range=jitter_range, debug=False)
        time.sleep(rand_float(0.08, 0.18))
        pyautogui.click()
        if move_away:
            time.sleep(rand_float(0.06, 0.14))
            self._move_cursor_away_sync()

    async def random_mouse_move(self) -> None:
        """Perform a natural randomized cursor movement across the desktop."""
        try:
            screen_w, screen_h = await asyncio.to_thread(pyautogui.size)
            target_x = random.randint(int(screen_w * 0.05), int(screen_w * 0.95))
            target_y = random.randint(int(screen_h * 0.05), int(screen_h * 0.95))
            await asyncio.to_thread(
                self._human_move_sync, target_x, target_y, Speed.MEDIUM, (25, 25)
            )
        except Exception as exc:
            self.logger.debug("Random mouse move skipped: %s", exc)

    async def collect_rain(self, trigger: str = "rain_start", rain_id: Optional[int] = None) -> None:
        """Execute a full collection cycle for the current rain event."""
        self.config_manager.reload_if_changed()
        cfg = self.config_manager.current

        # Keep SSE stream parameters and PyAutoGUI settings synchronized with hot-reloaded config
        pyautogui.FAILSAFE = cfg.browser.pyautogui_failsafe
        self.rain_api.update_settings(
            url=cfg.sse.url,
            heartbeat_timeout_s=cfg.sse.heartbeat_timeout_s,
            connect_timeout_s=cfg.sse.connect_timeout_s,
            reconnect_min_delay_s=cfg.sse.reconnect_min_delay_s,
            reconnect_max_delay_s=cfg.sse.reconnect_max_delay_s,
        )

        # Fallback evaluation when collect_rain is invoked directly without _evaluate_ticket
        if not self._collection_triggered:
            scrap = self.current_rain_scrap
            if scrap < cfg.rain.min_scrap:
                msg = f"Below min_scrap ({scrap:.2f} < {cfg.rain.min_scrap:.2f})"
                self.logger.info("Skipping rain: %s", msg)
                if rain_id is not None:
                    self.history.update_rain_decision(
                        rain_id, chance=0.0, roll=None, status="SKIPPED", summary=msg
                    )
                return

            chance = get_chance(scrap, cfg)
            raw_roll = self._current_rain_roll if self._current_rain_roll is not None else random.random()
            roll_display = round(raw_roll, 4)

            if chance <= 0.0 or (chance < 1.0 and raw_roll >= chance):
                msg = f"Skipped by chance (roll {roll_display:.2f} >= chance {chance:.2f})"
                self.logger.info("Skipping rain: %s", msg)
                if rain_id is not None:
                    self.history.update_rain_decision(
                        rain_id, chance=chance, roll=roll_display, status="SKIPPED", summary=msg
                    )
                return

            self._collection_triggered = True
            if rain_id is not None:
                self.history.update_rain_decision(
                    rain_id,
                    chance=chance,
                    roll=roll_display,
                    status="PENDING",
                    summary=f"Collecting (chance {chance:.2f}, roll {roll_display:.2f})",
                )

        try:
            reaction_s = await random_sleep(*cfg.delays.reaction_range_s)
            self.logger.debug("Reaction pause: %.2fs", reaction_s)

            use_long_delay = random.random() < cfg.delays.long_delay_chance
            apply_short_page_delay = False

            if use_long_delay:
                elapsed = (
                    time.monotonic() - self._rain_start_monotonic
                    if self._rain_start_monotonic is not None
                    else 0.0
                )
                remaining = max(0.0, cfg.rain.duration_s - elapsed)
                desired_wait = rand_float(*cfg.delays.long_delay_range_s)
                # Count elapsed time since rain_start so late-upgraded rains do not double-wait
                remaining_needed = max(0.0, desired_wait - elapsed)
                max_safe_wait = max(0.0, remaining - cfg.delays.min_remaining_for_long_delay_s)
                actual_wait = round(min(remaining_needed, max_safe_wait), 2)

                if actual_wait > 0.0:
                    self.logger.info(
                        "Selected pre-launch delay branch: waiting %.2fs before opening browser (remaining ~%.1fs).",
                        actual_wait,
                        remaining,
                    )
                    await asyncio.sleep(actual_wait)
                else:
                    self.logger.info(
                        "Skipping pre-launch wait (elapsed=%.1fs, remaining=%.1fs).",
                        elapsed,
                        remaining,
                    )
                await self.random_mouse_move()
                await random_sleep(0.40, 1.10)
            else:
                apply_short_page_delay = True
                self.logger.info(
                    "Selected immediate launch branch; short delay (%.2f-%.2fs) will run on opened page.",
                    cfg.delays.short_page_delay_range_s[0],
                    cfg.delays.short_page_delay_range_s[1],
                )

            browsers_ready = await self._ensure_browsers_started(cfg)
            if not browsers_ready or not self.paired_accounts:
                err_msg = "No browser accounts connected within timeout"
                self.logger.error(err_msg)
                if rain_id is not None:
                    self.history.update_rain_result(rain_id, status="ERROR", summary=err_msg)
                return

            confirmed_count = 0
            error_summaries: List[str] = []
            accounts_snapshot = list(self.paired_accounts)

            for idx, account in enumerate(accounts_snapshot):
                profile_name = account.extension.profile_name or f"account_{idx + 1}"
                self.logger.info("Processing account '%s'...", profile_name)
                self.current_account = account

                await account.window.focus_window()
                await random_sleep(0.60, 1.10)

                await self._navigate_to_bandit_camp(account, cfg.browser.bandit_url)
                await random_sleep(1.20, 2.00)

                if apply_short_page_delay and idx == 0:
                    page_wait = await random_sleep(*cfg.delays.short_page_delay_range_s)
                    self.logger.info("Short page delay completed: %.2fs", page_wait)
                    apply_short_page_delay = False

                success, attempts_used, sessions_used, error_short = await self._collect_for_account(
                    account, cfg
                )
                account.rain_connected = success

                if success:
                    confirmed_count += 1
                    self.logger.info(
                        "Account '%s' confirmed rain join (attempts=%d, sessions=%d).",
                        profile_name,
                        attempts_used,
                        sessions_used,
                    )
                else:
                    err_label = error_short or "Join not confirmed"
                    error_summaries.append(f"{profile_name}: {err_label}")
                    self.logger.error(
                        "Account '%s' failed to join rain: %s (attempts=%d, sessions=%d).",
                        profile_name,
                        err_label,
                        attempts_used,
                        sessions_used,
                    )

                if rain_id is not None:
                    self.history.record_account_attempt(
                        rain_id=rain_id,
                        profile_name=profile_name,
                        status="CONFIRMED" if success else "ERROR",
                        attempts=attempts_used,
                        page_sessions=sessions_used,
                        error_short=error_short,
                    )

            total_accounts = len(accounts_snapshot)
            if confirmed_count == total_accounts:
                final_status = "CONFIRMED"
                summary = f"Confirmed {confirmed_count}/{total_accounts} account(s)"
            elif confirmed_count > 0:
                final_status = "PARTIAL"
                summary = f"Confirmed {confirmed_count}/{total_accounts}; {'; '.join(error_summaries)}"
            else:
                final_status = "ERROR"
                summary = "; ".join(error_summaries) if error_summaries else "Failed all accounts"

            if rain_id is not None:
                self.history.update_rain_result(
                    rain_id,
                    status=final_status,
                    summary=summary[:250],
                    scrap=self.current_rain_scrap,
                    users=self.current_user_count,
                )

            await self.random_mouse_move()
            await random_sleep(*cfg.delays.after_cycle_mouse_delay_range_s)
        except asyncio.CancelledError:
            self.logger.info("Collection task cancelled.")
            if rain_id is not None:
                self.history.update_rain_result(rain_id, status="ERROR", summary="Collection task cancelled")
            raise
        except Exception as exc:
            self.logger.exception("Unexpected error during rain collection: %s", exc)
            if rain_id is not None:
                self.history.update_rain_result(
                    rain_id, status="ERROR", summary=f"Unexpected error: {exc}"[:250]
                )
        finally:
            await self._shutdown_browsers(cfg.browser.shutdown_grace_s)

    async def _detect_snapshot(self) -> Tuple[DetectionMap, dict[str, float]]:
        detect_with_conf = getattr(self.yolo_model, "detect_objects_with_confidence", None)
        if callable(detect_with_conf):
            return await detect_with_conf()
        detections = await self.yolo_model.detect_objects()
        return detections, {}

    async def _confirm_rain_joined_frames(
        self,
        profile_name: str,
        required_frames: int = 2,
        interval_s: float = 0.35,
    ) -> bool:
        """Require consecutive frames showing rain_joined without join_rain."""
        for idx in range(required_frames):
            if idx > 0:
                await asyncio.sleep(interval_s)
            detections, confs = await self._detect_snapshot()
            joined_coords = self._extract_coords_from_detections(detections, "rain_joined")
            join_coords = self._extract_coords_from_detections(detections, "join_rain")
            if not joined_coords or join_coords:
                self.logger.debug(
                    "%s: rain_joined confirmation failed at frame %d/%d (joined=%s, join=%s).",
                    profile_name,
                    idx + 1,
                    required_frames,
                    bool(joined_coords),
                    bool(join_coords),
                )
                return False
            self.logger.debug(
                "%s: confirmed rain_joined frame %d/%d (conf=%.2f).",
                profile_name,
                idx + 1,
                required_frames,
                confs.get("rain_joined", 0.0),
            )
        return True

    async def _find_initial_rain_state(
        self, account: AccountWindow, cfg: AppConfig
    ) -> Tuple[Optional[Tuple[int, int]], bool]:
        """Poll YOLO briefly until either join_rain or confirmed rain_joined is visible."""
        profile_name = account.extension.profile_name or "unknown"
        for attempt in range(cfg.retries.page_ready_attempts):
            detections, _ = await self._detect_snapshot()
            joined_coords = self._extract_coords_from_detections(detections, "rain_joined")
            join_coords = self._extract_coords_from_detections(detections, "join_rain")

            if joined_coords and not join_coords:
                if await self._confirm_rain_joined_frames(profile_name, required_frames=2, interval_s=0.35):
                    return None, True
                detections, _ = await self._detect_snapshot()
                join_coords = self._extract_coords_from_detections(detections, "join_rain")

            if join_coords:
                # Confirm a second frame shortly after so we click steady rendered coordinates
                await asyncio.sleep(0.25)
                detections2, _ = await self._detect_snapshot()
                confirmed_join = self._extract_coords_from_detections(detections2, "join_rain")
                if confirmed_join:
                    self.logger.debug(
                        "%s: confirmed join_rain (poll %d/%d).",
                        profile_name,
                        attempt + 1,
                        cfg.retries.page_ready_attempts,
                    )
                    return confirmed_join, False

            if attempt < cfg.retries.page_ready_attempts - 1:
                await random_sleep(*cfg.retries.page_ready_poll_s)
        return None, False

    async def _collect_for_account(
        self, account: AccountWindow, cfg: AppConfig
    ) -> Tuple[bool, int, int, Optional[str]]:
        """Run up to `page_sessions` sessions with `attempts_per_page` click attempts each."""
        profile_name = account.extension.profile_name or "unknown"
        total_attempts = 0
        last_error = "Join not confirmed"

        for session_idx in range(1, cfg.retries.page_sessions + 1):
            target_coords, already_joined = await self._find_initial_rain_state(account, cfg)
            if already_joined:
                return True, total_attempts, session_idx, None

            if target_coords is None:
                last_error = "join_rain button not found"
                self.logger.warning(
                    "%s: %s (session %d/%d).",
                    profile_name,
                    last_error,
                    session_idx,
                    cfg.retries.page_sessions,
                )
                if session_idx < cfg.retries.page_sessions:
                    wait_s = rand_float(*cfg.retries.after_refresh_wait_s)
                    await account.window.refresh_page(wait_s=wait_s)
                    continue
                return False, total_attempts, session_idx, last_error

            for attempt_idx in range(1, cfg.retries.attempts_per_page + 1):
                total_attempts += 1
                speed = Speed.MEDIUM if attempt_idx == 1 else Speed.FAST
                jitter = (3, 3) if attempt_idx == 1 else (8, 4)

                self.logger.info(
                    "%s: clicking join_rain at (%d, %d) [session %d/%d, attempt %d/%d].",
                    profile_name,
                    target_coords[0],
                    target_coords[1],
                    session_idx,
                    cfg.retries.page_sessions,
                    attempt_idx,
                    cfg.retries.attempts_per_page,
                )
                try:
                    await asyncio.to_thread(
                        self._human_click_sync, target_coords[0], target_coords[1], speed, jitter
                    )
                except Exception as exc:
                    last_error = f"Click error: {exc}"
                    self.logger.error("%s: %s", profile_name, last_error)
                    break

                await random_sleep(0.75, 1.15)
                cf_ok = await self._wait_cloudflare(
                    account,
                    timeout_s=cfg.retries.cloudflare_timeout_s,
                    absent_frames=cfg.retries.cloudflare_absent_frames,
                )
                if not cf_ok:
                    last_error = "Cloudflare modal timed out"

                joined = await self._wait_post_join_result(account, cfg)
                if joined:
                    return True, total_attempts, session_idx, None

                last_error = (
                    "Cloudflare modal timed out"
                    if not cf_ok
                    else "Join not confirmed (security check or rejection)"
                )
                self.logger.warning(
                    "%s: %s [session %d/%d, attempt %d/%d].",
                    profile_name,
                    last_error,
                    session_idx,
                    cfg.retries.page_sessions,
                    attempt_idx,
                    cfg.retries.attempts_per_page,
                )

                if attempt_idx < cfg.retries.attempts_per_page:
                    await random_sleep(*cfg.retries.between_attempts_delay_s)
                    if await self._confirm_rain_joined_frames(profile_name, required_frames=2, interval_s=0.35):
                        return True, total_attempts, session_idx, None
                    detections, _ = await self._detect_snapshot()
                    next_coords = self._extract_coords_from_detections(detections, "join_rain")
                    if next_coords is None:
                        last_error = "join_rain disappeared before retry"
                        break
                    target_coords = next_coords

            if session_idx < cfg.retries.page_sessions:
                self.logger.info(
                    "%s: refreshing page for session %d/%d...",
                    profile_name,
                    session_idx + 1,
                    cfg.retries.page_sessions,
                )
                wait_s = rand_float(*cfg.retries.after_refresh_wait_s)
                await account.window.refresh_page(wait_s=wait_s)

        return False, total_attempts, cfg.retries.page_sessions, last_error

    async def _wait_cloudflare(
        self,
        account: AccountWindow,
        timeout_s: float = 10.0,
        absent_frames: int = 2,
    ) -> bool:
        """Wait for the Cloudflare Turnstile security challenge modal to finish."""
        profile_name = account.extension.profile_name or "unknown"

        async def _wait_loop() -> None:
            await random_sleep(0.60, 0.95)
            last_confirm_click = 0.0
            modal_seen = False
            absent_streak = 0
            started = time.monotonic()

            while True:
                detections, _ = await self._detect_snapshot()
                cf_loading = self._extract_coords_from_detections(detections, "cloudflare_loading")
                cf_confirm = self._extract_coords_from_detections(detections, "confirm_cloudflare")

                if cf_confirm:
                    if not modal_seen:
                        self.logger.info("%s: Cloudflare challenge modal detected.", profile_name)
                    modal_seen = True
                    absent_streak = 0
                    now = time.monotonic()
                    if now - last_confirm_click >= 1.5:
                        self.logger.info(
                            "%s: clicking confirm_cloudflare at (%d, %d).",
                            profile_name,
                            cf_confirm[0],
                            cf_confirm[1],
                        )
                        await asyncio.to_thread(
                            self._human_click_sync, cf_confirm[0], cf_confirm[1], Speed.MEDIUM, (5, 5)
                        )
                        last_confirm_click = time.monotonic()
                    await random_sleep(0.55, 0.85)
                    continue

                if cf_loading:
                    if not modal_seen:
                        self.logger.info("%s: Cloudflare challenge loading...", profile_name)
                    modal_seen = True
                    absent_streak = 0
                    await random_sleep(0.45, 0.70)
                    continue

                absent_streak += 1
                if absent_streak >= absent_frames:
                    if modal_seen:
                        self.logger.info(
                            "%s: Cloudflare modal closed (%.2fs).",
                            profile_name,
                            time.monotonic() - started,
                        )
                    else:
                        self.logger.debug("%s: Cloudflare modal not present.", profile_name)
                    break
                await random_sleep(0.30, 0.45)

        try:
            await asyncio.wait_for(_wait_loop(), timeout=timeout_s)
            return True
        except asyncio.TimeoutError:
            self.logger.warning("%s: Cloudflare wait timed out after %.1fs.", profile_name, timeout_s)
            return False

    async def _wait_post_join_result(
        self,
        account: AccountWindow,
        cfg: AppConfig,
    ) -> bool:
        """
        Verify backend join completion using multi-frame consensus.

        While the site's backend check runs, the button renders a spinner that can
        briefly resemble the dimmed `rain_joined` class on a single frame. Requiring
        `join_confirm_frames` clean detections without `join_rain` prevents false positives.
        """
        profile_name = account.extension.profile_name or "unknown"
        if cfg.retries.post_check_initial_delay_s > 0:
            await asyncio.sleep(cfg.retries.post_check_initial_delay_s)

        deadline = time.monotonic() + cfg.retries.post_check_timeout_s
        hard_deadline = deadline + min(2.0, cfg.retries.join_confirm_frames * cfg.retries.post_check_poll_interval_s)
        joined_hits = 0
        join_btn_hits = 0

        while True:
            now = time.monotonic()
            if now >= deadline and (joined_hits == 0 or now >= hard_deadline):
                break

            detections, confs = await self._detect_snapshot()
            joined_coords = self._extract_coords_from_detections(detections, "rain_joined")
            join_coords = self._extract_coords_from_detections(detections, "join_rain")
            cf_active = bool(
                self._extract_coords_from_detections(detections, "cloudflare_loading")
                or self._extract_coords_from_detections(detections, "confirm_cloudflare")
            )

            if cf_active:
                joined_hits = 0
                join_btn_hits = 0
            elif joined_coords and not join_coords:
                joined_hits += 1
                join_btn_hits = 0
                self.logger.info(
                    "%s: post-check rain_joined %d/%d (conf=%.2f).",
                    profile_name,
                    joined_hits,
                    cfg.retries.join_confirm_frames,
                    confs.get("rain_joined", 0.0),
                )
                if joined_hits >= cfg.retries.join_confirm_frames:
                    return True
            elif join_coords:
                if joined_hits > 0:
                    self.logger.info(
                        "%s: join_rain reappeared after %d transient rain_joined frame(s); resetting.",
                        profile_name,
                        joined_hits,
                    )
                joined_hits = 0
                join_btn_hits += 1
                self.logger.info(
                    "%s: post-check sees join_rain %d/%d (conf=%.2f).",
                    profile_name,
                    join_btn_hits,
                    cfg.retries.join_fail_frames,
                    confs.get("join_rain", 0.0),
                )
                if join_btn_hits >= cfg.retries.join_fail_frames:
                    return False
            else:
                if joined_hits > 0:
                    self.logger.debug(
                        "%s: rain_joined streak reset on transitional UI frame.",
                        profile_name,
                    )
                joined_hits = 0

            next_limit = hard_deadline if joined_hits > 0 else deadline
            remaining = next_limit - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(cfg.retries.post_check_poll_interval_s, remaining))

        return False

    async def _on_rain_ended(self, event: RainEvent) -> None:
        """Record rain completion metrics and reset per-rain controller state."""
        self.logger.info(
            "Rain ended (scrap=%.2f, users=%d).", event.scrap, event.users
        )
        if self._current_rain_id is not None:
            self.history.update_rain_ended(
                self._current_rain_id,
                scrap=event.scrap,
                users=event.users,
            )

        self.rain_now = False
        self._collection_triggered = False
        self._current_rain_roll = None
        self._last_evaluated_scrap = -1.0
        self._last_evaluated_chance = -1.0
        self._last_eval_monotonic = 0.0
        self._late_upgrade_logged = False
        self.current_rain_scrap = -1.0
        self.current_user_count = -1
        self._rain_start_monotonic = None
        self._current_rain_id = None

        if self._collect_task is None or self._collect_task.done():
            grace_s = self.config_manager.current.browser.shutdown_grace_s
            await self._shutdown_browsers(grace_s)

        for account in self.paired_accounts:
            account.rain_connected = False
