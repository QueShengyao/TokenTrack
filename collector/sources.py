"""Fetchers for OpenRouter's public ranking statistics and official Data API.

The frontend rankings endpoints mirror what https://openrouter.ai/rankings calls
from the browser; ``rankings-daily`` uses OpenRouter's documented v1 Data API
(CC BY 4.0) with ``OPENROUTER_API_KEY``. Every parser validates the response
shape and raises ``SourceError`` if it changes.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BASE = "https://openrouter.ai/api/frontend/v1/public/stats/rankings"
DATA_API_BASE = "https://openrouter.ai/api/v1/datasets"
DAILY_EARLIEST = date(2025, 1, 1)
DAILY_MAX_SPAN_DAYS = 300
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
OTHERS_SLUG = "__others__"
USER_AGENT = "TokenTrack/0.1 (+https://github.com/; hourly public stats snapshot)"


class SourceError(RuntimeError):
    """Raised when an upstream response is missing or has an unexpected shape."""


def get_api_key(env_path: Path = ENV_FILE) -> str | None:
    """Resolve ``OPENROUTER_API_KEY`` from environment or a local ``.env`` file."""
    val = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if val:
        return val
    if env_path.is_file():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "OPENROUTER_API_KEY":
                cleaned = v.strip()
                if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
                    cleaned = cleaned[1:-1]
                return cleaned or None
    return None


def _get_json_url(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    retries: int = 3,
    timeout: float = 30.0,
) -> object:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            if err.code in (400, 401, 403, 404):
                snippet = err.read().decode("utf-8", errors="replace")[:200]
                raise SourceError(f"GET {url} returned HTTP {err.code}: {snippet}") from err
            last_err = err
            time.sleep(2 ** attempt)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
            last_err = err
            time.sleep(2 ** attempt)
    raise SourceError(f"GET {url} failed after {retries} attempts: {last_err}")


def _get_json(path: str, *, retries: int = 3, timeout: float = 30.0) -> object:
    return _get_json_url(f"{BASE}/{path}", retries=retries, timeout=timeout)


def _int(v: object) -> int:
    if isinstance(v, bool):
        return 0
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return 0
        try:
            return int(s)
        except ValueError:
            try:
                return int(float(s))
            except ValueError:
                return 0
    return 0


# --------------------------------------------------------------------------- #
# Rolling 24h usage per model (refreshed hourly upstream)
# --------------------------------------------------------------------------- #

@dataclass
class ModelUsage:
    model: str
    prompt_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    cached_tokens: int
    requests: int

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@dataclass
class DaySnapshot:
    """Token usage over the trailing 24 hours, ending at ``window_end`` (UTC hour bucket)."""

    window_end: datetime
    models: list[ModelUsage]

    @property
    def total_tokens(self) -> int:
        return sum(m.total_tokens for m in self.models)


def parse_day_snapshot(payload: object) -> DaySnapshot:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SourceError("models?view=day: expected non-empty 'data' list")

    merged: dict[str, ModelUsage] = {}
    latest: datetime | None = None
    for r in rows:
        if not isinstance(r, dict) or "model_permaslug" not in r or "date" not in r:
            raise SourceError(f"models?view=day: unexpected row shape: {str(r)[:200]}")
        ts = datetime.strptime(r["date"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        latest = ts if latest is None or ts > latest else latest
        # Variants (":free", ":thinking", ...) are merged into the base model.
        slug = r["model_permaslug"]
        m = merged.setdefault(slug, ModelUsage(slug, 0, 0, 0, 0, 0))
        m.prompt_tokens += _int(r.get("total_prompt_tokens"))
        m.completion_tokens += _int(r.get("total_completion_tokens"))
        m.reasoning_tokens += _int(r.get("total_native_tokens_reasoning"))
        m.cached_tokens += _int(r.get("total_native_tokens_cached"))
        m.requests += _int(r.get("count"))

    models = sorted(merged.values(), key=lambda m: m.total_tokens, reverse=True)
    return DaySnapshot(window_end=latest, models=models)


def fetch_day_snapshot() -> DaySnapshot:
    return parse_day_snapshot(_get_json("models?view=day"))


# --------------------------------------------------------------------------- #
# Weekly history (~1 year), used for backfill and long-range trend
# --------------------------------------------------------------------------- #

@dataclass
class WeeklyPoint:
    week: str  # ISO date of week start (UTC)
    series: str
    tokens: int


def parse_xy_series(payload: object, name: str) -> list[WeeklyPoint]:
    """Parse ``{"data": [{"x": "YYYY-MM-DD", "ys": {series: tokens}}]}``.

    ``model-rankings-chart`` nests it one level deeper (``data.data``).
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, dict):
        data = data.get("data")
    if not isinstance(data, list) or not data:
        raise SourceError(f"{name}: expected non-empty x/ys list")
    out: list[WeeklyPoint] = []
    for p in data:
        if not isinstance(p, dict) or not isinstance(p.get("ys"), dict) or "x" not in p:
            raise SourceError(f"{name}: unexpected point shape: {str(p)[:200]}")
        for series, tokens in p["ys"].items():
            out.append(WeeklyPoint(str(p["x"])[:10], series, _int(tokens)))
    return out


def fetch_weekly_open_closed() -> list[WeeklyPoint]:
    return parse_xy_series(_get_json("open-closed"), "open-closed")


def fetch_weekly_top_models() -> list[WeeklyPoint]:
    return parse_xy_series(_get_json("model-rankings-chart"), "model-rankings-chart")


# --------------------------------------------------------------------------- #
# Official daily rankings Data API (2025-01-01+, top 50 models + 'other'/day)
# --------------------------------------------------------------------------- #

@dataclass
class DailyModelUsage:
    date: str
    model: str
    tokens: int


def parse_daily_rankings(payload: object) -> list[DailyModelUsage]:
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise SourceError("rankings-daily: expected 'data' list")
    out: list[DailyModelUsage] = []
    for r in rows:
        if (
            not isinstance(r, dict)
            or "date" not in r
            or "model_permaslug" not in r
            or "total_tokens" not in r
        ):
            raise SourceError(f"rankings-daily: unexpected row shape: {str(r)[:200]}")
        slug = str(r["model_permaslug"])
        model = OTHERS_SLUG if slug.lower() == "other" else slug
        out.append(DailyModelUsage(str(r["date"])[:10], model, _int(r["total_tokens"])))
    return out


def fetch_daily_rankings(start: date, end: date, *, api_key: str) -> list[DailyModelUsage]:
    start = max(start, DAILY_EARLIEST)
    if start > end:
        return []
    out: list[DailyModelUsage] = []
    cur = start
    while cur <= end:
        chunk_end = min(end, cur + timedelta(days=DAILY_MAX_SPAN_DAYS))
        url = (
            f"{DATA_API_BASE}/rankings-daily"
            f"?start_date={cur.isoformat()}&end_date={chunk_end.isoformat()}"
        )
        payload = _get_json_url(url, headers={"Authorization": f"Bearer {api_key}"})
        out.extend(parse_daily_rankings(payload))
        cur = chunk_end + timedelta(days=1)
        if cur <= end:
            time.sleep(0.3)
    return out
