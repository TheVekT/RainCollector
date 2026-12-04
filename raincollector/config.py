"""Configuration loading, validation, chance evaluation, and hot-reload support."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import logging
from pathlib import Path
import shutil
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import yaml

logger = logging.getLogger("raincollector.config")

DEFAULT_CHANCES: Dict[str, Dict[float, float]] = {
    "0:00-6:00": {20.0: 0.10, 50.0: 0.20, 100.0: 0.30, 200.0: 0.40, 400.0: 0.50, 600.0: 0.70, 1000.0: 1.00},
    "6:00-12:00": {20.0: 0.25, 50.0: 0.30, 100.0: 0.40, 200.0: 0.45, 400.0: 0.60, 600.0: 0.80, 1000.0: 1.00},
    "12:00-18:00": {20.0: 0.60, 50.0: 0.75, 100.0: 0.85, 200.0: 0.90, 400.0: 0.98, 600.0: 0.99, 1000.0: 1.00},
    "18:00-24:00": {20.0: 0.70, 50.0: 0.75, 100.0: 0.91, 200.0: 0.98, 400.0: 0.99, 600.0: 1.00, 1000.0: 1.00},
}


class ConfigError(ValueError):
    """Raised when configuration parsing or validation fails."""


@dataclass(frozen=True)
class SseConfig:
    url: str = "https://rainbot.duckdns.org/api/v1/rain/stream/"
    heartbeat_timeout_s: float = 45.0
    connect_timeout_s: float = 10.0
    reconnect_min_delay_s: float = 1.0
    reconnect_max_delay_s: float = 60.0


@dataclass(frozen=True)
class RainConfig:
    min_scrap: float = 20.0
    duration_s: float = 180.0
    min_remaining_to_start_s: float = 20.0
    timezone: str = "local"


@dataclass(frozen=True)
class DelayConfig:
    reaction_range_s: Tuple[float, float] = (0.50, 1.50)
    long_delay_chance: float = 0.70
    long_delay_range_s: Tuple[float, float] = (10.00, 40.00)
    short_page_delay_range_s: Tuple[float, float] = (2.00, 5.00)
    min_remaining_for_long_delay_s: float = 60.00
    after_cycle_mouse_delay_range_s: Tuple[float, float] = (1.50, 2.50)


@dataclass(frozen=True)
class RetryConfig:
    attempts_per_page: int = 2
    page_sessions: int = 2
    cloudflare_timeout_s: float = 10.0
    cloudflare_absent_frames: int = 2
    post_check_initial_delay_s: float = 0.8
    post_check_timeout_s: float = 5.5
    post_check_poll_interval_s: float = 0.55
    join_confirm_frames: int = 3
    join_fail_frames: int = 2
    between_attempts_delay_s: Tuple[float, float] = (0.60, 1.40)
    after_refresh_wait_s: Tuple[float, float] = (2.50, 3.50)
    page_ready_attempts: int = 5
    page_ready_poll_s: Tuple[float, float] = (0.80, 1.20)


@dataclass(frozen=True)
class BrowserConfig:
    ws_host: str = "127.0.0.1"
    ws_port: int = 42332
    bandit_url: str = "https://bandit.camp/"
    connect_timeout_s: float = 60.0
    launch_stagger_s: Tuple[float, float] = (1.50, 2.50)
    shutdown_grace_s: float = 3.0
    pyautogui_failsafe: bool = False


@dataclass(frozen=True)
class StorageConfig:
    history_db: str = "data/history.db"


@dataclass(frozen=True)
class LoggingConfig:
    dir: str = "logs"
    level: str = "INFO"
    max_bytes: int = 10 * 1024 * 1024
    backup_count: int = 10


@dataclass(frozen=True)
class AppConfig:
    sse: SseConfig = field(default_factory=SseConfig)
    rain: RainConfig = field(default_factory=RainConfig)
    delays: DelayConfig = field(default_factory=DelayConfig)
    retries: RetryConfig = field(default_factory=RetryConfig)
    browser: BrowserConfig = field(default_factory=BrowserConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    chances: Dict[str, Dict[float, float]] = field(
        default_factory=lambda: {k: dict(v) for k, v in DEFAULT_CHANCES.items()}
    )


def _parse_time_to_minutes(time_str: str, is_end: bool = False) -> int:
    parts = time_str.strip().split(":")
    if len(parts) not in (1, 2):
        raise ConfigError(f"Invalid time format: '{time_str}'")
    hour = int(parts[0])
    minute = int(parts[1]) if len(parts) == 2 else 0
    if hour == 24 and minute == 0 and is_end:
        return 24 * 60
    if hour == 0 and minute == 0 and is_end:
        return 24 * 60
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ConfigError(f"Time out of range: '{time_str}'")
    return hour * 60 + minute


def _parse_time_range(range_str: str) -> Tuple[int, int]:
    if "-" not in range_str:
        raise ConfigError(f"Invalid time range '{range_str}': expected 'HH:MM-HH:MM'")
    start_str, end_str = range_str.split("-", 1)
    start_min = _parse_time_to_minutes(start_str, is_end=False)
    end_min = _parse_time_to_minutes(end_str, is_end=True)
    return start_min, end_min


def _parse_range(raw: Any, name: str, default: Tuple[float, float]) -> Tuple[float, float]:
    if raw is None:
        return default
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise ConfigError(f"'{name}' must be a 2-element [min, max] list")
    low = float(raw[0])
    high = float(raw[1])
    if low < 0 or high < low:
        raise ConfigError(f"'{name}' must satisfy 0 <= min <= max, got [{low}, {high}]")
    return (low, high)


def _parse_chances(raw_chances: Any) -> Dict[str, Dict[float, float]]:
    if raw_chances is None:
        return {k: dict(v) for k, v in DEFAULT_CHANCES.items()}
    if not isinstance(raw_chances, dict) or not raw_chances:
        raise ConfigError("'chances' must be a non-empty mapping of time ranges")

    parsed: Dict[str, Dict[float, float]] = {}
    for time_range, thresholds in raw_chances.items():
        if not isinstance(time_range, str):
            raise ConfigError(f"Time range key must be string, got {type(time_range).__name__}")
        _parse_time_range(time_range)
        if not isinstance(thresholds, dict) or not thresholds:
            raise ConfigError(f"Thresholds for '{time_range}' must be a non-empty mapping")
        parsed_thresholds: Dict[float, float] = {}
        for scrap_key, prob_val in thresholds.items():
            scrap_num = float(scrap_key)
            prob_num = float(prob_val)
            if scrap_num < 0:
                raise ConfigError(f"Scrap threshold cannot be negative: {scrap_num}")
            if not (0.0 <= prob_num <= 1.0):
                raise ConfigError(f"Chance for scrap {scrap_num} in '{time_range}' must be in [0.0, 1.0], got {prob_num}")
            parsed_thresholds[scrap_num] = prob_num
        parsed[time_range] = parsed_thresholds
    return parsed


def _now_in_timezone(tz_name: str) -> datetime:
    if not tz_name or tz_name.lower() == "local":
        return datetime.now()
    try:
        return datetime.now(ZoneInfo(tz_name))
    except Exception:
        logger.warning("Unknown timezone '%s'; falling back to local system time.", tz_name)
        return datetime.now()


def get_chance(
    scrap: float,
    config: AppConfig,
    current_time: Optional[datetime] = None,
) -> float:
    """Return the configured collection probability [0.0, 1.0] for the given scrap and time."""
    now = current_time or _now_in_timezone(config.rain.timezone)
    current_minutes = now.hour * 60 + now.minute

    matching_thresholds: Optional[Dict[float, float]] = None
    for time_range, thresholds in config.chances.items():
        start_min, end_min = _parse_time_range(time_range)
        if start_min < end_min:
            in_range = start_min <= current_minutes < end_min
        elif start_min > end_min:
            in_range = current_minutes >= start_min or current_minutes < end_min
        else:
            in_range = True
        if in_range:
            matching_thresholds = thresholds
            break

    if not matching_thresholds:
        return 0.0

    sorted_thresholds = sorted(matching_thresholds.items(), key=lambda item: item[0])
    if scrap < sorted_thresholds[0][0]:
        return 0.0

    selected_chance = 0.0
    for threshold, prob in sorted_thresholds:
        if scrap >= threshold:
            selected_chance = prob
        else:
            break
    return selected_chance


def parse_config_dict(raw: Dict[str, Any]) -> AppConfig:
    """Validate and convert a raw YAML dictionary into an AppConfig instance."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("Root configuration must be a YAML mapping")

    sse_raw = raw.get("sse", {}) or {}
    rain_raw = raw.get("rain", {}) or {}
    delays_raw = raw.get("delays", {}) or {}
    retries_raw = raw.get("retries", {}) or {}
    browser_raw = raw.get("browser", {}) or {}
    storage_raw = raw.get("storage", {}) or {}
    logging_raw = raw.get("logging", {}) or {}

    sse = SseConfig(
        url=str(sse_raw.get("url", SseConfig.url)),
        heartbeat_timeout_s=float(sse_raw.get("heartbeat_timeout_s", SseConfig.heartbeat_timeout_s)),
        connect_timeout_s=float(sse_raw.get("connect_timeout_s", SseConfig.connect_timeout_s)),
        reconnect_min_delay_s=float(sse_raw.get("reconnect_min_delay_s", SseConfig.reconnect_min_delay_s)),
        reconnect_max_delay_s=float(sse_raw.get("reconnect_max_delay_s", SseConfig.reconnect_max_delay_s)),
    )
    if not sse.url.startswith(("http://", "https://")):
        raise ConfigError(f"sse.url must start with http:// or https://, got '{sse.url}'")
    if sse.heartbeat_timeout_s <= 0 or sse.connect_timeout_s <= 0:
        raise ConfigError("SSE timeouts must be positive")
    if sse.reconnect_min_delay_s <= 0 or sse.reconnect_max_delay_s < sse.reconnect_min_delay_s:
        raise ConfigError("SSE reconnect delays are invalid")

    rain = RainConfig(
        min_scrap=float(rain_raw.get("min_scrap", RainConfig.min_scrap)),
        duration_s=float(rain_raw.get("duration_s", RainConfig.duration_s)),
        min_remaining_to_start_s=float(
            rain_raw.get("min_remaining_to_start_s", RainConfig.min_remaining_to_start_s)
        ),
        timezone=str(rain_raw.get("timezone", RainConfig.timezone)),
    )
    if rain.min_scrap < 0 or rain.duration_s <= 0 or rain.min_remaining_to_start_s < 0:
        raise ConfigError("rain.min_scrap >= 0, rain.duration_s > 0, and min_remaining_to_start_s >= 0 required")

    long_chance = float(delays_raw.get("long_delay_chance", DelayConfig.long_delay_chance))
    if not (0.0 <= long_chance <= 1.0):
        raise ConfigError(f"delays.long_delay_chance must be in [0.0, 1.0], got {long_chance}")
    delays = DelayConfig(
        reaction_range_s=_parse_range(
            delays_raw.get("reaction_range_s"), "delays.reaction_range_s", DelayConfig.reaction_range_s
        ),
        long_delay_chance=long_chance,
        long_delay_range_s=_parse_range(
            delays_raw.get("long_delay_range_s"), "delays.long_delay_range_s", DelayConfig.long_delay_range_s
        ),
        short_page_delay_range_s=_parse_range(
            delays_raw.get("short_page_delay_range_s"),
            "delays.short_page_delay_range_s",
            DelayConfig.short_page_delay_range_s,
        ),
        min_remaining_for_long_delay_s=float(
            delays_raw.get("min_remaining_for_long_delay_s", DelayConfig.min_remaining_for_long_delay_s)
        ),
        after_cycle_mouse_delay_range_s=_parse_range(
            delays_raw.get("after_cycle_mouse_delay_range_s"),
            "delays.after_cycle_mouse_delay_range_s",
            DelayConfig.after_cycle_mouse_delay_range_s,
        ),
    )

    retries = RetryConfig(
        attempts_per_page=int(retries_raw.get("attempts_per_page", RetryConfig.attempts_per_page)),
        page_sessions=int(retries_raw.get("page_sessions", RetryConfig.page_sessions)),
        cloudflare_timeout_s=float(retries_raw.get("cloudflare_timeout_s", RetryConfig.cloudflare_timeout_s)),
        cloudflare_absent_frames=int(
            retries_raw.get("cloudflare_absent_frames", RetryConfig.cloudflare_absent_frames)
        ),
        post_check_initial_delay_s=float(
            retries_raw.get("post_check_initial_delay_s", RetryConfig.post_check_initial_delay_s)
        ),
        post_check_timeout_s=float(retries_raw.get("post_check_timeout_s", RetryConfig.post_check_timeout_s)),
        post_check_poll_interval_s=float(
            retries_raw.get("post_check_poll_interval_s", RetryConfig.post_check_poll_interval_s)
        ),
        join_confirm_frames=int(retries_raw.get("join_confirm_frames", RetryConfig.join_confirm_frames)),
        join_fail_frames=int(retries_raw.get("join_fail_frames", RetryConfig.join_fail_frames)),
        between_attempts_delay_s=_parse_range(
            retries_raw.get("between_attempts_delay_s"),
            "retries.between_attempts_delay_s",
            RetryConfig.between_attempts_delay_s,
        ),
        after_refresh_wait_s=_parse_range(
            retries_raw.get("after_refresh_wait_s"),
            "retries.after_refresh_wait_s",
            RetryConfig.after_refresh_wait_s,
        ),
        page_ready_attempts=int(retries_raw.get("page_ready_attempts", RetryConfig.page_ready_attempts)),
        page_ready_poll_s=_parse_range(
            retries_raw.get("page_ready_poll_s"), "retries.page_ready_poll_s", RetryConfig.page_ready_poll_s
        ),
    )
    if (
        retries.attempts_per_page < 1
        or retries.page_sessions < 1
        or retries.page_ready_attempts < 1
        or retries.join_confirm_frames < 1
        or retries.join_fail_frames < 1
        or retries.cloudflare_absent_frames < 1
    ):
        raise ConfigError("Retry and confirmation frame counts must be >= 1")
    if (
        retries.cloudflare_timeout_s <= 0
        or retries.post_check_timeout_s <= 0
        or retries.post_check_poll_interval_s <= 0
        or retries.post_check_initial_delay_s < 0
    ):
        raise ConfigError("Retry timeouts and poll intervals are invalid")

    browser = BrowserConfig(
        ws_host=str(browser_raw.get("ws_host", BrowserConfig.ws_host)),
        ws_port=int(browser_raw.get("ws_port", BrowserConfig.ws_port)),
        bandit_url=str(browser_raw.get("bandit_url", BrowserConfig.bandit_url)),
        connect_timeout_s=float(browser_raw.get("connect_timeout_s", BrowserConfig.connect_timeout_s)),
        launch_stagger_s=_parse_range(
            browser_raw.get("launch_stagger_s"), "browser.launch_stagger_s", BrowserConfig.launch_stagger_s
        ),
        shutdown_grace_s=float(browser_raw.get("shutdown_grace_s", BrowserConfig.shutdown_grace_s)),
        pyautogui_failsafe=bool(browser_raw.get("pyautogui_failsafe", BrowserConfig.pyautogui_failsafe)),
    )
    if not (1 <= browser.ws_port <= 65535):
        raise ConfigError(f"browser.ws_port out of range: {browser.ws_port}")

    storage = StorageConfig(
        history_db=str(storage_raw.get("history_db", StorageConfig.history_db)),
    )

    log_cfg = LoggingConfig(
        dir=str(logging_raw.get("dir", LoggingConfig.dir)),
        level=str(logging_raw.get("level", LoggingConfig.level)).upper(),
        max_bytes=int(logging_raw.get("max_bytes", LoggingConfig.max_bytes)),
        backup_count=int(logging_raw.get("backup_count", LoggingConfig.backup_count)),
    )

    chances = _parse_chances(raw.get("chances"))

    return AppConfig(
        sse=sse,
        rain=rain,
        delays=delays,
        retries=retries,
        browser=browser,
        storage=storage,
        logging=log_cfg,
        chances=chances,
    )


class ConfigManager:
    """Manages YAML config loading, validation, and safe hot-reloading."""

    def __init__(
        self,
        config_path: str | Path = "config.yaml",
        example_path: Optional[str | Path] = "config.example.yaml",
    ) -> None:
        self.config_path = Path(config_path)
        self.example_path = Path(example_path) if example_path else None
        self._last_mtime_ns: Optional[int] = None
        self._config: Optional[AppConfig] = None

    def ensure_exists(self) -> Path:
        """Create config.yaml from config.example.yaml if config.yaml is missing."""
        if not self.config_path.exists():
            if self.example_path and self.example_path.exists():
                self.config_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.example_path, self.config_path)
                logger.info("Created %s from %s", self.config_path, self.example_path)
        return self.config_path

    def load(self) -> AppConfig:
        """Load and validate configuration from disk."""
        self.ensure_exists()
        if not self.config_path.exists():
            logger.warning("Config file %s not found; using built-in defaults.", self.config_path)
            self._config = AppConfig()
            self._last_mtime_ns = None
            return self._config

        stat_result = self.config_path.stat()
        text = self.config_path.read_text(encoding="utf-8")
        try:
            raw = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ConfigError(f"YAML syntax error in {self.config_path}: {exc}") from exc

        cfg = parse_config_dict(raw)
        self._config = cfg
        self._last_mtime_ns = stat_result.st_mtime_ns
        return cfg

    @property
    def current(self) -> AppConfig:
        """Return currently active configuration, loading it if not yet loaded."""
        if self._config is None:
            return self.load()
        return self._config

    def reload_if_changed(self) -> bool:
        """Hot-reload configuration if mtime changed; retain last valid config on error."""
        if self._config is None:
            self.load()
            return True

        if not self.config_path.exists():
            return False

        try:
            current_mtime = self.config_path.stat().st_mtime_ns
        except OSError as exc:
            logger.error("Failed to stat %s: %s", self.config_path, exc)
            return False

        if self._last_mtime_ns == current_mtime:
            return False

        try:
            text = self.config_path.read_text(encoding="utf-8")
            raw = yaml.safe_load(text)
            new_cfg = parse_config_dict(raw)
        except (OSError, yaml.YAMLError, ConfigError) as exc:
            logger.error(
                "Hot-reload failed for %s (%s). Keeping previous valid configuration.",
                self.config_path,
                exc,
            )
            return False

        self._config = new_cfg
        self._last_mtime_ns = current_mtime
        logger.info("Hot-reloaded configuration from %s", self.config_path)
        return True
