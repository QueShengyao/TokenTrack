"""Export the SQLite data into a single JSON file consumed by the static dashboard.

Usage:
    python -m collector.export [--db data/tokentrack.db] [--out site/data/dashboard.json]
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import db

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "site" / "data" / "dashboard.json"

HOURLY_MODEL_DAYS = 30      # stacked per-model hourly chart covers this many days
HOURLY_MODEL_SERIES = 8     # number of individual models in that chart
WEEKLY_MODEL_WEEKS = 12     # models that were top-9 in any of the last N weeks get their own series

ISO = "%Y-%m-%dT%H:%M:%SZ"
DATE_SUFFIX = re.compile(r"-(20\d{6})(?=$|:)")
DAILY_PROVIDER_TOP = 7
DAILY_PROVIDER_RECENT_DAYS = 60

PROVIDER_NAMES = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "google": "Google",
    "deepseek": "DeepSeek",
    "meta": "Meta",
    "x-ai": "xAI",
    "tencent": "Tencent",
    "z-ai": "Z.ai",
    "qwen": "Qwen",
    "mistralai": "Mistral",
    "minimax": "MiniMax",
    "moonshotai": "Moonshot",
    "nvidia": "NVIDIA",
    "baidu": "Baidu",
    "xiaomi": "Xiaomi",
    db.OTHERS: "其他",
}


def _provider(slug: str) -> str:
    if slug == db.OTHERS or "/" not in slug:
        return db.OTHERS
    p = slug.split("/", 1)[0]
    return "meta" if p == "meta-llama" else p


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, ISO).replace(tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime(ISO)


def model_labels(slugs: set[str]) -> dict[str, str]:
    """Readable labels: drop the '-YYYYMMDD' version suffix unless two slugs would collide."""
    base = {s: DATE_SUFFIX.sub("", s) for s in slugs}
    counts = defaultdict(int)
    for b in base.values():
        counts[b] += 1
    out = {}
    for s, b in base.items():
        if s == db.OTHERS or s == "Others":
            out[s] = "其他"
        elif counts[b] > 1 and (m := DATE_SUFFIX.search(s)):
            d = m.group(1)
            out[s] = f"{b} ({d[:4]}-{d[4:6]}-{d[6:]})"
        else:
            out[s] = b
    return out


def _pct(cur: int | None, prev: int | None) -> float | None:
    if not cur or not prev:
        return None
    return round((cur - prev) / prev * 100, 2)


def build(conn: sqlite3.Connection) -> dict:
    snaps = [dict(r) for r in conn.execute("SELECT * FROM snapshots ORDER BY window_end")]
    by_time = {s["window_end"]: s for s in snaps}
    model_rows = defaultdict(dict)  # window_end -> model -> tokens
    model_detail = defaultdict(dict)
    for r in conn.execute("SELECT * FROM snapshot_models"):
        tok = r["prompt_tokens"] + r["completion_tokens"]
        model_rows[r["window_end"]][r["model"]] = tok
        model_detail[r["window_end"]][r["model"]] = dict(r)

    out: dict = {
        "generated_at": _iso(datetime.now(timezone.utc)),
        "source": "OpenRouter Rankings & Data API (https://openrouter.ai/rankings)",
        "latest": None, "hourly": [], "hourly_models": None,
        "daily": [], "daily_providers": None, "provider_labels": {},
        "top_models": [], "weekly": [], "weekly_models": None, "labels": {},
    }
    all_slugs: set[str] = set()

    # ---- hourly series: trailing-24h total, one point per hour (null = missed collection)
    if snaps:
        start, end = _parse(snaps[0]["window_end"]), _parse(snaps[-1]["window_end"])
        t = start
        while t <= end:
            s = by_time.get(_iso(t))
            out["hourly"].append({
                "t": _iso(t),
                "total": s and s["total_tokens"],
                "prompt": s and s["prompt_tokens"],
                "completion": s and s["completion_tokens"],
                "reasoning": s and s["reasoning_tokens"],
                "requests": s and s["requests"],
            })
            t += timedelta(hours=1)

        last = snaps[-1]
        lt = _parse(last["window_end"])
        prev = lambda h: by_time.get(_iso(lt - timedelta(hours=h)), {}).get("total_tokens")  # noqa: E731
        out["latest"] = {
            "window_end": last["window_end"],
            "fetched_at": last["fetched_at"],
            "total": last["total_tokens"],
            "prompt": last["prompt_tokens"],
            "completion": last["completion_tokens"],
            "reasoning": last["reasoning_tokens"],
            "cached": last["cached_tokens"],
            "requests": last["requests"],
            "model_count": last["model_count"],
            "change_1h_pct": _pct(last["total_tokens"], prev(1)),
            "change_24h_pct": _pct(last["total_tokens"], prev(24)),
            "change_7d_pct": _pct(last["total_tokens"], prev(24 * 7)),
            "snapshot_count": len(snaps),
        }

        # ---- top models in the latest window
        latest_models = model_detail[last["window_end"]]
        prev_models = model_rows.get(_iso(lt - timedelta(hours=24)), {})
        ranked = sorted(latest_models.values(),
                        key=lambda r: (r["model"] == db.OTHERS, -(r["prompt_tokens"] + r["completion_tokens"])))
        for r in ranked:
            tok = r["prompt_tokens"] + r["completion_tokens"]
            out["top_models"].append({
                "model": r["model"], "total": tok,
                "prompt": r["prompt_tokens"], "completion": r["completion_tokens"],
                "requests": r["requests"],
                "share_pct": round(tok / last["total_tokens"] * 100, 2) if last["total_tokens"] else None,
                "change_24h_pct": _pct(tok, prev_models.get(r["model"])),
            })
            all_slugs.add(r["model"])

        # ---- stacked per-model hourly series for the last N days
        cutoff = lt - timedelta(days=HOURLY_MODEL_DAYS)
        window = [p for p in out["hourly"] if _parse(p["t"]) > cutoff]
        sums = defaultdict(int)
        for p in window:
            for m, tok in model_rows.get(p["t"], {}).items():
                if m != db.OTHERS:
                    sums[m] += tok
        chosen = [m for m, _ in sorted(sums.items(), key=lambda kv: -kv[1])[:HOURLY_MODEL_SERIES]]
        series = {m: [] for m in chosen}
        series[db.OTHERS] = []
        for p in window:
            row = model_rows.get(p["t"])
            for m in chosen:
                series[m].append(None if row is None else row.get(m, 0))
            series[db.OTHERS].append(
                None if row is None else p["total"] - sum(row.get(m, 0) for m in chosen))
        out["hourly_models"] = {"t": [p["t"] for p in window], "series": series}
        all_slugs.update(series)

        # ---- daily snapshots index (for requests & in-progress today)
        last_of_day: dict[str, dict] = {}
        for s in snaps:
            last_of_day[s["window_end"][:10]] = s
    else:
        last_of_day = {}

    # ---- daily history from official rankings-daily + snapshot-only days
    daily_by_date: dict[str, dict[str, int]] = defaultdict(dict)
    for r in conn.execute("SELECT date, model, tokens FROM daily_models"):
        daily_by_date[r["date"]][r["model"]] = r["tokens"]

    daily_entries: list[dict] = []
    for day in sorted(daily_by_date):
        total = sum(daily_by_date[day].values())
        s = last_of_day.get(day)
        daily_entries.append({
            "date": day,
            "total": total,
            "requests": s["requests"] if s else None,
            "complete": True,
            "source": "official",
            "window_end": s["window_end"] if s else None,
        })
    for day, s in sorted(last_of_day.items()):
        if day not in daily_by_date:
            daily_entries.append({
                "date": day,
                "total": s["total_tokens"],
                "requests": s["requests"],
                "complete": s["window_end"].endswith("T23:00:00Z"),
                "source": "snapshot",
                "window_end": s["window_end"],
            })
    daily_entries.sort(key=lambda d: d["date"])
    out["daily"] = daily_entries

    if daily_by_date:
        all_dates = sorted(daily_by_date)
        prov_by_date: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        all_time_totals: dict[str, int] = defaultdict(int)
        recent_totals: dict[str, int] = defaultdict(int)
        recent_set = set(all_dates[-DAILY_PROVIDER_RECENT_DAYS:])
        for day in all_dates:
            for slug, tok in daily_by_date[day].items():
                prov = _provider(slug)
                prov_by_date[day][prov] += tok
                if prov != db.OTHERS:
                    all_time_totals[prov] += tok
                    if day in recent_set:
                        recent_totals[prov] += tok
        top_all = [p for p, _ in sorted(all_time_totals.items(), key=lambda kv: -kv[1])[:DAILY_PROVIDER_TOP]]
        top_recent = [p for p, _ in sorted(recent_totals.items(), key=lambda kv: -kv[1])[:DAILY_PROVIDER_TOP]]
        chosen = sorted(set(top_all) | set(top_recent), key=lambda p: (-recent_totals.get(p, 0), -all_time_totals.get(p, 0), p))
        pseries: dict[str, list[int]] = {p: [] for p in chosen}
        pseries[db.OTHERS] = []
        for day in all_dates:
            day_total = sum(daily_by_date[day].values())
            row = prov_by_date[day]
            chosen_sum = 0
            for p in chosen:
                val = row.get(p, 0)
                pseries[p].append(val)
                chosen_sum += val
            pseries[db.OTHERS].append(day_total - chosen_sum)
        out["daily_providers"] = {"dates": all_dates, "series": pseries}
        out["provider_labels"] = {p: PROVIDER_NAMES.get(p, p) for p in pseries}

    # ---- weekly history (from OpenRouter's own aggregated charts)
    now = datetime.now(timezone.utc)
    weeks = defaultdict(dict)
    for r in conn.execute("SELECT week, series, tokens FROM weekly WHERE source='open-closed' ORDER BY week"):
        weeks[r["week"]][r["series"]] = r["tokens"]
    for wk, ys in sorted(weeks.items()):
        ws = datetime.strptime(wk, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        out["weekly"].append({
            "week": wk, "open": ys.get("open", 0), "closed": ys.get("closed", 0),
            "total": sum(ys.values()), "partial": ws + timedelta(days=7) > now,
        })

    tm = defaultdict(dict)
    for r in conn.execute("SELECT week, series, tokens FROM weekly WHERE source='top-models' ORDER BY week"):
        tm[r["week"]][r["series"]] = r["tokens"]
    if tm:
        wk_list = sorted(tm)
        recent = wk_list[-WEEKLY_MODEL_WEEKS:]
        keep = []
        for wk in recent:
            for s in tm[wk]:
                if s != "Others" and s not in keep:
                    keep.append(s)
        wseries = {s: [tm[wk].get(s, 0) for wk in wk_list] for s in keep}
        wseries["Others"] = [sum(tm[wk].values()) - sum(tm[wk].get(s, 0) for s in keep) for wk in wk_list]
        out["weekly_models"] = {"weeks": wk_list, "series": wseries}
        all_slugs.update(wseries)

    out["labels"] = model_labels(all_slugs)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=str(db.DEFAULT_DB))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args(argv)

    conn = db.connect(args.db)
    data = build(conn)
    conn.close()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"wrote {out} ({out.stat().st_size / 1024:.1f} KB, {len(data['hourly'])} hourly points)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
