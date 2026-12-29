from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_US_TZ = ZoneInfo("America/New_York")
_HK_TZ = ZoneInfo("Asia/Hong_Kong")
_DEFAULT_CALENDAR_PATH = Path(__file__).with_name("macro_calendar_us_2026_2027.json")


@lru_cache(maxsize=8)
def _load_validated_macro_calendar(resolved_path: str, mtime_ns: int, size: int) -> dict[str, Any]:
    del mtime_ns, size
    payload = json.loads(Path(resolved_path).read_text(encoding="utf-8"))
    if payload.get("schema_version") != "macro_scheduled_calendar.v1":
        raise ValueError("macro_calendar_schema_invalid")
    start, end = (date.fromisoformat(payload[key]) for key in ("coverage_start", "coverage_end"))
    if start > end or not payload.get("dataset_version") or not isinstance(payload.get("events"), list):
        raise ValueError("macro_calendar_coverage_invalid")
    ids: set[str] = set()
    previous = None
    for row in payload["events"]:
        if row["event_code"] not in {"fomc_rate_decision", "us_cpi", "us_nfp", "us_pce"}:
            raise ValueError("macro_calendar_event_invalid")
        instant = datetime.fromisoformat(row["scheduled_at_utc"].replace("Z", "+00:00"))
        event_date = date.fromisoformat(row["event_market_date"])
        pre_date = date.fromisoformat(row["pre_t1_market_date"])
        if (instant.tzinfo is None or instant.utcoffset().total_seconds() != 0
                or instant.astimezone(_US_TZ).date() != event_date
                or not start <= pre_date < event_date <= end
                or row["event_timezone"] != "America/New_York"
                or not isinstance(row["has_sep"], bool)
                or not row["title_cn"] or not row["severity"]
                or row["event_id"] in ids or (previous and instant < previous)):
            raise ValueError("macro_calendar_dates_invalid")
        if row["event_code"] == "fomc_rate_decision":
            if date.fromisoformat(row["hk_pre_market_date"]) >= instant.astimezone(_HK_TZ).date():
                raise ValueError("macro_calendar_hk_date_invalid")
        ids.add(row["event_id"])
        previous = instant
    return payload


def load_macro_calendar(path: Path | None = None) -> dict[str, Any]:
    target = (path or _DEFAULT_CALENDAR_PATH).resolve()
    stat_result = target.stat()
    cached = _load_validated_macro_calendar(str(target), stat_result.st_mtime_ns, stat_result.st_size)
    return deepcopy(cached)
