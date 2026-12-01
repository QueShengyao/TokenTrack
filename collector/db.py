"""SQLite storage for TokenTrack."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .sources import DailyModelUsage, DaySnapshot, WeeklyPoint

DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "tokentrack.db"

# Per snapshot we keep the top-N models individually and fold the rest into OTHERS,
# which keeps the database small enough to commit to git (~25 rows per hour).
TOP_N_MODELS = 25
OTHERS = "__others__"

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    window_end        TEXT PRIMARY KEY,   -- UTC hour bucket that closes the trailing-24h window
    fetched_at        TEXT NOT NULL,
    total_tokens      INTEGER NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    reasoning_tokens  INTEGER NOT NULL,
    cached_tokens     INTEGER NOT NULL,
    requests          INTEGER NOT NULL,
    model_count       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshot_models (
    window_end        TEXT NOT NULL REFERENCES snapshots(window_end) ON DELETE CASCADE,
    model             TEXT NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    requests          INTEGER NOT NULL,
    PRIMARY KEY (window_end, model)
);

CREATE TABLE IF NOT EXISTS weekly (
    source     TEXT NOT NULL,   -- 'open-closed' | 'top-models'
    week       TEXT NOT NULL,   -- week start date, UTC
    series     TEXT NOT NULL,
    tokens     INTEGER NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (source, week, series)
);

CREATE TABLE IF NOT EXISTS daily_models (
    date       TEXT NOT NULL,
    model      TEXT NOT NULL,
    tokens     INTEGER NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (date, model)
);
CREATE INDEX IF NOT EXISTS idx_daily_models_date ON daily_models(date);
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def save_snapshot(conn: sqlite3.Connection, snap: DaySnapshot, fetched_at: datetime) -> None:
    """Insert or replace the snapshot for ``snap.window_end`` (latest fetch wins)."""
    ms = snap.models
    key = _iso(snap.window_end)
    with conn:
        conn.execute("DELETE FROM snapshots WHERE window_end = ?", (key,))
        conn.execute(
            "INSERT INTO snapshots VALUES (?,?,?,?,?,?,?,?,?)",
            (
                key,
                _iso(fetched_at),
                sum(m.total_tokens for m in ms),
                sum(m.prompt_tokens for m in ms),
                sum(m.completion_tokens for m in ms),
                sum(m.reasoning_tokens for m in ms),
                sum(m.cached_tokens for m in ms),
                sum(m.requests for m in ms),
                sum(1 for m in ms if m.total_tokens > 0),
            ),
        )
        top, rest = ms[:TOP_N_MODELS], ms[TOP_N_MODELS:]
        rows = [(key, m.model, m.prompt_tokens, m.completion_tokens, m.requests) for m in top]
        if rest:
            rows.append((
                key, OTHERS,
                sum(m.prompt_tokens for m in rest),
                sum(m.completion_tokens for m in rest),
                sum(m.requests for m in rest),
            ))
        conn.executemany("INSERT INTO snapshot_models VALUES (?,?,?,?,?)", rows)


def save_weekly(conn: sqlite3.Connection, source: str, points: list[WeeklyPoint], fetched_at: datetime) -> None:
    """Replace stored weeks that appear in ``points``; older weeks are kept as history."""
    weeks = sorted({p.week for p in points})
    with conn:
        conn.executemany("DELETE FROM weekly WHERE source = ? AND week = ?", [(source, w) for w in weeks])
        conn.executemany(
            "INSERT INTO weekly VALUES (?,?,?,?,?)",
            [(source, p.week, p.series, p.tokens, _iso(fetched_at)) for p in points],
        )


def save_daily(conn: sqlite3.Connection, rows: list[DailyModelUsage], fetched_at: datetime) -> None:
    """Replace stored days that appear in ``rows``; older days are kept as history."""
    if not rows:
        return
    dates = sorted({r.date for r in rows})
    ts = _iso(fetched_at)
    with conn:
        conn.executemany("DELETE FROM daily_models WHERE date = ?", [(d,) for d in dates])
        conn.executemany(
            "INSERT INTO daily_models VALUES (?,?,?,?)",
            [(r.date, r.model, r.tokens, ts) for r in rows],
        )


def latest_daily_date(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT MAX(date) FROM daily_models").fetchone()
    return row[0] if row and row[0] else None
