"""Tests for SQLite rain history storage and SSH CLI commands."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

from raincollector.cli import main as cli_main
from raincollector.storage.history import HistoryStorage


def test_history_storage_lifecycle_and_queries(tmp_path: Path):
    db_path = tmp_path / "history.db"
    storage = HistoryStorage(db_path)

    now = datetime.now(timezone.utc)
    old_ts = (now - timedelta(hours=30)).isoformat()

    # Old rain outside 24h window
    old_id = storage.record_rain_start(scrap=50.0, users=100, status="CONFIRMED", started_at=old_ts)
    storage.update_rain_result(old_id, status="CONFIRMED", summary="Old rain")

    # Recent confirmed rain
    r1 = storage.record_rain_start(scrap=120.5, users=250)
    storage.update_rain_decision(r1, chance=0.85, roll=0.22, status="PENDING", summary="Collecting")
    storage.record_account_attempt(r1, profile_name="TheVekT", status="CONFIRMED", attempts=1, page_sessions=1)
    storage.update_rain_result(r1, status="CONFIRMED", summary="Confirmed 1/1 account(s)", scrap=140.0, users=400)
    storage.update_rain_ended(r1, scrap=145.0, users=420)

    # Recent skipped rain
    r2 = storage.record_rain_start(scrap=25.0, users=30)
    storage.update_rain_decision(r2, chance=0.25, roll=0.77, status="SKIPPED", summary="Skipped by chance")

    # Recent error rain
    r3 = storage.record_rain_start(scrap=200.0, users=150)
    storage.update_rain_decision(r3, chance=0.90, roll=0.10, status="PENDING", summary="Collecting")
    storage.record_account_attempt(
        r3,
        profile_name="TheVekT",
        status="ERROR",
        attempts=4,
        page_sessions=2,
        error_short="Join not confirmed (security check or rejection)",
    )
    storage.update_rain_result(r3, status="ERROR", summary="TheVekT: Join not confirmed")

    recent = storage.query_recent_rains(hours=24.0)
    assert [r.id for r in recent] == [r3, r2, r1]
    assert recent[2].duration_s is not None

    errors_only = storage.query_recent_rains(hours=24.0, status="ERROR")
    assert len(errors_only) == 1 and errors_only[0].id == r3

    attempts = storage.get_account_attempts_for_rains([r1, r3])
    assert attempts[r1][0].profile_name == "TheVekT"
    assert attempts[r3][0].attempts == 4

    summary = storage.get_summary(hours=24.0)
    assert summary.total_rains == 3
    assert summary.confirmed == 1
    assert summary.skipped == 1
    assert summary.errors == 1
    assert summary.total_scrap_collected == 145.0
    assert summary.total_scrap_seen == 370.0


def test_cli_stats_and_config_commands(tmp_path: Path, capsys):
    db_file = tmp_path / "hist.db"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"""
storage:
  history_db: "{db_file.as_posix()}"
chances:
  "0:00-24:00":
    20: 0.75
""",
        encoding="utf-8",
    )

    storage = HistoryStorage(db_file)
    rid = storage.record_rain_start(scrap=88.5, users=120)
    storage.update_rain_decision(rid, chance=0.75, roll=0.12, status="CONFIRMED", summary="Confirmed 1/1 account(s)")

    rc_config = cli_main(["--config", str(cfg_file), "config"])
    assert rc_config == 0
    out_cfg = capsys.readouterr().out
    assert "Configuration Valid" in out_cfg
    assert "75%" in out_cfg

    rc_stats = cli_main(["--config", str(cfg_file), "stats", "--hours", "24"])
    assert rc_stats == 0
    out_stats = capsys.readouterr().out
    assert "88.50" in out_stats
    assert "CONFIRMED" in out_stats
