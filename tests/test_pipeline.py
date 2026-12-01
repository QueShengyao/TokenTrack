import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from collector import db, export, sources


def day_payload(hour: str, models: dict[str, tuple[int, int]]) -> dict:
    """Build a fake models?view=day response. ``models``: slug -> (prompt, completion)."""
    return {"data": [
        {"date": hour, "model_permaslug": slug, "variant": "standard",
         "total_prompt_tokens": p, "total_completion_tokens": c, "count": 10}
        for slug, (p, c) in models.items()
    ]}


class ParseTests(unittest.TestCase):
    def test_variants_are_merged_and_latest_hour_is_window_end(self):
        payload = day_payload("2026-12-01 01:00:00", {"a/x-20260101": (100, 10)})
        payload["data"].append({"date": "2026-11-30 05:00:00", "model_permaslug": "a/x-20260101",
                                "variant": "free", "total_prompt_tokens": 5,
                                "total_completion_tokens": 5, "count": 1})
        snap = sources.parse_day_snapshot(payload)
        self.assertEqual(snap.window_end, datetime(2026, 12, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(len(snap.models), 1)
        self.assertEqual(snap.total_tokens, 120)
        self.assertEqual(snap.models[0].requests, 11)

    def test_bad_shape_raises(self):
        with self.assertRaises(sources.SourceError):
            sources.parse_day_snapshot({"data": []})
        with self.assertRaises(sources.SourceError):
            sources.parse_xy_series({"data": [{"nope": 1}]}, "x")

    def test_xy_series_handles_nested_data(self):
        pts = sources.parse_xy_series({"data": {"data": [{"x": "2026-11-23", "ys": {"m": 5, "Others": 1}}]}}, "t")
        self.assertEqual({(p.series, p.tokens) for p in pts}, {("m", 5), ("Others", 1)})

    def test_parse_daily_rankings(self):
        payload = {"data": [
            {"date": "2026-11-28", "model_permaslug": "openai/gpt-6", "total_tokens": "123456789012"},
            {"date": "2026-11-28", "model_permaslug": "other", "total_tokens": "987"},
        ]}
        rows = sources.parse_daily_rankings(payload)
        self.assertEqual([(r.date, r.model, r.tokens) for r in rows], [
            ("2026-11-28", "openai/gpt-6", 123456789012),
            ("2026-11-28", db.OTHERS, 987),
        ])
        self.assertEqual(sources.parse_daily_rankings({"data": []}), [])
        with self.assertRaises(sources.SourceError):
            sources.parse_daily_rankings({"data": "bad"})
        with self.assertRaises(sources.SourceError):
            sources.parse_daily_rankings({"data": [{"date": "2026-11-28"}]})

    def test_get_api_key_env_and_dotenv(self):
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text('# comment\nOPENROUTER_API_KEY="sk-from-file"\n', encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(sources.get_api_key(env_file), "sk-from-file")
            with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "sk-from-env"}, clear=True):
                self.assertEqual(sources.get_api_key(env_file), "sk-from-env")


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "t.db")
        self.now = datetime.now(timezone.utc)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _save(self, hour: datetime, models):
        snap = sources.parse_day_snapshot(day_payload(hour.strftime("%Y-%m-%d %H:%M:%S"), models))
        db.save_snapshot(self.conn, snap, self.now)

    def test_hourly_gaps_daily_completeness_and_others(self):
        t0 = datetime(2026, 11, 30, 22, tzinfo=timezone.utc)
        many = {f"p/m{i}": (1000 - i, 0) for i in range(db.TOP_N_MODELS + 5)}
        self._save(t0, many)                               # 22:00
        self._save(t0 + timedelta(hours=1), many)          # 23:00 -> completes 11-30
        self._save(t0 + timedelta(hours=3), many)          # 01:00, 00:00 missing

        out = export.build(self.conn)
        self.assertEqual([p["total"] is None for p in out["hourly"]], [False, False, True, False])
        self.assertEqual([(d["date"], d["complete"]) for d in out["daily"]],
                         [("2026-11-30", True), ("2026-12-01", False)])
        # top-N + others row, and stored per-model rows add up to the snapshot total
        rows = self.conn.execute("SELECT COUNT(*), SUM(prompt_tokens) FROM snapshot_models "
                                 "WHERE window_end = '2026-12-01T01:00:00Z'").fetchone()
        self.assertEqual(rows[0], db.TOP_N_MODELS + 1)
        self.assertEqual(rows[1], out["latest"]["total"])
        self.assertEqual(out["latest"]["change_24h_pct"], None)
        # stacked hourly model series sum back to the total at every collected hour
        hm = out["hourly_models"]
        for i, t in enumerate(hm["t"]):
            vals = [s[i] for s in hm["series"].values()]
            total = next(p["total"] for p in out["hourly"] if p["t"] == t)
            self.assertEqual(None if total is None else sum(vals), total)

    def test_resaving_same_hour_replaces(self):
        t0 = datetime(2026, 11, 30, 10, tzinfo=timezone.utc)
        self._save(t0, {"a/b": (1, 1)})
        self._save(t0, {"a/b": (5, 5)})
        rows = [tuple(r) for r in self.conn.execute("SELECT total_tokens FROM snapshots")]
        self.assertEqual(rows, [(10,)])

    def test_labels_disambiguate_versions(self):
        labels = export.model_labels({"d/v4-20260910", "d/v4-20261017", "x/y-20260101:free", db.OTHERS})
        self.assertEqual(labels["d/v4-20260910"], "d/v4 (2026-09-10)")
        self.assertEqual(labels["x/y-20260101:free"], "x/y:free")
        self.assertEqual(labels[db.OTHERS], "其他")

    def test_save_daily_idempotent_and_export_providers(self):
        r1 = [
            sources.DailyModelUsage("2026-11-29", "openai/gpt-6", 500),
            sources.DailyModelUsage("2026-11-29", "anthropic/claude-5", 300),
            sources.DailyModelUsage("2026-11-29", db.OTHERS, 200),
        ]
        db.save_daily(self.conn, r1, self.now)
        # Re-saving same date replaces old rows cleanly
        r2 = [
            sources.DailyModelUsage("2026-11-29", "openai/gpt-6", 600),
            sources.DailyModelUsage("2026-11-29", "anthropic/claude-5", 300),
            sources.DailyModelUsage("2026-11-29", db.OTHERS, 100),
            sources.DailyModelUsage("2026-11-30", "meta-llama/llama-4", 800),
            sources.DailyModelUsage("2026-11-30", db.OTHERS, 200),
        ]
        db.save_daily(self.conn, r2, self.now)
        self.assertEqual(db.latest_daily_date(self.conn), "2026-11-30")

        # Add an in-progress snapshot for 2026-12-01 and an overlapping snapshot for 2026-11-30
        self._save(datetime(2026, 11, 30, 23, tzinfo=timezone.utc), {"openai/gpt-6": (900, 0)})
        self._save(datetime(2026, 12, 1, 1, tzinfo=timezone.utc), {"openai/gpt-6": (400, 50)})

        out = export.build(self.conn)
        self.assertEqual([(d["date"], d["source"], d["total"], d["complete"]) for d in out["daily"]], [
            ("2026-11-29", "official", 1000, True),
            ("2026-11-30", "official", 1000, True),
            ("2026-12-01", "snapshot", 450, False),
        ])
        dp = out["daily_providers"]
        self.assertEqual(dp["dates"], ["2026-11-29", "2026-11-30"])
        for i in range(len(dp["dates"])):
            self.assertEqual(sum(vals[i] for vals in dp["series"].values()), 1000)
        self.assertEqual(out["provider_labels"]["meta"], "Meta")
        self.assertEqual(out["provider_labels"][db.OTHERS], "其他")


if __name__ == "__main__":
    unittest.main()
