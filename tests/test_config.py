"""Tests for configuration validation, chance schedule evaluation, and hot-reload."""
from datetime import datetime
import os
from pathlib import Path
import time

import pytest

from raincollector.config import ConfigError, ConfigManager, get_chance, parse_config_dict


def test_parse_defaults():
    cfg = parse_config_dict({})
    assert cfg.sse.url == "https://rainbot.duckdns.org/api/v1/rain/stream/"
    assert cfg.retries.attempts_per_page == 2
    assert cfg.retries.page_sessions == 2
    assert cfg.retries.join_confirm_frames == 3
    assert cfg.retries.join_fail_frames == 2
    assert cfg.retries.cloudflare_absent_frames == 2
    assert cfg.delays.short_page_delay_range_s == (2.0, 5.0)
    assert cfg.delays.long_delay_range_s == (10.0, 40.0)
    assert cfg.browser.pyautogui_failsafe is False


def test_invalid_config_raises():
    with pytest.raises(ConfigError):
        parse_config_dict({"sse": {"url": "ws://localhost:8765"}})

    with pytest.raises(ConfigError):
        parse_config_dict({"chances": {"0:00-6:00": {20: 1.5}}})

    with pytest.raises(ConfigError):
        parse_config_dict({"delays": {"long_delay_range_s": [30, 10]}})


def test_get_chance_time_intervals_and_wraparound():
    cfg = parse_config_dict(
        {
            "chances": {
                "22:00-6:00": {20: 0.15, 200: 0.55},
                "6:00-22:00": {20: 0.50, 500: 1.00},
            }
        }
    )
    assert get_chance(15, cfg, datetime(2026, 12, 4, 23, 30)) == 0.0
    assert get_chance(20, cfg, datetime(2026, 12, 4, 23, 30)) == 0.15
    assert get_chance(250, cfg, datetime(2026, 12, 4, 3, 15)) == 0.55
    assert get_chance(20, cfg, datetime(2026, 12, 4, 14, 0)) == 0.50
    assert get_chance(500, cfg, datetime(2026, 12, 4, 14, 0)) == 1.00


def test_config_manager_hot_reload_and_error_recovery(tmp_path: Path):
    example_file = tmp_path / "config.example.yaml"
    cfg_file = tmp_path / "config.yaml"
    example_file.write_text(
        """
rain:
  min_scrap: 20
chances:
  "0:00-24:00":
    20: 0.5
""",
        encoding="utf-8",
    )

    mgr = ConfigManager(cfg_file, example_file)
    cfg1 = mgr.load()
    assert cfg_file.exists()
    assert get_chance(20, cfg1) == 0.5
    assert mgr.reload_if_changed() is False

    # Write updated valid config with guaranteed new mtime
    cfg_file.write_text(
        """
rain:
  min_scrap: 30
chances:
  "0:00-24:00":
    30: 0.9
""",
        encoding="utf-8",
    )
    future_ns = time.time_ns() + 10_000_000
    os.utime(cfg_file, ns=(future_ns, future_ns))

    assert mgr.reload_if_changed() is True
    assert mgr.current.rain.min_scrap == 30.0
    assert get_chance(30, mgr.current) == 0.9

    # Write broken YAML -> should fail gracefully and retain previous valid config
    cfg_file.write_text("rain:\n  min_scrap: [broken\n", encoding="utf-8")
    future_ns2 = future_ns + 10_000_000
    os.utime(cfg_file, ns=(future_ns2, future_ns2))

    assert mgr.reload_if_changed() is False
    assert mgr.current.rain.min_scrap == 30.0
    assert get_chance(30, mgr.current) == 0.9
