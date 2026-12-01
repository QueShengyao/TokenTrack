"""Fetch the latest OpenRouter usage stats and store them in SQLite.

Usage:
    python -m collector.collect                 # fetch live hourly, weekly, and incremental daily data
    python -m collector.collect --backfill      # backfill official daily history from 2025-01-01
    python -m collector.collect --daily-only --backfill
    python -m collector.collect --skip-weekly   # skip weekly endpoints
    python -m collector.collect --day-file f.json --open-closed-file g.json ...  # offline / tests
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import db, sources


def _load(path: str) -> object:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=str(db.DEFAULT_DB))
    ap.add_argument("--skip-weekly", action="store_true", help="don't refresh the weekly history")
    ap.add_argument("--skip-daily", action="store_true", help="don't refresh daily Data API history")
    ap.add_argument("--daily-only", action="store_true", help="only fetch daily Data API data")
    ap.add_argument("--backfill", action="store_true", help="backfill daily history from 2025-01-01")
    ap.add_argument("--daily-from", help="override daily start date (YYYY-MM-DD)")
    ap.add_argument("--daily-to", help="override daily end date (YYYY-MM-DD)")
    ap.add_argument("--day-file", help="read models?view=day JSON from a file instead of the network")
    ap.add_argument("--open-closed-file")
    ap.add_argument("--top-models-file")
    ap.add_argument("--daily-file", help="read rankings-daily JSON from a file instead of the network")
    args = ap.parse_args(argv)

    now = datetime.now(timezone.utc)
    conn = db.connect(args.db)
    errors = 0

    try:
        if not args.daily_only:
            snap = (sources.parse_day_snapshot(_load(args.day_file)) if args.day_file
                    else sources.fetch_day_snapshot())
            db.save_snapshot(conn, snap, now)
            print(f"[24h] window_end={snap.window_end:%Y-%m-%d %H:00}Z "
                  f"total={snap.total_tokens / 1e12:.2f}T tokens, models={len(snap.models)}")

            if not args.skip_weekly:
                jobs = [
                    ("open-closed", args.open_closed_file, sources.fetch_weekly_open_closed),
                    ("top-models", args.top_models_file, sources.fetch_weekly_top_models),
                ]
                for name, file, fetch in jobs:
                    try:
                        pts = (sources.parse_xy_series(_load(file), name) if file else fetch())
                        db.save_weekly(conn, name, pts, now)
                        print(f"[weekly] {name}: {len({p.week for p in pts})} weeks")
                    except sources.SourceError as err:
                        # Weekly history is a nice-to-have; don't lose the hourly snapshot over it.
                        print(f"[weekly] {name} failed: {err}", file=sys.stderr)
                        errors += 1

        if not args.skip_daily:
            if args.daily_file:
                rows = sources.parse_daily_rankings(_load(args.daily_file))
                db.save_daily(conn, rows, now)
                print(f"[daily] file: {len({r.date for r in rows})} days, {len(rows)} rows")
            else:
                api_key = sources.get_api_key()
                if not api_key:
                    if args.backfill or args.daily_only:
                        print("[daily] error: OPENROUTER_API_KEY is not set in environment or .env",
                              file=sys.stderr)
                        return 1
                    print("[daily] skipped (OPENROUTER_API_KEY not set)")
                else:
                    end_d = (date.fromisoformat(args.daily_to) if args.daily_to
                             else (now - timedelta(days=1)).date())
                    if args.daily_from:
                        start_d = date.fromisoformat(args.daily_from)
                    elif args.backfill:
                        start_d = sources.DAILY_EARLIEST
                    elif latest := db.latest_daily_date(conn):
                        start_d = max(sources.DAILY_EARLIEST, date.fromisoformat(latest) - timedelta(days=2))
                    else:
                        start_d = max(sources.DAILY_EARLIEST, end_d - timedelta(days=30))

                    try:
                        rows = sources.fetch_daily_rankings(start_d, end_d, api_key=api_key)
                        db.save_daily(conn, rows, now)
                        n_days = len({r.date for r in rows})
                        print(f"[daily] {start_d}..{end_d}: {n_days} days, {len(rows)} rows")
                    except sources.SourceError as err:
                        print(f"[daily] failed: {err}", file=sys.stderr)
                        errors += 1
    finally:
        conn.close()

    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
