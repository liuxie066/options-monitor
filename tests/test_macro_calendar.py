from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src.application.macro_calendar import load_macro_calendar


def test_official_calendar_all_dates_and_market_anchors():
    calendar = load_macro_calendar()
    assert len(calendar['events']) == 47
    root = Path('src/application')
    us = set(json.loads((root / 'us_equities_2027.json').read_text())['closed_dates']) | {'2026-12-25'}
    hk = set(json.loads((root / 'hkex_hk_securities_2027.json').read_text())['closed_dates']) | {'2026-12-25', '2026-12-26'}
    def previous(day, closed):
        day -= timedelta(days=1)
        while day.weekday() > 4 or day.isoformat() in closed:
            day -= timedelta(days=1)
        return day.isoformat()
    for event in calendar['events']:
        fomc = event['event_code'] == 'fomc_rate_decision'
        day = date.fromisoformat(event['event_market_date'])
        local = datetime.combine(day, time(14) if fomc else time(8, 30), ZoneInfo('America/New_York'))
        assert datetime.fromisoformat(event['scheduled_at_utc'].replace('Z', '+00:00')) == local.astimezone(timezone.utc)
        assert event['pre_t1_market_date'] == previous(day, us)
        if fomc:
            assert event['hk_pre_market_date'] == previous(local.astimezone(ZoneInfo('Asia/Hong_Kong')).date(), hk)
    meetings = {e['event_market_date']: e for e in calendar['events'] if e['event_code'] == 'fomc_rate_decision'}
    assert meetings['2027-06-09']['hk_pre_market_date'] == '2027-06-08'
    assert meetings['2027-09-15']['hk_pre_market_date'] == '2027-09-15'
    assert not any(d.startswith(('2027-10', '2027-12')) for d in meetings)


@pytest.mark.parametrize('change', [
    {'schema_version': 'wrong'}, {'coverage_end': '2026-01-01'},
    {'events': [{'event_code': 'unknown'}]},
])
def test_calendar_rejects_invalid_asset(tmp_path, change):
    data = load_macro_calendar()
    data.update(change)
    path = tmp_path / 'calendar.json'
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_macro_calendar(path)


@pytest.mark.parametrize('raw', [False, {'enabled': False}, {'near_expiry_days': True},
    {'near_expiry_days': -1}, {'critical_expiry_days': 8},
    {'near_strike_rel_pct': float('nan')}, {'profit_lock_hint_min_capture': 1.1},
    {'coverage_buffer_ratio_min': 0.9}, {'include_hk_fomc_pre_notice': 1}])
def test_macro_config_rejects_invalid_values(raw):
    from src.application.config_validator import _validate_macro_events_config
    with pytest.raises(SystemExit):
        _validate_macro_events_config(raw)


def test_macro_config_defaults_and_root_only():
    from src.application.config_validator import _validate_macro_events_config
    from src.application.config_yaml import ROOT_KEYS, MARKET_KEYS, PASSTHROUGH_KEYS
    _validate_macro_events_config({})
    assert 'macro_events' in ROOT_KEYS
    assert 'macro_events' not in MARKET_KEYS | PASSTHROUGH_KEYS


def test_service_keeps_calendar_failure_out_of_core_health(tmp_path, monkeypatch):
    from tests.test_daily_decision_brief_service import _assemble, _write_labeled_put_candidates
    from src.application import macro_calendar
    _write_labeled_put_candidates(tmp_path)
    first = _assemble(tmp_path)
    def fail():
        raise ValueError('bad asset')
    monkeypatch.setattr(macro_calendar, 'load_macro_calendar', fail)
    second = _assemble(tmp_path)
    assert first['status'] == second['status']
    assert first['data_gaps'] == second['data_gaps']
    assert second['macro_risk_context']['status'] == 'unavailable'


def test_service_blocked_still_preserves_macro_audit(tmp_path):
    from tests.test_daily_decision_brief_service import _assemble
    brief = _assemble(tmp_path, pipeline_succeeded=False,
                      now_utc=datetime(2026, 12, 9, 14, 40, tzinfo=timezone.utc))
    assert brief['actionability'] == 'blocked'
    assert brief['macro_risk_context']['active_events'][0]['event_code'] == 'fomc_rate_decision'
    assert brief['macro_risk_context']['portfolio_exposure']['assignment_coverage']['status'] == 'unavailable'


@pytest.mark.parametrize('mismatch', [False, True])
def test_display_fx_authority_shared_by_macro_and_funds(monkeypatch, mismatch):
    from src.application.daily_decision_brief_service import _display_exchange_rates
    from src.application.cash_totals import sum_by_currency_to_cny
    from src.infrastructure import exchange_rates as fx
    monkeypatch.setattr(fx, '_utc_now', lambda: datetime(2026, 12, 9, 14, 40, tzinfo=timezone.utc))
    snapshot = {'pairs': {pair: {'rate': rate, 'source': 'tencent_quote',
        'quote_at_utc': '2026-12-09T14:35:00Z', 'observed_at_utc': '2026-12-09T14:36:00Z'}
        for pair, rate in [('USDCNY', 7.2), ('HKDCNY', .93)]}}
    option = {'exchange_rates': snapshot, 'prepared_authority': {'run_fx_snapshot_sha256': 'a'*64}}
    portfolio = {'exchange_rates': snapshot, 'fx_snapshot_sha256': ('b' if mismatch else 'a')*64}
    projection, differs, fx_hash = _display_exchange_rates(option, portfolio)
    assert fx_hash == ("" if mismatch else "a"*64)
    rates = projection.get('rates') or {}
    assert differs is mismatch
    total = sum_by_currency_to_cny({'USD': 20000}, usdcny_exchange_rate=rates.get('USDCNY'),
                                   cny_per_hkd_exchange_rate=rates.get('HKDCNY'))
    assert total == (None if mismatch else 144000)


@pytest.mark.parametrize('mismatch', [False, True])
def test_assembled_macro_notional_uses_authoritative_fx(tmp_path, monkeypatch, mismatch):
    from tests.test_daily_decision_brief_service import _account_dir, _assemble
    from src.infrastructure import exchange_rates as fx
    monkeypatch.setattr(fx, '_utc_now', lambda: datetime(2026, 12, 9, 14, 40, tzinfo=timezone.utc))
    state = _account_dir(tmp_path) / 'state'
    option_path = state / 'option_positions_context.json'
    option = json.loads(option_path.read_text())
    snapshot = {'pairs': {'USDCNY': {'rate': 7.2, 'source': 'tencent_quote',
        'quote_at_utc': '2026-12-09T14:35:00Z', 'observed_at_utc': '2026-12-09T14:36:00Z'}}}
    option.update(context_status='available', ledger={'fail_closed': False},
        exchange_rates=snapshot, prepared_authority={'run_fx_snapshot_sha256': 'a'*64},
        locked_shares_status='available', locked_shares_by_symbol={},
        open_positions_min=[{'status': 'open', 'side': 'short', 'option_type': 'put', 'symbol': 'AAPL',
            'currency': 'USD', 'expiration_ymd': '2026-12-11', 'lot_id': 'lot-a',
            'contracts_open': 2, 'multiplier': 100, 'strike': 100}])
    option_path.write_text(json.dumps(option))
    portfolio_path = state / 'portfolio_context.json'
    portfolio = json.loads(portfolio_path.read_text())
    portfolio.update(exchange_rates=snapshot, fx_snapshot_sha256=('b' if mismatch else 'a')*64)
    portfolio_path.write_text(json.dumps(portfolio))
    brief = _assemble(tmp_path, now_utc=datetime(2026, 12, 9, 14, 40, tzinfo=timezone.utc))
    coverage = brief['macro_risk_context']['portfolio_exposure']['assignment_coverage']
    assert coverage['near_expiry_put_notional_by_currency'] == {'USD': 20000}
    assert coverage['near_expiry_put_notional_cny'] == (None if mismatch else 144000)


def test_blocked_macro_audit_readable_by_explicit_date(tmp_path):
    from datetime import timezone
    from tests.test_daily_decision_brief_agent_tool import _brief
    from src.application.agent_tools.daily_brief import read_daily_brief_view
    from src.application.daily_decision_brief_repository import persist_daily_decision_brief_failure
    brief = _brief()
    brief.update(status='blocked', actionability='blocked', macro_risk_context={
        'schema_version': 'macro_risk_context.v1', 'status': 'ready',
        'active_events': [{'event_code': 'fomc_rate_decision'}]})
    persist_daily_decision_brief_failure(base=tmp_path, brief=brief)
    view = read_daily_brief_view(base=tmp_path, account='lx', market='US',
        market_trading_date='2026-07-19', now_utc=datetime(2026, 7, 19, 14, tzinfo=timezone.utc))
    assert view['available'] is True
    assert view['brief']['macro_risk_context'] == brief['macro_risk_context']
    assert '宏观' not in view['rendered_markdown']


def test_same_day_assembly_has_stable_macro_digest(tmp_path):
    from domain.domain.daily_decision_brief import daily_brief_digest
    from tests.test_daily_decision_brief_service import _assemble, _write_labeled_put_candidates
    _write_labeled_put_candidates(tmp_path)
    first = _assemble(tmp_path, now_utc=datetime(2026, 12, 9, 14, 40, tzinfo=timezone.utc))
    second = _assemble(tmp_path, now_utc=datetime(2026, 12, 9, 14, 41, tzinfo=timezone.utc))
    assert first['macro_risk_context'] == second['macro_risk_context']
    assert daily_brief_digest(first) == daily_brief_digest(second)


def test_assembly_projects_display_fx_only_once(tmp_path, monkeypatch):
    from tests.test_daily_decision_brief_service import _assemble, _write_labeled_put_candidates
    from src.application import daily_decision_brief_service as service
    _write_labeled_put_candidates(tmp_path)
    original = service._display_exchange_rates
    calls = []
    def observe(*args):
        calls.append(args)
        return original(*args)
    monkeypatch.setattr(service, '_display_exchange_rates', observe)
    _assemble(tmp_path)
    assert len(calls) == 1
