from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Mapping
from zoneinfo import ZoneInfo

REPORTING_TIMEZONE = "Asia/Shanghai"
_PERIOD_KINDS = frozenset({"mtd", "ytd", "month", "year"})


def _parse_date(value: Any, *, field_name: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value or "").strip()
    if not raw:
        raise ValueError(f"{field_name} is required")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(f"{field_name} must be YYYY-MM-DD") from exc


def _parse_month(value: Any) -> tuple[int, int]:
    raw = str(value or "").strip()
    if len(raw) != 7 or raw[4] != "-":
        raise ValueError("month must be YYYY-MM")
    try:
        parsed = date.fromisoformat(f"{raw}-01")
    except ValueError as exc:
        raise ValueError("month must be YYYY-MM") from exc
    return parsed.year, parsed.month


def _parse_year(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("year must be four digits")
    raw = str(value or "").strip()
    if len(raw) != 4 or not raw.isdigit():
        raise ValueError("year must be four digits")
    return int(raw)


def _local_midnight_ms(value: date, tz: ZoneInfo) -> int:
    return int(datetime.combine(value, time.min, tzinfo=tz).timestamp() * 1000)


def _next_month_start(year: int, month: int) -> date:
    return date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)


@dataclass(frozen=True)
class PeriodRequest:
    period: str = "mtd"
    as_of_date: date | str | None = None
    month: str | None = None
    year: int | str | None = None
    start_date: date | str | None = None
    end_date: date | str | None = None

    def validate(self) -> "PeriodRequest":
        period = str(self.period or "mtd").strip().lower()
        if period not in _PERIOD_KINDS:
            raise ValueError("period must be one of: month, mtd, year, ytd")
        relevant = {
            "mtd": {"as_of_date"},
            "ytd": {"as_of_date"},
            "month": {"month"},
            "year": {"year"},
        }[period]
        values = {
            "as_of_date": self.as_of_date,
            "month": self.month,
            "year": self.year,
            "start_date": self.start_date,
            "end_date": self.end_date,
        }
        extras = sorted(
            field
            for field, value in values.items()
            if field not in relevant and value not in (None, "")
        )
        if extras:
            raise ValueError(f"period={period} does not accept: {', '.join(extras)}")
        return self

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "PeriodRequest":
        request = cls(
            period=str(payload.get("period") or "mtd").strip().lower(),
            as_of_date=payload.get("as_of_date"),
            month=payload.get("month"),
            year=payload.get("year"),
            start_date=payload.get("start_date"),
            end_date=payload.get("end_date"),
        )
        return request.validate()


@dataclass(frozen=True)
class PeriodWindow:
    kind: str
    reporting_timezone: str
    requested_start_date: str
    requested_end_date: str
    effective_start_at_ms: int
    effective_end_exclusive_at_ms: int
    valuation_open_at_ms: int
    valuation_end_at_ms: int
    status: str
    # A request for today and a rolling request can have identical timestamps.
    # Keep that distinction internally without changing the legacy wire format.
    explicit_end: bool = False

    @property
    def is_current(self) -> bool:
        return self.status == "partial_current"

    def contains(self, timestamp_ms: int) -> bool:
        value = int(timestamp_ms)
        return self.effective_start_at_ms <= value < self.effective_end_exclusive_at_ms

    @property
    def statistic_days(self) -> Decimal:
        return Decimal(self.effective_end_exclusive_at_ms - self.effective_start_at_ms) / Decimal(86_400_000)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "reporting_timezone": self.reporting_timezone,
            "requested_start_date": self.requested_start_date,
            "requested_end_date": self.requested_end_date,
            "effective_start_at_ms": self.effective_start_at_ms,
            "effective_end_exclusive_at_ms": self.effective_end_exclusive_at_ms,
            "valuation_open_at_ms": self.valuation_open_at_ms,
            "valuation_end_at_ms": self.valuation_end_at_ms,
            "status": self.status,
        }


def normalize_performance_period(
    request: PeriodRequest | Mapping[str, Any],
    *,
    report_now_ms: int | None = None,
    cutoff_ms_override: int | None = None,
) -> PeriodWindow:
    if not isinstance(request, PeriodRequest):
        request = PeriodRequest.from_mapping(request)
    request.validate()

    kind = str(request.period or "mtd").strip().lower()
    if kind not in _PERIOD_KINDS:
        raise ValueError("period must be one of: month, mtd, year, ytd")

    tz = ZoneInfo(REPORTING_TIMEZONE)
    effective_now_ms = int(
        report_now_ms
        if report_now_ms is not None
        else datetime.now(tz).timestamp() * 1000
    )
    now_local = datetime.fromtimestamp(effective_now_ms / 1000, tz=tz)
    today = now_local.date()

    if kind in {"mtd", "ytd"}:
        end_date = (
            _parse_date(request.as_of_date, field_name="as_of_date")
            if request.as_of_date
            else today
        )
        if end_date > today:
            raise ValueError("as_of_date cannot be in the future")
        start_date = date(end_date.year, end_date.month if kind == "mtd" else 1, 1)
    elif kind == "month":
        year, month = _parse_month(request.month)
        start_date = date(year, month, 1)
        current_month = date(today.year, today.month, 1)
        if start_date > current_month:
            raise ValueError("month cannot be in the future")
        end_date = today if start_date == current_month else _next_month_start(year, month) - timedelta(days=1)
    else:
        year = _parse_year(request.year)
        if year > today.year:
            raise ValueError("year cannot be in the future")
        start_date = date(year, 1, 1)
        end_date = today if year == today.year else date(year, 12, 31)

    start_at_ms = _local_midnight_ms(start_date, tz)
    current_ending = end_date == today
    natural_end_exclusive_ms = (
        effective_now_ms + 1 if current_ending else _local_midnight_ms(end_date + timedelta(days=1), tz)
    )
    status = "partial_current" if current_ending else "complete_past"

    if cutoff_ms_override is not None:
        cutoff_ms = int(cutoff_ms_override)
        if cutoff_ms > effective_now_ms:
            raise ValueError("cutoff_ms_override cannot be in the future")
        if cutoff_ms < start_at_ms or cutoff_ms >= natural_end_exclusive_ms:
            raise ValueError("cutoff_ms_override must fall inside the normalized period")
        end_exclusive_ms = cutoff_ms + 1
        status = "partial_cutoff"
    else:
        end_exclusive_ms = natural_end_exclusive_ms

    if end_exclusive_ms <= start_at_ms:
        raise ValueError("normalized period must have positive duration")

    return PeriodWindow(
        kind=kind,
        reporting_timezone=REPORTING_TIMEZONE,
        requested_start_date=start_date.isoformat(),
        requested_end_date=end_date.isoformat(),
        effective_start_at_ms=start_at_ms,
        effective_end_exclusive_at_ms=end_exclusive_ms,
        valuation_open_at_ms=start_at_ms - 1,
        valuation_end_at_ms=end_exclusive_ms - 1,
        status=status,
        explicit_end=bool(request.as_of_date) or kind in {"month", "year"} or cutoff_ms_override is not None,
    )


class OpeningCohortObservationRangeError(ValueError):
    def __init__(
        self,
        reason_code: str,
        message: str,
        *,
        hint: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        self.reason_code = reason_code
        self.hint = hint
        self.details = dict(details or {})
        super().__init__(message)


@dataclass(frozen=True)
class OpeningCohortRequest:
    opening_start: date | str | None = None
    opening_end: date | str | None = None
    observation_date: date | str | None = None
    period: str | None = None
    month: str | None = None
    year: int | str | None = None

    def validate(self) -> "OpeningCohortRequest":
        has_explicit = any(
            value not in (None, "") for value in (self.opening_start, self.opening_end)
        )
        has_shortcut = any(
            value not in (None, "") for value in (self.period, self.month, self.year)
        )
        if has_explicit and has_shortcut:
            raise ValueError(
                "opening_start/opening_end are mutually exclusive with shortcut period/month/year"
            )
        if has_explicit:
            if self.opening_start in (None, "") or self.opening_end in (None, ""):
                raise ValueError("opening_start and opening_end must both be provided")
            return self
        period = str(self.period or "mtd").strip().lower()
        if period not in _PERIOD_KINDS:
            raise ValueError("period must be one of: month, mtd, year, ytd")
        relevant = {
            "mtd": set(),
            "ytd": set(),
            "month": {"month"},
            "year": {"year"},
        }[period]
        extras = sorted(
            field
            for field, value in (("month", self.month), ("year", self.year))
            if field not in relevant and value not in (None, "")
        )
        if extras:
            raise ValueError(f"period={period} does not accept: {', '.join(extras)}")
        if period == "month" and self.month in (None, ""):
            raise ValueError("month is required when period=month")
        if period == "year" and self.year in (None, ""):
            raise ValueError("year is required when period=year")
        return self

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "OpeningCohortRequest":
        request = cls(
            opening_start=payload.get("opening_start"),
            opening_end=payload.get("opening_end"),
            observation_date=payload.get("observation_date"),
            period=payload.get("period"),
            month=payload.get("month"),
            year=payload.get("year"),
        )
        return request.validate()


@dataclass(frozen=True)
class OpeningCohortOpeningRange:
    selector_kind: str
    opening_start: str
    opening_end: str
    opening_start_ms: int
    opening_end_exclusive_ms: int
    operating_date: str
    report_now_ms: int
    explicit_observation_date: str | None = None


@dataclass(frozen=True)
class OpeningCohortWindow:
    selector_kind: str
    reporting_timezone: str
    opening_start: str
    opening_end: str
    opening_start_ms: int
    opening_end_exclusive_ms: int
    observation_date: str
    observation_end_exclusive_ms: int
    observation_date_source: str
    freshness_status: str

    def contains_opening(self, timestamp_ms: int) -> bool:
        value = int(timestamp_ms)
        return self.opening_start_ms <= value < self.opening_end_exclusive_ms

    def contains_observation(self, timestamp_ms: int) -> bool:
        return int(timestamp_ms) < self.observation_end_exclusive_ms


def normalize_opening_cohort_opening_range(
    request: OpeningCohortRequest | Mapping[str, Any],
    *,
    report_now_ms: int | None = None,
) -> OpeningCohortOpeningRange:
    if not isinstance(request, OpeningCohortRequest):
        request = OpeningCohortRequest.from_mapping(request)
    request.validate()

    tz = ZoneInfo(REPORTING_TIMEZONE)
    effective_now_ms = int(
        report_now_ms
        if report_now_ms is not None
        else datetime.now(tz).timestamp() * 1000
    )
    today = datetime.fromtimestamp(effective_now_ms / 1000, tz=tz).date()

    if request.opening_start not in (None, ""):
        start_date = _parse_date(request.opening_start, field_name="opening_start")
        end_date = _parse_date(request.opening_end, field_name="opening_end")
        if start_date > end_date:
            raise ValueError("opening_start cannot be after opening_end")
        if start_date > today or end_date > today:
            raise ValueError("opening_start and opening_end cannot be in the future")
        selector_kind = "explicit"
    else:
        kind = str(request.period or "mtd").strip().lower()
        if kind == "mtd":
            start_date = date(today.year, today.month, 1)
            end_date = today
        elif kind == "ytd":
            start_date = date(today.year, 1, 1)
            end_date = today
        elif kind == "month":
            year, month = _parse_month(request.month)
            start_date = date(year, month, 1)
            current_month = date(today.year, today.month, 1)
            if start_date > current_month:
                raise ValueError("month cannot be in the future")
            end_date = (
                today
                if start_date == current_month
                else _next_month_start(year, month) - timedelta(days=1)
            )
        else:
            year = _parse_year(request.year)
            if year > today.year:
                raise ValueError("year cannot be in the future")
            start_date = date(year, 1, 1)
            end_date = today if year == today.year else date(year, 12, 31)
        selector_kind = kind

    explicit_obs: str | None = None
    if request.observation_date not in (None, ""):
        obs_date = _parse_date(request.observation_date, field_name="observation_date")
        if obs_date > today:
            raise ValueError("observation_date cannot be in the future")
        if end_date > obs_date:
            raise ValueError("opening_end cannot be after observation_date")
        explicit_obs = obs_date.isoformat()

    start_ms = _local_midnight_ms(start_date, tz)
    end_exclusive_ms = (
        effective_now_ms + 1
        if end_date == today
        else _local_midnight_ms(end_date + timedelta(days=1), tz)
    )
    if end_exclusive_ms <= start_ms:
        raise ValueError("normalized opening range must have positive duration")

    return OpeningCohortOpeningRange(
        selector_kind=selector_kind,
        opening_start=start_date.isoformat(),
        opening_end=end_date.isoformat(),
        opening_start_ms=start_ms,
        opening_end_exclusive_ms=end_exclusive_ms,
        operating_date=today.isoformat(),
        report_now_ms=effective_now_ms,
        explicit_observation_date=explicit_obs,
    )


def resolve_opening_cohort_observation_window(
    opening_range: OpeningCohortOpeningRange,
    *,
    latest_ledger_event_date: str | None = None,
) -> OpeningCohortWindow:
    tz = ZoneInfo(REPORTING_TIMEZONE)
    operating_date = date.fromisoformat(opening_range.operating_date)
    opening_end = date.fromisoformat(opening_range.opening_end)

    if opening_range.explicit_observation_date is not None:
        obs_date = date.fromisoformat(opening_range.explicit_observation_date)
        source = "explicit"
    else:
        if not latest_ledger_event_date:
            raise OpeningCohortObservationRangeError(
                "default_observation_date_unavailable",
                "Ledger has no in-scope events to determine default observation_date.",
                hint="Pass an explicit observation_date (YYYY-MM-DD, on or after opening_end) to query an empty cohort.",
                details={
                    "reason_codes": ["default_observation_date_unavailable"],
                    "opening_start": opening_range.opening_start,
                    "opening_end": opening_range.opening_end,
                    "latest_ledger_event_date": None,
                },
            )
        obs_date = _parse_date(latest_ledger_event_date, field_name="latest_ledger_event_date")
        if obs_date > operating_date:
            obs_date = operating_date
        if opening_end > obs_date:
            raise OpeningCohortObservationRangeError(
                "opening_end_after_default_observation_date",
                (
                    f"opening_end ({opening_range.opening_end}) exceeds default latest available "
                    f"ledger event date ({obs_date.isoformat()})."
                ),
                hint=(
                    f"Narrow opening_end to <= {obs_date.isoformat()}, or pass an explicit "
                    f"observation_date >= {opening_range.opening_end}."
                ),
                details={
                    "reason_codes": ["opening_end_after_default_observation_date"],
                    "opening_start": opening_range.opening_start,
                    "opening_end": opening_range.opening_end,
                    "latest_ledger_event_date": obs_date.isoformat(),
                },
            )
        source = "default_latest_ledger_event_date"

    is_current = obs_date == operating_date
    obs_end_exclusive_ms = (
        opening_range.report_now_ms + 1
        if is_current
        else _local_midnight_ms(obs_date + timedelta(days=1), tz)
    )
    opening_end_exclusive_ms = min(opening_range.opening_end_exclusive_ms, obs_end_exclusive_ms)
    return OpeningCohortWindow(
        selector_kind=opening_range.selector_kind,
        reporting_timezone=REPORTING_TIMEZONE,
        opening_start=opening_range.opening_start,
        opening_end=opening_range.opening_end,
        opening_start_ms=opening_range.opening_start_ms,
        opening_end_exclusive_ms=opening_end_exclusive_ms,
        observation_date=obs_date.isoformat(),
        observation_end_exclusive_ms=obs_end_exclusive_ms,
        observation_date_source=source,
        freshness_status="current" if is_current else "historical",
    )


__all__ = [
    "OpeningCohortObservationRangeError",
    "OpeningCohortOpeningRange",
    "OpeningCohortRequest",
    "OpeningCohortWindow",
    "PeriodRequest",
    "PeriodWindow",
    "REPORTING_TIMEZONE",
    "normalize_opening_cohort_opening_range",
    "normalize_performance_period",
    "resolve_opening_cohort_observation_window",
]
