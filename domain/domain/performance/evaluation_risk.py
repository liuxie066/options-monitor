"""Separate daily populations for account risk and whole-strategy Sharpe."""
from collections import defaultdict
from decimal import Decimal
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from domain.domain.option_position_identity import normalize_broker
from domain.domain.performance.evaluation import DAY_MS, has_evidence_refs, metric, number

STRESS_EVENTS = ("2008_financial_crisis", "2020_pandemic", "2022_us_bear_market", "2024_08_volatility", "2025_04_tariffs")
MIN_SHARPE_DAYS = 60


def _sharpe(excess, start, end):
    mean = sum(excess) / len(excess)
    variance = sum((v - mean) ** 2 for v in excess) / (len(excess) - 1)
    if variance == 0:
        return metric(status="not_applicable", sample_n=len(excess), reason_code="zero_excess_return_variance")
    return metric(mean / variance.sqrt() * Decimal(252).sqrt(), sample_n=len(excess),
                  status="partial_warning", year_adequacy="pending_confirmation",
                  elapsed_days=str(Decimal(end - start) / DAY_MS), annualization_trading_days=252)


def strategy_daily_scope(series):
    accounts = series.get("physical_accounts")
    if not isinstance(accounts, list) or not accounts:
        return None
    scopes = set()
    for row in accounts:
        if not isinstance(row, dict) or not all(
            isinstance(row.get(k), str) and row[k].strip() for k in ("account", "broker")
        ):
            return None
        scopes.add((row["account"].strip().lower(), normalize_broker(row["broker"])))
    return scopes if len(scopes) == len(accounts) else None


def strategy_calendar(source, start, end, reporting_timezone):
    cutoffs = source.get("daily_cutoffs_ms")
    if (source.get("calendar_complete_verified") is not True or not has_evidence_refs(source, "calendar_evidence_refs")
            or not isinstance(cutoffs, list) or len(cutoffs) < 2 or cutoffs[0] != start or cutoffs[-1] != end
            or any(type(at) is not int for at in cutoffs) or cutoffs != sorted(set(cutoffs))
            or len(cutoffs) - 1 > 1 + (end - start) // DAY_MS):
        return None
    # A split within one trading date is not an additional daily return. Use
    # dated cutoffs, allowing holidays and changes of local UTC offset.
    try:
        zone = ZoneInfo(source.get("calendar_timezone", reporting_timezone))
        dates = {datetime.fromtimestamp(at // 1000, zone).date() for at in cutoffs[1:]}
    except (TypeError, ValueError, ZoneInfoNotFoundError, OverflowError, OSError):
        return None
    if len(dates) != len(cutoffs) - 1:
        return None
    return cutoffs


def _strategy_return_inputs(series, *, scopes, currency, start, end, balance_boundary, reporting_timezone, derived=None):
    """Validate the physical scope, source and calendar independently of risk-free rates."""
    info = {"strategy_scope": "overall_option_strategy", "currency": currency, "start_at_ms": start,
            "end_at_ms": end, "annualization_trading_days": 252, "sample_n": 0, "borrowed_from_account": False}
    candidates = []
    for row in series:
        if (row.get("currency") == currency and row.get("strategy_scope") == info["strategy_scope"]
                and strategy_daily_scope(row) == set(scopes) and row.get("start_at_ms") == start
                and row.get("end_at_ms") == end and row.get("balance_boundary", "before_events") == balance_boundary
                and row not in candidates):
            candidates.append(row)
    # Only the in-process pool calculation may supply this alternative. Never
    # accept its source label through a file or patch holes in a supplied series.
    if not candidates and derived is not None:
        candidates.append(derived)
    if len(candidates) != 1:
        reason = ("strategy_daily_series_conflict" if candidates else
                  "strategy_daily_scope_or_window_unproven" if series else "independent_strategy_daily_returns_missing")
        return metric(missing=(reason,), **info), None
    source = candidates[0]
    if len(scopes) > 1 and not has_evidence_refs(source, "scope_evidence_refs"):
        return metric(missing=("strategy_daily_scope_unverified",), **info), None
    expected_source = "derived_strategy_pool" if source is derived else "verified_strategy_daily_series"
    if (source.get("series_source") != expected_source
            or source.get("return_method") not in ("strategy_twr", "strategy_nav_return")
            or source.get("includes_unrealized") is not True or source.get("boundary_flows_removed") is not True
            or not has_evidence_refs(source)):
        return metric(missing=("strategy_daily_series_source_invalid",), **info), None
    info["return_method"] = source["return_method"]
    cutoffs = strategy_calendar(source, start, end, reporting_timezone)
    if cutoffs is None:
        return metric(missing=("strategy_daily_calendar_unproven",), **info), None
    expected = dict(zip(cutoffs[1:], cutoffs))
    info["expected_n"] = len(expected)
    if not isinstance(source.get("observations"), list):
        return metric(missing=("strategy_daily_observations_missing",), **info), None
    return info, (expected, source)


def _matches_strategy_day(row, source, expected, scopes):
    boundary = source.get("balance_boundary", "before_events")
    return (isinstance(row, dict) and type(row.get("end_at_ms")) is int and type(row.get("start_at_ms")) is int
            and expected.get(row["end_at_ms"]) == row["start_at_ms"]
            and all(row.get(k, source[k]) == source[k] for k in ("currency", "series_source", "strategy_scope",
                    "return_method", "includes_unrealized", "boundary_flows_removed"))
            and ("physical_accounts" not in row or strategy_daily_scope(row) == set(scopes))
            and row.get("balance_boundary", boundary) == boundary)


def _daily_value(rows, left, right, label):
    if len(rows) != 1:
        return None, label + ("_conflict" if rows else "_missing")
    row = rows[0]
    if not has_evidence_refs(row) or row.get("start_at_ms", left) != left or row.get("end_at_ms", right) != right:
        return None, label + "_evidence_unproven"
    try:
        return number(row.get("daily_return")), None
    except ValueError:
        return None, label + "_invalid"


def verified_strategy_activity(series, *, member, currency, period):
    """A verified nonzero member return contradicts exclusion even without a Sharpe."""
    # Exclusion requires no conflicting evidence. Check each attested interval
    # on its own, even if other observations invalidate the series for Sharpe.
    for candidate in series:
        _, inputs = _strategy_return_inputs([candidate], scopes={member}, currency=currency, start=period.effective_start_at_ms,
            end=period.effective_end_exclusive_at_ms, balance_boundary=getattr(period, "balance_boundary", "before_events"),
            reporting_timezone=period.reporting_timezone)
        if inputs is None:
            continue
        expected, source = inputs
        for row in source["observations"]:
            if not _matches_strategy_day(row, source, expected, {member}):
                continue
            value, issue = _daily_value([row], row["start_at_ms"], row["end_at_ms"], "strategy_daily_return")
            if not issue and value != 0:
                return True
    return False


def evaluate_strategy_sharpe(series, risk_free, *, scopes, currency, start, end, balance_boundary="before_events",
                             reporting_timezone="UTC", derived=None):
    """Use one proven strategy population. Never join two sources across dates."""
    info, inputs = _strategy_return_inputs(series, scopes=scopes, currency=currency, start=start, end=end,
                                            balance_boundary=balance_boundary, reporting_timezone=reporting_timezone,
                                            derived=derived)
    if inputs is None:
        return info
    expected, source = inputs
    if derived is not None:
        info["series_source"] = source["series_source"]
    compare = (derived is not None and source is not derived and source["return_method"] == derived["return_method"]
               and source["daily_cutoffs_ms"] == derived["daily_cutoffs_ms"])
    reference = {r["end_at_ms"]: number(r["daily_return"]) for r in derived["observations"]} if compare else {}
    returns = defaultdict(list)
    for row in source["observations"]:
        if not _matches_strategy_day(row, source, expected, scopes):
            return metric(missing=("strategy_daily_interval_or_source_invalid",), **info)
        if row not in returns[row["end_at_ms"]]:
            returns[row["end_at_ms"]].append(row)
    rates = defaultdict(list)
    for row in risk_free:
        at = row.get("at_ms")
        if type(at) is int and at in expected and row.get("currency") == currency and row not in rates[at]:
            rates[at].append(row)
    excess, gaps = [], []
    for right, left in expected.items():
        values, reasons = [], []
        for rows, label in ((returns[right], "strategy_daily_return"), (rates[right], "daily_risk_free_rate")):
            value, issue = _daily_value(rows, left, right, label)
            if issue:
                reasons.append(issue)
            elif label == "strategy_daily_return" and right in reference and reference[right] != value:
                reasons.append("strategy_daily_source_conflict")
            else:
                values.append(value)
        if reasons:
            gaps.append({"start_at_ms": left, "end_at_ms": right, "missing_reasons": reasons})
        else:
            try:
                excess.append(values[0] - values[1])
            except ArithmeticError:
                return metric(missing=("daily_numeric_evidence_invalid",), **info)
    info.update(sample_n=len(excess), missing_intervals=gaps)
    missing = [reason for gap in gaps for reason in gap["missing_reasons"]]
    if len(expected) < MIN_SHARPE_DAYS:
        missing.append("sharpe_requires_60_trading_days")
    if missing:
        return metric(missing=missing, **info)
    try:
        return {**info, **_sharpe(excess, start, end)}
    except ArithmeticError:
        return metric(missing=("daily_numeric_evidence_invalid",), **info)


def evaluate_daily_risk(daily, *, complete, start, end, calendar_timezone=None):
    try:
        return _evaluate_daily_risk(daily, complete=complete, start=start, end=end, calendar_timezone=calendar_timezone)
    except (ValueError, ArithmeticError):
        risks, _ratio = _evaluate_daily_risk([], complete=False, start=start, end=end)
        for key in risks:
            if key != "historical_stress":
                risks[key] = metric(missing=("daily_numeric_evidence_invalid",))
        return risks, metric(missing=("daily_numeric_evidence_invalid",))


def _evaluate_daily_risk(daily, *, complete, start, end, calendar_timezone=None):
    missing = ["continuous_daily_twr_unproven"] if not complete else []
    rates = []
    for row in daily:
        if row.get("twr") is None or not has_evidence_refs(row):
            missing.append("daily_twr_missing")
        else:
            rate = number(row["twr"])
            if rate <= -1:
                missing.append("nonpositive_daily_wealth_factor")
            rates.append(rate)
        if row.get("status") == "out_of_scope":
            missing.append("daily_account_out_of_scope")
    pauses = {"max_drawdown": metric(missing=missing or ("daily_twr_missing",)),
              "recovery": metric(missing=missing or ("recovery_tie_convention_unconfirmed",)),
              "daily_volatility": metric(missing=("volatility_convention_unconfirmed",)),
              "annualized_volatility": metric(missing=("volatility_convention_unconfirmed",)),
              "var_95": metric(missing=("tail_quantile_convention_unconfirmed",)),
              "cvar_95": metric(missing=("tail_quantile_convention_unconfirmed",)),
              "var_99": metric(missing=("tail_quantile_convention_unconfirmed",)),
              "cvar_99": metric(missing=("tail_quantile_convention_unconfirmed",)),
              "daily_extremes": metric(missing=missing or ("daily_twr_missing",)),
              "historical_stress": {key: metric(status="not_covered", missing=("event_window_and_history_uncovered",))
                                    for key in STRESS_EVENTS}}
    rf_missing = [row for row in daily if row.get("risk_free_daily_return") is None or not has_evidence_refs(row, "rf_evidence_refs")]
    sharpe_missing = list(missing)
    if len(rates) < MIN_SHARPE_DAYS:
        sharpe_missing.append("sharpe_requires_60_trading_days")
    if rf_missing:
        sharpe_missing.append("daily_risk_free_rate_missing")
    sharpe = metric(missing=sharpe_missing, sample_n=len(rates))
    if missing or not rates:
        return pauses, sharpe
    value, peak, maximum = Decimal(1), Decimal(1), Decimal(0)
    for rate in rates:
        value *= 1 + rate
        peak = max(peak, value)
        maximum = max(maximum, 1 - value / peak)
    pauses["max_drawdown"] = metric(maximum, sample_n=len(rates), observation_frequency="daily")
    pauses["daily_extremes"] = _daily_extremes(daily, rates)
    pauses["recovery"] = _recovery(daily, rates, start, end, calendar_timezone)
    if not sharpe_missing:
        try:
            excess = [number(row["twr"]) - number(row["risk_free_daily_return"]) for row in daily]
        except ValueError:
            return pauses, metric(missing=("daily_risk_free_numeric_invalid",), sample_n=len(rates))
        sharpe = _sharpe(excess, start, end)
    return pauses, sharpe


def _daily_extremes(daily, rates):
    if any(type(r.get("start_at_ms")) is not int or type(r.get("end_at_ms")) is not int for r in daily):
        return metric(missing=("daily_intervals_uncollected",))
    loss_rates = [(i, -rate) for i, rate in enumerate(rates) if rate < 0]
    amounts = [r.get("net_pnl", {}) for r in daily]
    amount_missing = any(r.get("value") is None or r.get("missing_reasons") for r in amounts)
    amounts = [] if amount_missing else [number(r["value"]) for r in amounts]
    amount_losses = [(i, -v) for i, v in enumerate(amounts) if v < 0]
    def worst(rows):
        if not rows:
            return metric(Decimal(0), intervals=[])
        maximum = max(v for _, v in rows)
        return metric(maximum, intervals=[{"start_at_ms": daily[i]["start_at_ms"], "end_at_ms": daily[i]["end_at_ms"]}
                                          for i, value in rows if value == maximum])
    runs, current = [], []
    for i, rate in enumerate(rates):
        if rate < 0:
            current.append(i)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    longest = max((len(r) for r in runs), default=0)
    return {"max_loss_rate": worst(loss_rates),
            "max_loss_amount": metric(missing=("daily_net_pnl_missing",)) if amount_missing else worst(amount_losses),
            "longest_losing_days": metric(longest, periods=[{
                "start_at_ms": daily[r[0]]["start_at_ms"], "end_at_ms": daily[r[-1]]["end_at_ms"],
                "cumulative_net_pnl": metric(missing=("daily_net_pnl_missing",)) if amount_missing else metric(sum((amounts[i] for i in r), Decimal(0)))
            } for r in runs if len(r) == longest])}


def _recovery(daily, rates, start, end, calendar_timezone):
    try:
        zone = ZoneInfo(calendar_timezone) if isinstance(calendar_timezone, str) else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    if zone is None:
        return metric(missing=("natural_day_calendar_timezone_unverified",))
    times = [start] + [r.get("end_at_ms") for r in daily]
    if any(type(at) is not int for at in times) or times != sorted(set(times)) or times[-1] != end:
        return metric(missing=("daily_intervals_uncollected",))
    def days(left, right):
        return (datetime.fromtimestamp(right / 1000, zone).date() - datetime.fromtimestamp(left / 1000, zone).date()).days
    value, peak, peak_at = Decimal(1), Decimal(1), start
    trough, trough_at, underwater, tied, peak_tied, trough_tied = peak, start, False, False, False, False
    episodes = []
    for rate, at in zip(rates, times[1:]):
        value *= 1 + rate
        if not underwater:
            if value < peak:
                underwater, trough, trough_at, trough_tied = True, value, at, False
                tied |= peak_tied
            elif value > peak:
                peak, peak_at = value, at
                peak_tied = False
            else:
                peak_tied = True
        elif value >= peak:
            tied |= trough_tied
            episodes.append({"peak_at_ms": peak_at, "trough_at_ms": trough_at, "recovered_at_ms": at,
                             "decline_days": days(peak_at, trough_at), "recovery_days": days(trough_at, at),
                             "underwater_days": days(peak_at, at)})
            peak_tied = value == peak
            underwater, peak, peak_at, trough_tied = False, value, at, False
        elif value < trough:
            trough, trough_at, trough_tied = value, at, False
        elif value == trough:
            trough_tied = True
    if underwater:
        tied |= trough_tied
        episodes.append({"peak_at_ms": peak_at, "trough_at_ms": trough_at, "recovered_at_ms": None,
                         "decline_days": days(peak_at, trough_at), "recovery_days": None,
                         "observed_recovery_days": days(trough_at, end), "underwater_days": days(peak_at, end)})
    if tied:
        return metric(missing=("recovery_tie_convention_unconfirmed",))
    return metric(episodes, longest_underwater_days=max((r["underwater_days"] for r in episodes), default=0), calendar_timezone=calendar_timezone)
