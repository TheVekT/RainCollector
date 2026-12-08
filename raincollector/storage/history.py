"""SQLite-backed rain collection history storage safe for concurrent CLI reads."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from typing import Iterator, List, Optional


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class AccountAttemptRecord:
    id: int
    rain_id: int
    profile_name: str
    status: str
    attempts: int
    page_sessions: int
    error_short: Optional[str]
    created_at: str


@dataclass(frozen=True)
class RainEventRecord:
    id: int
    started_at: str
    ended_at: Optional[str]
    scrap: float
    users: int
    chance: Optional[float]
    roll: Optional[float]
    status: str
    summary: Optional[str]
    duration_s: Optional[float]


@dataclass(frozen=True)
class HistorySummary:
    total_rains: int
    confirmed: int
    partial: int
    skipped: int
    errors: int
    pending: int
    total_scrap_seen: float


class HistoryStorage:
    """Persistent SQLite storage for rain events and per-account collection attempts."""

    def __init__(self, db_path: str | Path = "data/history.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rain_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    scrap REAL NOT NULL,
                    users INTEGER NOT NULL,
                    chance REAL,
                    roll REAL,
                    status TEXT NOT NULL,
                    summary TEXT,
                    duration_s REAL
                );

                CREATE INDEX IF NOT EXISTS idx_rain_events_started_at
                    ON rain_events(started_at);

                CREATE TABLE IF NOT EXISTS account_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rain_id INTEGER NOT NULL REFERENCES rain_events(id) ON DELETE CASCADE,
                    profile_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    page_sessions INTEGER NOT NULL,
                    error_short TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_account_attempts_rain_id
                    ON account_attempts(rain_id);
                """
            )

    def record_rain_start(
        self,
        scrap: float,
        users: int,
        status: str = "PENDING",
        started_at: Optional[str] = None,
    ) -> int:
        """Insert a new rain event record and return its primary key ID."""
        ts = started_at or _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO rain_events (started_at, scrap, users, status)
                VALUES (?, ?, ?, ?)
                """,
                (ts, float(scrap), int(users), status),
            )
            return int(cur.lastrowid)

    def update_rain_decision(
        self,
        rain_id: int,
        chance: Optional[float],
        roll: Optional[float],
        status: str,
        summary: str,
    ) -> None:
        """Update chance roll and status for an existing rain event."""
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE rain_events
                SET chance = ?, roll = ?, status = ?, summary = ?
                WHERE id = ?
                """,
                (chance, roll, status, summary, rain_id),
            )

    def update_rain_result(
        self,
        rain_id: int,
        status: str,
        summary: str,
        scrap: Optional[float] = None,
        users: Optional[int] = None,
    ) -> None:
        """Update final collection outcome and optional latest scrap/users metrics."""
        with self._connect() as conn:
            if scrap is not None and users is not None:
                conn.execute(
                    """
                    UPDATE rain_events
                    SET status = ?, summary = ?, scrap = ?, users = ?
                    WHERE id = ?
                    """,
                    (status, summary, float(scrap), int(users), rain_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE rain_events
                    SET status = ?, summary = ?
                    WHERE id = ?
                    """,
                    (status, summary, rain_id),
                )

    def update_rain_ended(
        self,
        rain_id: int,
        scrap: float,
        users: int,
        ended_at: Optional[str] = None,
    ) -> None:
        """Record end timestamp, duration, and final scrap/users counts."""
        end_iso = ended_at or _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT started_at FROM rain_events WHERE id = ?", (rain_id,)
            ).fetchone()
            duration_s: Optional[float] = None
            if row and row["started_at"]:
                try:
                    start_dt = datetime.fromisoformat(row["started_at"])
                    end_dt = datetime.fromisoformat(end_iso)
                    duration_s = round(max(0.0, (end_dt - start_dt).total_seconds()), 2)
                except ValueError:
                    duration_s = None

            conn.execute(
                """
                UPDATE rain_events
                SET ended_at = ?, scrap = ?, users = ?, duration_s = ?
                WHERE id = ?
                """,
                (end_iso, float(scrap), int(users), duration_s, rain_id),
            )

    def record_account_attempt(
        self,
        rain_id: int,
        profile_name: str,
        status: str,
        attempts: int,
        page_sessions: int,
        error_short: Optional[str] = None,
    ) -> int:
        """Insert a per-account collection outcome row."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO account_attempts (
                    rain_id, profile_name, status, attempts, page_sessions, error_short, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rain_id,
                    profile_name,
                    status,
                    int(attempts),
                    int(page_sessions),
                    error_short,
                    _utc_now_iso(),
                ),
            )
            return int(cur.lastrowid)

    def query_recent_rains(
        self,
        hours: Optional[float] = 24.0,
        status: Optional[str] = None,
        limit: Optional[int] = 100,
    ) -> List[RainEventRecord]:
        """Return rain events filtered by optional time window, status, and max count, newest first."""
        conditions: list[str] = []
        params: list[object] = []

        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            conditions.append("started_at >= ?")
            params.append(cutoff)

        if status and status.upper() != "ALL":
            conditions.append("UPPER(status) = ?")
            params.append(status.upper())

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        limit_clause = ""
        if limit is not None:
            limit_clause = "LIMIT ?"
            params.append(int(limit))

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, started_at, ended_at, scrap, users, chance, roll, status, summary, duration_s
                FROM rain_events
                {where_clause}
                ORDER BY started_at DESC, id DESC
                {limit_clause}
                """,
                params,
            ).fetchall()

        return [
            RainEventRecord(
                id=row["id"],
                started_at=row["started_at"],
                ended_at=row["ended_at"],
                scrap=float(row["scrap"]),
                users=int(row["users"]),
                chance=row["chance"],
                roll=row["roll"],
                status=row["status"],
                summary=row["summary"],
                duration_s=row["duration_s"],
            )
            for row in rows
        ]

    def get_account_attempts_for_rains(self, rain_ids: List[int]) -> dict[int, List[AccountAttemptRecord]]:
        """Fetch account attempt details grouped by rain_id."""
        if not rain_ids:
            return {}
        placeholders = ",".join("?" for _ in rain_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, rain_id, profile_name, status, attempts, page_sessions, error_short, created_at
                FROM account_attempts
                WHERE rain_id IN ({placeholders})
                ORDER BY id ASC
                """,
                rain_ids,
            ).fetchall()

        grouped: dict[int, List[AccountAttemptRecord]] = {rid: [] for rid in rain_ids}
        for row in rows:
            rec = AccountAttemptRecord(
                id=row["id"],
                rain_id=row["rain_id"],
                profile_name=row["profile_name"],
                status=row["status"],
                attempts=int(row["attempts"]),
                page_sessions=int(row["page_sessions"]),
                error_short=row["error_short"],
                created_at=row["created_at"],
            )
            grouped.setdefault(rec.rain_id, []).append(rec)
        return grouped

    def get_summary(
        self,
        hours: Optional[float] = 24.0,
        limit: Optional[int] = None,
    ) -> HistorySummary:
        """Compute aggregate statistics over the optional `hours` window and/or last `limit` rains."""
        conditions: list[str] = []
        params: list[object] = []

        if hours is not None:
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
            conditions.append("started_at >= ?")
            params.append(cutoff)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        limit_clause = ""
        if limit is not None:
            limit_clause = "LIMIT ?"
            params.append(int(limit))

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT status, scrap
                FROM rain_events
                {where_clause}
                ORDER BY started_at DESC, id DESC
                {limit_clause}
                """,
                params,
            ).fetchall()

        confirmed = partial = skipped = errors = pending = 0
        scrap_seen = 0.0

        for row in rows:
            st = str(row["status"]).upper()
            scrap_seen += float(row["scrap"])
            if st == "CONFIRMED":
                confirmed += 1
            elif st == "PARTIAL":
                partial += 1
            elif st == "SKIPPED":
                skipped += 1
            elif st == "ERROR":
                errors += 1
            else:
                pending += 1

        return HistorySummary(
            total_rains=len(rows),
            confirmed=confirmed,
            partial=partial,
            skipped=skipped,
            errors=errors,
            pending=pending,
            total_scrap_seen=round(scrap_seen, 2),
        )
