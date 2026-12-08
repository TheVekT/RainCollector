"""Unit tests for RainController collection pipeline, delays, and retry matrix."""
import asyncio
import os
from pathlib import Path
import signal
from unittest import mock

from raincollector.api.sse_client import RainEvent, RainSSEClient
from raincollector.config import ConfigManager
from raincollector.main.rain_controller import RainController
from raincollector.models.account import AccountWindow
from raincollector.models.window import pygetWindow
from raincollector.platform.launcher import Launcher, LinuxLauncher
from raincollector.platform.window_manager import PlatformWindow
from raincollector.storage.history import HistoryStorage


class FakePlatformWindow(PlatformWindow):
    def __init__(self, title_str: str = "TestProfile") -> None:
        self._title = title_str
        self._active = True
        self._minimized = False
        self.keys_sent: list[str] = []
        self.closed = False

    @property
    def title(self) -> str:
        return self._title

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_minimized(self) -> bool:
        return self._minimized

    def activate(self) -> None:
        self._active = True

    def restore(self) -> None:
        self._minimized = False

    def close(self) -> None:
        self.closed = True

    def send_key(self, key: str) -> None:
        self.keys_sent.append(key)


class FakeExtensionClient:
    def __init__(self, profile_name: str, controller_ref: list) -> None:
        self.client_id = f"cid-{profile_name}"
        self.profile_name = profile_name
        self._controller_ref = controller_ref
        self.opened_tabs: list[str] = []
        self.switched_tabs: list[int] = []

    async def get_tabs(self) -> None:
        ctrl = self._controller_ref[0]
        ctrl.update_tabs_info(
            self.profile_name,
            [{"id": 101, "url": "https://bandit.camp/", "title": "Bandit.camp"}],
        )

    async def switch_tab(self, tab_id: int) -> None:
        self.switched_tabs.append(tab_id)

    async def open_tab(self, url: str) -> None:
        self.opened_tabs.append(url)


class FakeLauncher(Launcher):
    def __init__(self, paired_accounts: list[AccountWindow], ctrl_ref: list) -> None:
        self.paired_accounts = paired_accounts
        self.ctrl_ref = ctrl_ref
        self.launched: list[Path] = []
        self.terminated: list[object] = []
        self.fake_windows: list[FakePlatformWindow] = []

    def launch(self, path: Path):
        self.launched.append(path)
        proc = mock.MagicMock()
        proc.pid = 99999
        ext = FakeExtensionClient(path.stem, self.ctrl_ref)
        raw_win = FakePlatformWindow(path.stem)
        self.fake_windows.append(raw_win)
        win = pygetWindow(raw_win)
        self.paired_accounts.append(AccountWindow(ext, win))  # type: ignore[arg-type]
        return proc

    def terminate(self, proc, grace_s: float = 3.0) -> None:
        self.terminated.append(proc)

    def get_shortcut_glob(self) -> str:
        return "*.sh"


class ScriptedYOLO:
    def __init__(self, sequence: list[dict]) -> None:
        self.sequence = sequence
        self.calls = 0

    async def detect_objects(self, grayscale: bool = False) -> dict:
        idx = min(self.calls, len(self.sequence) - 1)
        self.calls += 1
        return self.sequence[idx]


def _setup_controller(
    tmp_path: Path,
    chance: float,
    yolo_sequence: list[dict],
    long_delay_chance: float = 0.0,
    long_delay_range: tuple[float, float] = (0.0, 0.0),
    short_page_delay_range: tuple[float, float] = (0.0, 0.0),
):
    accounts_dir = tmp_path / "accounts"
    accounts_dir.mkdir(exist_ok=True)
    (accounts_dir / "TestProfile.sh").write_text("#!/bin/bash\n", encoding="utf-8")

    cfg_path = tmp_path / "config.yaml"
    db_path = tmp_path / "history.db"
    cfg_path.write_text(
        f"""
rain:
  min_scrap: 20.0
  duration_s: 180.0
delays:
  reaction_range_s: [0.0, 0.0]
  long_delay_chance: {long_delay_chance}
  long_delay_range_s: [{long_delay_range[0]}, {long_delay_range[1]}]
  short_page_delay_range_s: [{short_page_delay_range[0]}, {short_page_delay_range[1]}]
  after_cycle_mouse_delay_range_s: [0.0, 0.0]
retries:
  attempts_per_page: 2
  page_sessions: 2
  cloudflare_timeout_s: 2.0
  cloudflare_absent_frames: 2
  post_check_initial_delay_s: 0.0
  post_check_timeout_s: 0.6
  post_check_poll_interval_s: 0.05
  join_confirm_frames: 3
  join_fail_frames: 2
  between_attempts_delay_s: [0.0, 0.0]
  after_refresh_wait_s: [0.0, 0.0]
  page_ready_attempts: 2
  page_ready_poll_s: [0.0, 0.0]
browser:
  launch_stagger_s: [0.0, 0.0]
  shutdown_grace_s: 0.05
storage:
  history_db: "{db_path.as_posix()}"
chances:
  "0:00-24:00":
    20: {chance}
""",
        encoding="utf-8",
    )

    cfg_mgr = ConfigManager(cfg_path, example_path=None)
    cfg_mgr.load()
    history = HistoryStorage(db_path)
    sse = RainSSEClient()
    paired: list[AccountWindow] = []
    ctrl_ref: list = []
    launcher = FakeLauncher(paired, ctrl_ref)
    yolo = ScriptedYOLO(yolo_sequence)

    ctrl = RainController(
        config_manager=cfg_mgr,
        yolo_model=yolo,  # type: ignore[arg-type]
        paired_accounts=paired,
        rain_api=sse,
        history=history,
        accounts_dir=accounts_dir,
        launcher=launcher,
    )
    ctrl_ref.append(ctrl)
    return ctrl, history, launcher, sse


def test_skip_by_chance_does_not_launch_browser(tmp_path: Path):
    import pyautogui

    pyautogui.FAILSAFE = True
    ctrl, history, launcher, _ = _setup_controller(tmp_path, chance=0.0, yolo_sequence=[{}])
    rid = history.record_rain_start(scrap=50.0, users=100)
    ctrl.current_rain_scrap = 50.0
    ctrl.current_user_count = 100

    asyncio.run(ctrl.collect_rain("rain_start", rid))

    assert pyautogui.FAILSAFE is False
    assert launcher.launched == []
    rains = history.query_recent_rains(hours=1.0)
    assert rains[0].status == "SKIPPED"


def test_collect_confirmed_through_cloudflare_with_blurred_background(tmp_path: Path):
    sequence = [
        {"join_rain": (500, 500, 100, 40)},  # initial poll 1
        {"join_rain": (500, 500, 100, 40)},  # initial poll 2 (steady coords)
        {"join_rain": (500, 500, 100, 40), "cloudflare_loading": (900, 500, 120, 40)},
        {"join_rain": (500, 500, 100, 40), "confirm_cloudflare": (900, 500, 120, 40)},
        {"join_rain": (500, 500, 100, 40), "cloudflare_loading": (900, 500, 120, 40)},
        {"rain_joined": (500, 500, 100, 40)},  # modal absent 1
        {"rain_joined": (500, 500, 100, 40)},  # modal absent 2 -> closed, post-check starts
    ]
    ctrl, history, launcher, _ = _setup_controller(tmp_path, chance=1.0, yolo_sequence=sequence)

    async def _run():
        with (
            mock.patch.object(ctrl, "_human_click_sync") as mock_click,
            mock.patch.object(ctrl, "random_mouse_move", new=mock.AsyncMock()),
            mock.patch("raincollector.main.rain_controller.random_sleep", new=mock.AsyncMock(return_value=0.0)),
        ):
            rid = history.record_rain_start(scrap=100.0, users=200)
            ctrl.current_rain_scrap = 100.0
            ctrl.current_user_count = 200
            await ctrl.collect_rain("rain_start", rid)
            return mock_click.call_count

    clicks = asyncio.run(_run())
    assert clicks == 2  # 1 join_rain + 1 confirm_cloudflare
    assert len(launcher.launched) == 1
    assert len(launcher.terminated) == 1

    rains = history.query_recent_rains(hours=1.0)
    assert rains[0].status == "CONFIRMED"
    attempts = history.get_account_attempts_for_rains([rains[0].id])[rains[0].id]
    assert attempts[0].attempts == 1
    assert attempts[0].page_sessions == 1


def test_retry_succeeds_after_page_refresh_session_2(tmp_path: Path):
    ctrl, history, launcher, _ = _setup_controller(tmp_path, chance=1.0, yolo_sequence=[{}])
    click_counter = {"count": 0}

    async def dynamic_detect(grayscale: bool = False) -> dict:
        if click_counter["count"] >= 3:
            return {"rain_joined": (500, 500, 100, 40)}
        return {"join_rain": (500, 500, 100, 40)}

    ctrl.yolo_model.detect_objects = dynamic_detect  # type: ignore[method-assign]

    def count_click(*args, **kwargs):
        click_counter["count"] += 1

    async def _run():
        with (
            mock.patch.object(ctrl, "_human_click_sync", side_effect=count_click),
            mock.patch.object(ctrl, "random_mouse_move", new=mock.AsyncMock()),
            mock.patch("raincollector.main.rain_controller.random_sleep", new=mock.AsyncMock(return_value=0.0)),
        ):
            rid = history.record_rain_start(scrap=120.0, users=220)
            ctrl.current_rain_scrap = 120.0
            ctrl.current_user_count = 220
            await ctrl.collect_rain("rain_start", rid)

    asyncio.run(_run())
    assert click_counter["count"] == 3  # 2 attempts in session 1 + 1 attempt in session 2
    assert launcher.fake_windows[0].keys_sent == ["F5"]

    rains = history.query_recent_rains(hours=1.0)
    assert rains[0].status == "CONFIRMED"
    attempts = history.get_account_attempts_for_rains([rains[0].id])[rains[0].id]
    assert attempts[0].attempts == 3
    assert attempts[0].page_sessions == 2


def test_retry_matrix_exhausted_refreshes_once_and_records_error(tmp_path: Path):
    sequence = [{"join_rain": (500, 500, 100, 40)}]
    ctrl, history, launcher, _ = _setup_controller(tmp_path, chance=1.0, yolo_sequence=sequence)

    async def _run():
        with (
            mock.patch.object(ctrl, "_human_click_sync") as mock_click,
            mock.patch.object(ctrl, "random_mouse_move", new=mock.AsyncMock()),
            mock.patch("raincollector.main.rain_controller.random_sleep", new=mock.AsyncMock(return_value=0.0)),
        ):
            rid = history.record_rain_start(scrap=150.0, users=250)
            ctrl.current_rain_scrap = 150.0
            ctrl.current_user_count = 250
            await ctrl.collect_rain("rain_start", rid)
            return mock_click.call_count

    clicks = asyncio.run(_run())
    assert clicks == 4
    assert launcher.fake_windows[0].keys_sent == ["F5"]
    assert len(launcher.terminated) == 1

    rains = history.query_recent_rains(hours=1.0)
    assert rains[0].status == "ERROR"
    attempts = history.get_account_attempts_for_rains([rains[0].id])[rains[0].id]
    assert attempts[0].attempts == 4
    assert attempts[0].page_sessions == 2
    assert attempts[0].error_short is not None


def test_long_delay_waits_before_browser_launch(tmp_path: Path):
    sequence = [{"rain_joined": (500, 500, 100, 40)}]
    ctrl, history, launcher, _ = _setup_controller(
        tmp_path,
        chance=1.0,
        yolo_sequence=sequence,
        long_delay_chance=1.0,
        long_delay_range=(12.34, 12.34),
        short_page_delay_range=(3.50, 3.50),
    )

    events_order: list[str] = []
    orig_launch = launcher.launch

    def tracked_launch(path: Path):
        events_order.append("launch")
        return orig_launch(path)

    launcher.launch = tracked_launch  # type: ignore[method-assign]

    async def fake_sleep(seconds: float):
        if abs(seconds - 11.34) < 0.05:
            events_order.append(f"pre_wait:{seconds:.2f}")

    async def _run():
        with (
            mock.patch.object(ctrl, "random_mouse_move", new=mock.AsyncMock()),
            mock.patch("raincollector.main.rain_controller.asyncio.sleep", side_effect=fake_sleep),
            mock.patch("raincollector.main.rain_controller.random_sleep", new=mock.AsyncMock(return_value=0.0)),
        ):
            rid = history.record_rain_start(scrap=90.0, users=140)
            ctrl.current_rain_scrap = 90.0
            ctrl.current_user_count = 140
            ctrl._rain_start_monotonic = 1000.0
            with mock.patch("raincollector.main.rain_controller.time.monotonic", return_value=1001.0):
                await ctrl.collect_rain("rain_start", rid)

    asyncio.run(_run())
    assert events_order == ["pre_wait:11.34", "launch"]


def test_rain_now_does_not_duplicate_handled_rain(tmp_path: Path):
    ctrl, history, _, sse = _setup_controller(tmp_path, chance=0.0, yolo_sequence=[{}])

    async def _run():
        sse.rain_start.emit(RainEvent(event="rain_start", scrap=30.0, users=50))
        await asyncio.sleep(0.05)
        sse.rain_now.emit(RainEvent(event="rain_now", scrap=45.0, users=100))
        await asyncio.sleep(0.05)
        sse.rain_ended.emit(RainEvent(event="rain_ended", scrap=45.0, users=100))
        await asyncio.sleep(0.05)

    asyncio.run(_run())
    rains = history.query_recent_rains(hours=1.0)
    assert len(rains) == 1
    assert rains[0].status == "SKIPPED"
    assert rains[0].scrap == 45.0


def test_linux_launcher_terminate_escalates_sigterm_to_sigkill():
    import subprocess

    launcher = LinuxLauncher()
    fake_proc = mock.MagicMock()
    fake_proc.pid = 424242
    fake_proc.poll.return_value = None
    fake_proc.wait.side_effect = [subprocess.TimeoutExpired("bash", 1.0), None]

    with mock.patch.object(os, "killpg", create=True) as mock_killpg:
        launcher.terminate(fake_proc, grace_s=0.1)
        assert mock_killpg.call_args_list == [
            mock.call(424242, signal.SIGTERM),
            mock.call(424242, getattr(signal, "SIGKILL", signal.SIGTERM)),
        ]


def test_linux_launcher_terminate_skips_already_exited_process():
    launcher = LinuxLauncher()
    fake_proc = mock.MagicMock()
    fake_proc.pid = 424242
    fake_proc.poll.return_value = 0

    with mock.patch.object(os, "killpg", create=True) as mock_killpg:
        launcher.terminate(fake_proc, grace_s=0.1)
        mock_killpg.assert_not_called()


def test_linux_launcher_terminate_refuses_self_pgid():
    launcher = LinuxLauncher()
    fake_proc = mock.MagicMock()
    fake_proc.pid = 424242
    fake_proc.poll.return_value = None

    with (
        mock.patch.object(os, "getpgid", side_effect=lambda pid: 1000, create=True),
        mock.patch.object(os, "killpg", create=True) as mock_killpg,
    ):
        launcher.terminate(fake_proc, grace_s=0.1)
        mock_killpg.assert_not_called()


def test_profile_shortcuts_exclude_example_templates(tmp_path: Path):
    ctrl, _, _, _ = _setup_controller(tmp_path, chance=1.0, yolo_sequence=[{}])
    (ctrl.accounts_dir / "example_profile.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    (ctrl.accounts_dir / "example.sh").write_text("#!/bin/bash\n", encoding="utf-8")

    shortcuts = ctrl._get_profile_shortcuts()
    assert [p.name for p in shortcuts] == ["TestProfile.sh"]


def test_transient_rain_joined_spinner_resets_and_retries(tmp_path: Path):
    """Two false rain_joined frames during loading spinner followed by join_rain must NOT confirm."""
    ctrl, history, _, _ = _setup_controller(tmp_path, chance=1.0, yolo_sequence=[{}])
    state = {"clicks": 0, "post_calls_after_click1": 0}

    async def dynamic_detect(grayscale: bool = False) -> dict:
        if state["clicks"] == 0:
            return {"join_rain": (500, 500, 100, 40)}
        if state["clicks"] == 1:
            state["post_calls_after_click1"] += 1
            # First 2 checks after cloudflare (calls 3 and 4) return false spinner rain_joined,
            # then revert to join_rain (simulating backend security check rejection)
            if state["post_calls_after_click1"] in (3, 4):
                return {"rain_joined": (500, 500, 100, 40)}
            return {"join_rain": (500, 500, 100, 40)}
        # On attempt 2, genuinely succeeds and stays rain_joined
        return {"rain_joined": (500, 500, 100, 40)}

    ctrl.yolo_model.detect_objects = dynamic_detect  # type: ignore[method-assign]

    def count_click(*args, **kwargs):
        state["clicks"] += 1

    async def _run():
        with (
            mock.patch.object(ctrl, "_human_click_sync", side_effect=count_click),
            mock.patch.object(ctrl, "random_mouse_move", new=mock.AsyncMock()),
            mock.patch("raincollector.main.rain_controller.random_sleep", new=mock.AsyncMock(return_value=0.0)),
        ):
            rid = history.record_rain_start(scrap=100.0, users=200)
            ctrl.current_rain_scrap = 100.0
            ctrl.current_user_count = 200
            await ctrl.collect_rain("rain_start", rid)

    asyncio.run(_run())
    assert state["clicks"] == 2  # Rejected false confirmation on attempt 1, succeeded on attempt 2
    rains = history.query_recent_rains(hours=1.0)
    assert rains[0].status == "CONFIRMED"
    attempts = history.get_account_attempts_for_rains([rains[0].id])[rains[0].id]
    assert attempts[0].attempts == 2
    assert attempts[0].page_sessions == 1


def test_human_click_moves_cursor_away_after_click(tmp_path: Path):
    ctrl, _, _, _ = _setup_controller(tmp_path, chance=1.0, yolo_sequence=[{}])
    events: list[tuple[str, tuple]] = []

    def fake_move(x, y, **kwargs):
        events.append(("move", (x, y)))

    def fake_click():
        events.append(("click", ()))

    with (
        mock.patch("raincollector.main.rain_controller.human_moveTo", side_effect=fake_move),
        mock.patch("raincollector.main.rain_controller.pyautogui.click", side_effect=fake_click),
        mock.patch("raincollector.main.rain_controller.pyautogui.size", return_value=(1920, 1080)),
        mock.patch("raincollector.main.rain_controller.time.sleep"),
    ):
        ctrl._human_click_sync(96, 847)

    assert len(events) == 3
    assert events[0] == ("move", (96, 847))
    assert events[1] == ("click", ())
    assert events[2][0] == "move"
    away_x, away_y = events[2][1]
    assert 1200 <= away_x <= 1800
    assert 150 <= away_y <= 920


def test_ticket_upgrade_collects_when_scrap_rises_past_fixed_roll(tmp_path: Path):
    ctrl, history, launcher, sse = _setup_controller(tmp_path, chance=0.40, yolo_sequence=[{}])
    # Update config to multi-tier schedule
    ctrl.config_manager.config_path.write_text(
        ctrl.config_manager.config_path.read_text(encoding="utf-8").replace(
            "    20: 0.4",
            "    20: 0.40\n    200: 0.80\n    500: 0.99",
        ),
        encoding="utf-8",
    )
    ctrl.config_manager.load()

    click_count = {"n": 0}

    async def dynamic_detect(grayscale: bool = False) -> dict:
        if click_count["n"] >= 1:
            return {"rain_joined": (500, 500, 100, 40)}
        return {"join_rain": (500, 500, 100, 40)}

    ctrl.yolo_model.detect_objects = dynamic_detect  # type: ignore[method-assign]

    def count_click(*args, **kwargs):
        click_count["n"] += 1

    async def _run():
        with (
            mock.patch.object(ctrl, "_human_click_sync", side_effect=count_click),
            mock.patch.object(ctrl, "random_mouse_move", new=mock.AsyncMock()),
            mock.patch("raincollector.main.rain_controller.random_sleep", new=mock.AsyncMock(return_value=0.0)),
            mock.patch("raincollector.main.rain_controller.random.random", return_value=0.72),
        ):
            # Starts small (20 scrap, chance 0.40): ticket 0.72 >= 0.40 -> SKIPPED
            sse.rain_start.emit(RainEvent(event="rain_start", scrap=20.0, users=5))
            await asyncio.sleep(0.02)
            assert launcher.launched == []

            # Multiple updates still below 0.72 threshold -> MUST NOT re-roll or launch
            sse.rain_now.emit(RainEvent(event="rain_now", scrap=20.0, users=30))
            sse.rain_now.emit(RainEvent(event="rain_now", scrap=45.0, users=60))
            await asyncio.sleep(0.02)
            assert launcher.launched == []

            # Scrap jumps to 250 (chance 0.80): same ticket 0.72 < 0.80 -> starts collection!
            sse.rain_now.emit(RainEvent(event="rain_now", scrap=250.0, users=120))
            if ctrl._collect_task:
                await ctrl._collect_task

            # Further increases do not duplicate collection
            sse.rain_now.emit(RainEvent(event="rain_now", scrap=560.54, users=220))
            await asyncio.sleep(0.02)
            sse.rain_ended.emit(RainEvent(event="rain_ended", scrap=560.54, users=250))
            await asyncio.sleep(0.02)

    asyncio.run(_run())
    assert len(launcher.launched) == 1
    assert click_count["n"] == 1
    rains = history.query_recent_rains(hours=1.0)
    assert len(rains) == 1
    assert rains[0].status == "CONFIRMED"
    assert rains[0].scrap == 560.54
    assert rains[0].roll == 0.72


def test_ticket_upgrade_ignored_when_too_late_in_rain(tmp_path: Path):
    ctrl, history, launcher, sse = _setup_controller(tmp_path, chance=0.40, yolo_sequence=[{}])
    ctrl.config_manager.config_path.write_text(
        ctrl.config_manager.config_path.read_text(encoding="utf-8").replace(
            "    20: 0.4",
            "    20: 0.40\n    500: 0.99",
        ),
        encoding="utf-8",
    )
    ctrl.config_manager.load()

    async def _run():
        import time as real_time

        with mock.patch("raincollector.main.rain_controller.random.random", return_value=0.72):
            sse.rain_start.emit(RainEvent(event="rain_start", scrap=20.0, users=5))
            await asyncio.sleep(0.02)
            # Simulate 168s elapsed -> only 12s left (< default 20s min_remaining_to_start_s)
            ctrl._rain_start_monotonic = real_time.monotonic() - 168.0
            sse.rain_now.emit(RainEvent(event="rain_now", scrap=600.0, users=200))
            await asyncio.sleep(0.02)
            sse.rain_ended.emit(RainEvent(event="rain_ended", scrap=600.0, users=210))
            await asyncio.sleep(0.02)

    asyncio.run(_run())
    assert launcher.launched == []
    rains = history.query_recent_rains(hours=1.0)
    assert len(rains) == 1
    assert rains[0].status == "SKIPPED"
    assert "too late" in (rains[0].summary or "")
