from __future__ import annotations

from dataclasses import replace
import json

import pytest

from src.application.ledger import api
from src.application.positions.assignment_period_report import _affected
from src.application.trades.inbox import read_stock_sell_observations
from tests.test_assigned_stock_query_inputs import _inbox, _sell
from tests.test_performance_assignment import _assign_put, _trade


def rows(sales):
    return {'trade_events': [_trade().to_dict(), _assign_put().to_dict()],
            'account_assigned_stock_events': sales}


def sale(instant, shares=100, **overrides):
    return {'stock_event_id': 'confirmed-sale', 'event_type': 'sale', 'account': 'lx',
            'broker': '富途', 'symbol': 'NVDA', 'currency': 'USD', 'side': 'sell',
            'target_stock_lot_id': 'assigned-stock-assign-put', 'shares': shares,
            'price': 100, 'fees': 0, 'trade_time_ms': instant,
            'fee_provenance': {'basis': 'actual', 'source': 'fixture'}, **overrides}


def test_candidates_use_canonical_inventory_at_disposal_not_current_closed_state():
    data = rows([sale(4000)])
    pending = {'account': 'lx', 'broker': '富途', 'symbol': 'NVDA', 'currency': 'USD',
               'shares': 40, 'price': 100, 'trade_time_ms': 5000}
    # Both queries see the same currently closed batch. Only the earlier sale
    # could have consumed this batch's inventory.
    before, after = api.qualify_assigned_stock_sell_observations(
        data, [{**pending, 'trade_time_ms': 3000}, pending], as_of_ms=6000,
    )
    current = api.project_assigned_stock_lifecycle_from_rows(data, as_of_ms=6000)['assigned_stock_lots'][0]
    assert current['shares_remaining'] == 0
    assert before['candidate_stock_lot_ids'] == ['assigned-stock-assign-put']
    assert after['candidate_stock_lot_ids'] == []
    assert _affected(current, before)
    assert not _affected(current, after)
    from domain.domain.assigned_stock import assigned_put_remaining_economics
    assert assigned_put_remaining_economics(current, quantity_usable=not _affected(current, after))['stock_unrealized_pnl'] == '0'
    assert assigned_put_remaining_economics(current, quantity_usable=not _affected(current, before))['stock_unrealized_pnl'] is None


def test_sparse_stale_state_resolves_only_via_identical_full_accepted_source(tmp_path):
    path = tmp_path / 'inbox.sqlite3'
    _inbox(path, [(_sell(), 'applied')])
    state = tmp_path / 'output_shared/state/trade_intake/lx/state.json'
    state.parent.mkdir(parents=True)
    initial = read_stock_sell_observations(path, futu_account_mapping={'test-lx': 'lx'}, accounts=['lx'])['observations'][0]
    state.write_text(json.dumps({'unresolved_deal_ids': {'old': {
        'account': 'lx', 'action': 'assigned_stock_sale', 'status': 'unresolved',
        'source_deal_id': initial['source_deal_id'], 'futu_account_id': initial['futu_account_id'],
        'broker_deal_key': initial['execution_id'],
        'diagnostics': {'candidates': [{'symbol': 'NVDA', 'stock_lot_id': 'assigned-stock-assign-put'}]},
    }}, 'failed_deal_ids': {}}))
    observed = read_stock_sell_observations(path, futu_account_mapping={'test-lx': 'lx'},
                                           accounts=['lx'], runtime_root=tmp_path)['observations']
    sold = sale(initial['trade_time_ms'], shares=40, source_deal_id=initial['source_deal_id'],
                futu_account_id=initial['futu_account_id'], execution_id=initial['execution_id'])
    now = initial['trade_time_ms'] + 1000
    qualified = api.qualify_assigned_stock_sell_observations(rows([sold]), observed, as_of_ms=now)
    assert all(item['resolved'] for item in qualified)
    assert qualified[1]['resolution_source_ids'] == [initial['source_id']]
    # An economics revision sharing the identity cannot clear the sparse record.
    conflicted = api.qualify_assigned_stock_sell_observations(
        rows([sold]), [*observed, {**observed[0], 'price': 101}], as_of_ms=now,
    )
    assert conflicted[0]['resolved']
    assert not conflicted[1]['resolved']
    assert not conflicted[2]['resolved']
    # A same-deal-ID observation in another namespace is a different execution.
    different = [{**observed[0], 'execution_id': 'execution:v1:other-namespace'}, observed[1]]
    assert not any(item['resolved'] for item in api.qualify_assigned_stock_sell_observations(
        rows([sold]), different, as_of_ms=now,
    ))
    for scope in ({'account': 'sy'}, {'futu_account_id': 'other-physical'}):
        _, unrelated = api.qualify_assigned_stock_sell_observations(
            rows([sold]), [observed[0], {**observed[1], **scope}], as_of_ms=now,
        )
        assert not unrelated['resolved']
        assert not unrelated['accepted_sale_conflict']


def test_structurally_valid_sale_rejected_by_projection_does_not_resolve():
    observation = {'account': 'lx', 'futu_account_id': 'test-lx', 'source_deal_id': 'd',
                   'broker': '富途', 'symbol': 'NVDA', 'currency': 'USD',
                   'shares': 101, 'price': 100, 'trade_time_ms': 3000}
    rejected = sale(3000, shares=101, source_deal_id='d', futu_account_id='test-lx')
    result = api.qualify_assigned_stock_sell_observations(rows([rejected]), [observation], as_of_ms=4000)
    assert not result[0]['resolved']


def test_effective_sale_resolution_keeps_account_identity_and_economics_isolated():
    recorded = sale(3000, shares=40, source_deal_id='d', futu_account_id='test-lx')
    source = {**recorded, 'source_kind': 'inbox'}
    cases = [source, {**source, 'shares': 41}, {**source, 'account': 'sy'},
             {**source, 'futu_account_id': None}, {**source, 'price': 101}]
    qualified = api.qualify_assigned_stock_sell_observations(rows([recorded]), cases, as_of_ms=4000)
    assert [r['resolved'] for r in qualified] == [True, False, False, False, False]


def test_sparse_state_with_conflicting_source_revision_hash_stays_unresolved():
    recorded = sale(3000, shares=40, source_deal_id='d', futu_account_id='test-lx')
    complete = {**recorded, 'source_kind': 'inbox', 'source_id': 'full',
                'economic_payload_hash': 'new'}
    sparse = {'source_kind': 'state', 'account': 'lx', 'futu_account_id': 'test-lx',
              'source_deal_id': 'd', 'broker': '富途', 'economic_payload_hash': 'old'}
    result = api.qualify_assigned_stock_sell_observations(rows([recorded]), [complete, sparse], as_of_ms=4000)
    assert result[0]['resolved']
    assert not result[1]['resolved']


@pytest.mark.parametrize('market,symbol,currency', [('US', 'NVDA', 'USD'), ('HK', '0700.HK', 'HKD')])
@pytest.mark.parametrize('variant', [
    'missing', 'matching', 'quantity', 'fractional', 'zero', 'revision', 'currency', 'symbol',
    'time', 'fractional_time', 'invalid_time',
])
def test_period_report_qualifies_sparse_state_against_persisted_sale(tmp_path, monkeypatch, market, symbol, currency, variant):
    from src.application.ledger.manual_trades import persist_manual_open_event
    from src.application.ledger.repository import SQLiteOptionPositionsRepository
    from src.application.positions.assignment_period_report import build_assignment_period_report
    from src.application.positions.workflows import execute_broker_assigned_stock_sale
    from src.application.trades.normalizer import normalize_trade_deal
    from tests.test_assigned_stock_sale_intake import _ledger_dump

    monkeypatch.setenv('OM_RUNTIME_ROOT', str(tmp_path))
    repo = SQLiteOptionPositionsRepository(tmp_path / 'ledger.sqlite3')
    inbox = tmp_path / 'ledger.sqlite3.trade_intake_inbox.sqlite3'
    mapping = {'test-lx': 'lx'}
    payload = {
        **_sell(), 'quantity': '100', 'currency': currency,
        'instrument_ref': {'asset_type': 'stock', 'market': market, 'symbol': symbol, 'currency': currency},
        'external_id_namespace': f'futu-{market.lower()}-deals',
    }
    _inbox(inbox, [(payload, 'applied')])
    source = read_stock_sell_observations(inbox, futu_account_mapping=mapping, accounts=['lx'])['observations'][0]
    sale_at = source['trade_time_ms']
    persist_manual_open_event(
        repo, broker='富途', account='lx', symbol=symbol, option_type='put', side='short',
        contracts=1, currency=currency, strike=100, multiplier=100, expiration_ymd='2026-09-25',
        premium_per_share=2.5, opened_at_ms=sale_at - 2000,
    )
    api.record_manual_assignment(
        repo, lot_id=repo.list_position_lots()[0]['record_id'], contracts_to_close=1,
        stock_side='buy', stock_qty=100, stock_price=100, as_of_ms=sale_at - 1000,
    )
    deal = normalize_trade_deal(payload, futu_account_mapping=mapping, allow_opend_refresh=False)
    execute_broker_assigned_stock_sale(repo, deal, dry_run=False)

    entry = {
        'account': 'lx', 'action': 'assigned_stock_sale', 'status': 'unresolved',
        'source_deal_id': source['source_deal_id'], 'futu_account_id': source['futu_account_id'],
        'broker_deal_key': source['execution_id'], 'diagnostics': {'candidates': [{'symbol': symbol}]},
    }
    entry.update({
        'missing': {},
        'matching': {'shares': '100.0', 'currency': currency, 'trade_time_ms': str(sale_at)},
        'quantity': {'shares': 101},
        'fractional': {'shares': '100.1'},
        'zero': {'shares': 0},
        'revision': {'economic_payload_hash': 'different-revision'},
        'currency': {'currency': 'HKD' if currency == 'USD' else 'USD'},
        'symbol': {'diagnostics': {'candidates': [{'symbol': 'FUTU' if market == 'US' else '0005.HK'}]}},
        'time': {'trade_time_ms': sale_at + 1},
        'fractional_time': {'trade_time_ms': sale_at + 0.75},
        'invalid_time': {'trade_time_ms': 'unknown'},
    }[variant])
    state = tmp_path / 'output_shared/state/auto_trade_intake_state.json'
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({'unresolved_deal_ids': {'pending': entry}, 'failed_deal_ids': {}}))
    before = (_ledger_dump(repo), inbox.read_bytes(), state.read_bytes())
    result = build_assignment_period_report(
        repo, {'assignment_year': 2026, 'account': 'lx', 'symbol': symbol, 'refresh_quotes': False},
        cfg={
            'accounts': ['lx'],
            'account_settings': {'lx': {'type': 'futu', 'futu': {'account_id': 'test-lx'}}},
            'trade_intake': {'account_mapping': {'futu': mapping}},
        },
        repo_base=lambda: tmp_path, now_ms=lambda: sale_at + 1000,
        refresh_assigned_stock_quotes=lambda *a, **kw: pytest.fail('unexpected refresh'),
    )
    row, = result['rows']
    assert row['book_shares_remaining'] == 0
    assert before == (_ledger_dump(repo), inbox.read_bytes(), state.read_bytes())
    if variant in {'missing', 'matching'}:
        assert row['quantity_status'] == 'ledger_only'
        assert row['stock_unrealized_pnl'] == '0'
        assert result['unresolved_stock_sales'] == []
    else:
        assert row['quantity_status'] == 'pending'
        assert row['shares_remaining'] is None
        assert row['stock_unrealized_pnl'] is None
        assert row['stock_realized_pnl'] is None
        unresolved, = result['unresolved_stock_sales']
        assert unresolved['source_deal_id'] == source['source_deal_id']
        assert unresolved['shares'] == entry.get('shares')
        assert unresolved['trade_time_ms'] == (sale_at + 1 if variant == 'time' else None)
        for metric in ('stock_unrealized_pnl', 'stock_realized_pnl'):
            total = result['summary']['by_currency'][currency][metric]
            assert total['value'] is None
            assert total['omitted_lot_ids'] == [row['stock_lot_id']]


def test_same_execution_conflict_keeps_closed_sale_targets_affected():
    recorded = sale(4000, source_deal_id='d', futu_account_id='test-lx')
    data = rows([recorded])
    current = api.project_assigned_stock_lifecycle_from_rows(data, as_of_ms=6000)['assigned_stock_lots'][0]
    assert current['shares_remaining'] == 0
    variants = [{**recorded, 'shares': 40}, {**recorded, 'price': 101},
                {**recorded, 'trade_time_ms': 5000}]
    qualified = api.qualify_assigned_stock_sell_observations(data, variants, as_of_ms=6000)
    from domain.domain.assigned_stock import assigned_put_remaining_economics
    for conflict in qualified:
        assert not conflict['resolved']
        assert conflict['candidate_stock_lot_ids'] == [current['stock_lot_id']]
        assert _affected(current, conflict)
        assert assigned_put_remaining_economics(current, quantity_usable=False)['stock_unrealized_pnl'] is None
    # A later disposal with a distinct execution cannot consume old closed inventory.
    different = {**recorded, 'source_deal_id': 'other', 'shares': 40, 'trade_time_ms': 5000}
    for unrelated in (different, {**variants[2], 'account': 'sy'},
                      {**variants[2], 'futu_account_id': 'other-physical'}):
        q = api.qualify_assigned_stock_sell_observations(data, [unrelated], as_of_ms=6000)[0]
        assert q['candidate_stock_lot_ids'] == []
        assert not _affected(current, q)


def test_same_millisecond_disposal_does_not_assume_after_full_sale():
    for sale_at in (2000, 4000):
        data = rows([sale(sale_at, source_deal_id='known', futu_account_id='test-lx')])
        current = api.project_assigned_stock_lifecycle_from_rows(data, as_of_ms=6000)['assigned_stock_lots'][0]
        assert current['shares_remaining'] == 0
        unknown = {'account': 'lx', 'futu_account_id': 'test-lx', 'source_deal_id': 'other',
                   'broker': '富途', 'symbol': 'NVDA', 'currency': 'USD',
                   'shares': 40, 'price': 100, 'trade_time_ms': sale_at}
        q = api.qualify_assigned_stock_sell_observations(data, [unknown], as_of_ms=6000)[0]
        assert q['candidate_stock_lot_ids'] == [current['stock_lot_id']]
        assert _affected(current, q)


def test_future_revision_is_conflict_evidence_not_future_economic_application():
    recorded = sale(4000, source_deal_id='d', futu_account_id='test-lx')
    data = rows([recorded])
    current = api.project_assigned_stock_lifecycle_from_rows(data, as_of_ms=6000)['assigned_stock_lots'][0]
    for stamp in (None, 7000):
        revised = {**recorded, 'shares': 40, 'symbol': 'FUTU', 'trade_time_ms': stamp}
        conflict = api.qualify_assigned_stock_sell_observations(data, [revised], as_of_ms=6000)[0]
        assert conflict['accepted_sale_conflict']
        assert conflict['accepted_sale_conflict_lot_ids'] == [current['stock_lot_id']]
        assert not conflict['resolved']
        assert _affected(current, conflict)
        assert current['shares_remaining'] == 0  # no future sale is applied
    distinct = {**recorded, 'source_deal_id': 'other', 'trade_time_ms': 7000}
    future = api.qualify_assigned_stock_sell_observations(data, [distinct], as_of_ms=6000)[0]
    assert not future['accepted_sale_conflict']


def test_report_requested_symbol_does_not_hide_identity_linked_revision(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from src.application.positions import assignment_period_report as report

    recorded = sale(4000, source_deal_id='d', futu_account_id='test-lx')
    data = rows([recorded])
    data['trade_events'] = [api.trade_event_application_payload(event) for event in data['trade_events']]
    monkeypatch.setattr(report.ledger_api, 'read_assigned_stock_query_inputs', lambda repo: data)
    captured = []
    revision = {**recorded, 'symbol': 'FUTU', 'shares': 40, 'trade_time_ms': 7000}

    def observations(*args, **kwargs):
        captured.append(kwargs['symbols'])
        return {'observations': [revision], 'coverage': 'complete', 'source_history': 'unknown'}

    monkeypatch.setattr(report, 'read_stock_sell_observations', observations)
    result = report.build_assignment_period_report(
        SimpleNamespace(path=tmp_path/'ledger.sqlite3'),
        {'assignment_year': 1970, 'symbol': 'NVDA', 'account': 'lx', 'refresh_quotes': False},
        cfg={'accounts': ['lx']}, repo_base=lambda: tmp_path, now_ms=lambda: 6000,
        refresh_assigned_stock_quotes=lambda *a, **k: None,
    )
    assert captured == [None]
    assert result['rows'][0]['quantity_status'] == 'pending'
    assert result['rows'][0]['stock_unrealized_pnl'] is None
    assert result['unresolved_stock_sales'][0]['symbol'] == 'FUTU'


@pytest.mark.parametrize('occurred_at', [None, 'invalid-time'], ids=['missing-time', 'invalid-time'])
@pytest.mark.parametrize('currency', ['USD', 'HKD'], ids=['consistent-currency', 'conflicting-currency'])
def test_unknown_sell_time_preserves_trusted_scope_despite_currency_conflict(tmp_path, occurred_at, currency):
    runtime = tmp_path / 'runtime'
    db = runtime / 'output_shared/state/option_positions.sqlite3'
    db.parent.mkdir(parents=True)
    payload = _sell()
    payload['currency'] = currency  # instrument_ref.currency remains USD
    if occurred_at is None:
        payload.pop('occurred_at_utc')
    else:
        payload['occurred_at_utc'] = occurred_at
    inbox = str(db) + '.trade_intake_inbox.sqlite3'
    _inbox(inbox, [(payload, 'unresolved')])
    observed = read_stock_sell_observations(
        inbox, futu_account_mapping={'test-lx': 'lx'}, accounts=['lx'],
    )['observations']
    assert len(observed) == 1
    assert observed[0]['trade_time_ms'] is None
    assert observed[0]['currency'] == currency
    assert ('invalid:currency:instrument_mismatch' in observed[0]['identity_errors']) == (currency == 'HKD')

    # The closed batch's confirmed sale is independent of the unknown fill:
    # it has no execution key that could trigger accepted-sale conflict handling.
    data = rows([sale(4000)])
    for name, scope in (
        ('same-scope', {}),
        ('other-account', {'account': 'sy'}),
        ('other-broker', {'broker': 'longbridge'}),
        ('other-symbol', {'underlying_symbol': 'FUTU'}),
    ):
        key = replace(_trade().contract_key, **scope)
        data['trade_events'].extend([
            _trade(event_id=name + '-open', lot_id=name + '-lot', contract_key=key).to_dict(),
            _assign_put(event_id=name + '-assignment', target_lot_id=name + '-lot', contract_key=key).to_dict(),
        ])
    lots = {lot['stock_lot_id']: lot for lot in
            api.project_assigned_stock_lifecycle_from_rows(data, as_of_ms=6000)['assigned_stock_lots']}
    assert len(lots) == 5
    assert lots['assigned-stock-assign-put']['shares_remaining'] == 0
    assert lots['assigned-stock-same-scope-assignment']['shares_remaining'] == 100
    qualified = api.qualify_assigned_stock_sell_observations(data, observed, as_of_ms=6000)[0]
    assert not qualified['resolved']
    assert not qualified['accepted_sale_conflict']
    assert qualified['accepted_sale_conflict_lot_ids'] == []
    assert qualified['currency'] == currency
    affected_ids = {'assigned-stock-assign-put', 'assigned-stock-same-scope-assignment'}
    assert set(qualified['candidate_stock_lot_ids']) == affected_ids
    for lot_id, lot in lots.items():
        assert _affected(lot, qualified) == (lot_id in affected_ids)
