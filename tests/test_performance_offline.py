from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
import hashlib
import json

import pytest

from domain.domain.ledger import ContractKey, TradeEvent
from domain.domain.performance import (
    OptionFeeCashEvent, PeriodRequest, calculate_option_performance,
    cashflow_input_digest, normalize_performance_period,
)
from src.application.performance.service import OptionPerformanceReadError, build_option_period_performance
from domain.domain.ledger.projection import project_trade_events
from domain.domain.performance.weighted_reducer import PerformanceReduction, reduce_option_performance


def ms(day):
    return int(datetime.fromisoformat(day + 'T00:00:00+08:00').timestamp() * 1000)


def event(identity='open', *, account='lx', broker='futu', at='2026-08-20', kind='open', target=None):
    return TradeEvent(
        event_id=identity, event_type=kind, event_time_ms=ms(at),
        contract_key=ContractKey.from_values(broker=broker, account=account, underlying_symbol='NVDA',
            option_type='put', strike=100, expiration_ymd='2026-09-30'),
        contracts=1, price=Decimal('2') if kind == 'open' else Decimal('3'), currency='USD',
        source='offline-test', multiplier=100, fees=Decimal('0'),
        lot_id=identity if kind == 'open' else None, target_lot_id=target,
        raw_payload={'side': 'sell' if kind == 'open' else 'buy',
                     'close_type': 'buy_to_close' if kind == 'close' else None,
                     'fee_provenance': {'basis': 'actual', 'amount': 0, 'source': 'archive'}},
    )


def period():
    return normalize_performance_period(PeriodRequest(period='month', month='2026-09'),
                                        report_now_ms=ms('2026-10-02'))


def evidence(items, *, available=None):
    return {('trade:' + item.event_id if isinstance(item, TradeEvent) else 'fee:' + item.fee_id): {
        'available_at_ms': available if available is not None else (
            item.event_time_ms if isinstance(item, TradeEvent) else item.effective_at_ms),
        'source': 'archive://test/captured-version', 'payload_sha256': cashflow_input_digest(item),
    } for item in items}


class Repo:
    def __init__(self, events):
        self.events = events

    def list_position_lots(self):
        raise AssertionError("performance must project events instead of reading lots")

    def list_trade_events(self):
        return [item.to_dict() for item in self.events]


@pytest.mark.parametrize('broker', ['futu', 'FUTU', '富途'])
def test_offline_and_live_share_period_and_legacy_metrics(broker):
    events = [event(), event('close', at='2026-09-05', kind='close', target='open'),
              event('sy', account='sy', at='2026-09-03')]
    offline = calculate_option_performance(events, period=period(), accounts=[' LX '], broker=broker)
    live = build_option_period_performance(Repo(events), period=period(), config_key='us',
        configured_accounts=['lx', 'sy'], account='lx', broker=broker, basis='opening_cohort')
    assert offline.bundle['period_option_net_cashflow']['by_currency']['USD']['total']['amount'] == -300
    cash = build_option_period_performance(Repo(events), period=period(), config_key='us',
        configured_accounts=['lx', 'sy'], account='lx', broker=broker, basis='cashflow')
    assert cash['period_option_net_cashflow']['by_currency']['USD']['total']['amount'] == -300
    for key in ('option_net_cashflow', 'option_return', 'sell_option_win_rate', 'buy_option_win_rate'):
        assert json.loads(json.dumps(offline.bundle[key], default=float)) == live[key]
    assert offline.bundle['cashflow_source']['visibility'] == 'corrected_snapshot'


@pytest.mark.parametrize('accounts', [[], [' '], 'lx', [None], [1]])
def test_offline_requires_explicit_nonempty_scope(accounts):
    with pytest.raises(ValueError, match='accounts'):
        calculate_option_performance([], period=period(), accounts=accounts)


def test_no_matching_broker_is_valid_empty_not_alias_failure():
    out = calculate_option_performance([event()], period=period(), accounts=['lx'], broker='ibkr')
    assert out.bundle['period_option_net_cashflow']['by_currency'] == {}


def test_duplicates_have_distinct_ingestion_contracts():
    opening = event(at='2026-09-01')
    result = calculate_option_performance([opening, opening], period=period(), accounts=['lx'])
    assert result.bundle['period_option_net_cashflow']['by_currency']['USD']['total']['amount'] == 200
    assert result.bundle['cashflow_source']['input_count'] == 1
    with pytest.raises(ValueError, match='conflicting'):
        calculate_option_performance([opening, replace(opening, price=Decimal('4'))], period=period(), accounts=['lx'])
    with pytest.raises(OptionPerformanceReadError) as caught:
        build_option_period_performance(Repo([opening, opening]), period=period(), config_key='us', configured_accounts=['lx'])
    assert caught.value.reason_codes == ('ledger_tuple_invalid',)


def test_visibility_requires_bound_frozen_record_and_correct_cutoff():
    opening = event(at='2026-09-01')
    cutoff = ms('2026-10-01')
    kwargs = dict(period=period(), accounts=['lx'], knowledge_cutoff_ms=cutoff)
    with pytest.raises(ValueError, match='every input'):
        calculate_option_performance([opening], **kwargs)
    valid = evidence([opening])
    result = calculate_option_performance([opening], **kwargs, input_evidence=valid)
    assert result.bundle['cashflow_source']['visibility'] == 'point_in_time_archive'
    changed = replace(opening, price=Decimal('4'))
    with pytest.raises(ValueError, match='mismatch'):
        calculate_option_performance([changed], **kwargs, input_evidence=valid)
    with pytest.raises(ValueError, match='not available'):
        calculate_option_performance([opening], **kwargs, input_evidence=evidence([opening], available=cutoff + 1))
    with pytest.raises(ValueError, match='extends beyond'):
        calculate_option_performance([opening], period=period(), accounts=['lx'], knowledge_cutoff_ms=cutoff - 2,
                                     input_evidence=valid)


@pytest.mark.parametrize('field', ['fee', 'fx'])
def test_late_fee_or_fx_observation_cannot_hide_under_old_trade_time(field):
    opening = event(at='2026-09-01')
    raw = deepcopy(opening.raw_payload)
    if field == 'fee':
        raw['fee_provenance']['provider_observed_at_ms'] = ms('2026-10-03')
    else:
        raw['cash_conversions'] = {'option_trade_cash_gross': {'observed_at_ms': ms('2026-10-03')}}
    opening = replace(opening, raw_payload=raw)
    with pytest.raises(ValueError, match='not available'):
        calculate_option_performance([opening], period=period(), accounts=['lx'],
            knowledge_cutoff_ms=ms('2026-10-01'), input_evidence=evidence([opening]))


def test_late_fee_revision_restates_original_period_without_mutating_earlier_snapshot():
    opening = event(at='2026-09-01')
    original = deepcopy(opening.to_dict())
    before = calculate_option_performance([opening], period=period(), accounts=['lx'],
        knowledge_cutoff_ms=ms('2026-10-01'), input_evidence=evidence([opening]))
    fee = OptionFeeCashEvent(fee_id='fee-correction', source_event_id='open', effective_at_ms=opening.event_time_ms,
        currency='USD', amount=Decimal('-3'), basis='actual', source='archive://fee', replaces_attached_fee=True)
    after = calculate_option_performance([opening], period=period(), accounts=['lx'], fee_cash_events=[fee],
        knowledge_cutoff_ms=ms('2026-10-04'), input_evidence=evidence([opening, fee], available=ms('2026-10-03')))
    assert before.bundle['period_option_net_cashflow']['by_currency']['USD']['total']['amount'] == 200
    assert after.bundle['period_option_net_cashflow']['by_currency']['USD']['total']['amount'] == 197
    assert before.bundle['cashflow_source']['snapshot_hash'] != after.bundle['cashflow_source']['snapshot_hash']
    assert opening.to_dict() == original
    assert before.bundle['option_return'] == after.bundle['option_return']
    with pytest.raises(ValueError, match='not available'):
        calculate_option_performance([opening], period=period(), accounts=['lx'], fee_cash_events=[fee],
            knowledge_cutoff_ms=ms('2026-10-01'), input_evidence=evidence([opening, fee], available=ms('2026-10-03')))


def test_future_control_is_not_admitted_to_earlier_archive():
    opening = event(at='2026-09-01')
    void = replace(opening, event_id='void', event_type='void', event_time_ms=ms('2026-10-03'),
                   target_event_id=opening.event_id, lot_id=None, contracts=0)
    with pytest.raises(ValueError, match='not available'):
        calculate_option_performance([opening, void], period=period(), accounts=['lx'],
            knowledge_cutoff_ms=ms('2026-10-01'), input_evidence=evidence([opening, void]))
    later = calculate_option_performance([opening, void], period=period(), accounts=['lx'])
    assert later.bundle['period_option_net_cashflow']['by_currency'] == {}


def test_offline_calculation_does_not_read_io(monkeypatch):
    import builtins
    import socket
    import sqlite3

    def forbidden(*args, **kwargs):
        raise AssertionError('offline calculation attempted I/O')

    opening = event(at='2026-09-01')
    window = period()
    monkeypatch.setattr(builtins, 'open', forbidden)
    monkeypatch.setattr(socket, 'socket', forbidden)
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    result = calculate_option_performance([opening], period=window, accounts=['lx'])
    assert result.bundle['period_option_net_cashflow']['by_currency']['USD']['total']['amount'] == 200


def test_adjusted_effective_time_must_be_visible_at_cutoff():
    opening = event(at='2026-09-01')
    opening = replace(opening, contract_key=replace(opening.contract_key, expiration_ymd='2026-12-31'))
    for adjusted_day, rejected in [('2026-10-02', True), ('2026-09-03', False)]:
        adjustment = replace(opening, event_id='adjust', event_type='adjust',
            event_time_ms=ms('2026-09-02'), lot_id=None, target_lot_id='open', contracts=0,
            raw_payload={'patch': {'opened_at': ms(adjusted_day)}})
        inputs = [opening, adjustment]
        kwargs = dict(period=period(), accounts=['lx'], knowledge_cutoff_ms=ms('2026-10-01'),
                      input_evidence=evidence(inputs))
        if rejected:
            with pytest.raises(ValueError, match='effective cash event.*cutoff'):
                calculate_option_performance(inputs, **kwargs)
        else:
            result = calculate_option_performance(inputs, **kwargs)
            assert result.bundle['period_option_net_cashflow']['by_currency']['USD']['total']['amount'] == 200


def test_fx_quote_time_must_not_exceed_archived_availability_for_trade_or_fee():
    from domain.domain.performance.cash_conversion import cash_conversion_id, cash_conversion_identity

    opening = replace(event(at='2026-09-30'), event_time_ms=ms('2026-09-30') + 12 * 3600000)
    at = opening.event_time_ms
    for fee_input in (False, True):
        fee = OptionFeeCashEvent('charge', 'open', at, 'USD', Decimal('-2'), 'actual', 'archive')
        for future in (True, False):
            identity = cash_conversion_identity(
                cash_fact_id=fee.fact_id if fee_input else 'option_trade_cash_gross:open',
                native_amount=fee.amount if fee_input else 200, native_currency='USD', fx_rate=7,
                amount_cny=-14 if fee_input else 1400, rate_source_id='archived-fx', effective_at_ms=at,
            )
            conversion = {**identity, 'schema_version': 'cash_conversion.v1', 'status': 'observed',
                'quote_currency': 'CNY', 'method': 'booking_fx_snapshot', 'rate_source': 'fixture',
                'observed_at_ms': at, 'rate_timestamp': '2026-10-01T00:00:00+08:00' if future
                else '2026-09-30T12:00:00+08:00', 'conversion_id': cash_conversion_id(identity)}
            trade = opening if fee_input else replace(opening, raw_payload={**opening.raw_payload,
                'cash_conversions': {'option_trade_cash_gross': conversion}})
            fees = [replace(fee, cash_conversion=conversion)] if fee_input else []
            kwargs = dict(period=period(), accounts=['lx'], fee_cash_events=fees,
                          knowledge_cutoff_ms=ms('2026-10-01') - 1,
                          input_evidence=evidence([trade, *fees], available=at))
            if future:
                with pytest.raises(ValueError, match='not available'):
                    calculate_option_performance([trade], **kwargs)
            else:
                result = calculate_option_performance([trade], **kwargs)
                fact = next(f for f in result.cashflow_facts if f['fact_id'] == identity['cash_fact_id'])
                assert fact['cny_amount'] == (-14 if fee_input else 1400)


# Characterization of the frozen offline boundary. Expected economics come from
# the existing owners, not a second calculator. Equality checks every field of
# PerformanceReduction (including facts, diagnostics, breakdowns and cash facts).
def _expected_offline_reduction(trades, fees=(), *, accounts=('lx',), broker=None,
                                fee_mode='actual', cutoff=None, archive=None, window=None):
    window = period() if window is None else window
    reduced = reduce_option_performance(
        project_trade_events(sorted(deepcopy(trades), key=lambda item: item.event_id)),
        period=window, accounts=accounts, broker=broker,
        fee_cash_events=tuple(sorted(deepcopy(fees), key=lambda item: item.fee_id)), fee_mode=fee_mode,
    )
    records = {**{'trade:' + item.event_id: item.to_dict() for item in trades},
               **{'fee:' + item.fee_id: item.to_dict() for item in fees}}
    # Deliberately independent of offline._digest and its result-source wrapper.
    payload = json.dumps({'records': records, 'input_evidence': archive}, ensure_ascii=False,
                         sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return replace(reduced, bundle={**reduced.bundle, 'cashflow_source': {
        'schema_version': 'option_performance.inputs.v1',
        'snapshot_hash': hashlib.sha256(payload).hexdigest(),
        'visibility': 'corrected_snapshot' if cutoff is None else 'point_in_time_archive',
        'knowledge_cutoff_ms': cutoff, 'input_count': len(records),
    }})


@pytest.mark.parametrize('archived', [False, True], ids=['corrected', 'archive'])
@pytest.mark.parametrize('fee_mode', ['actual', 'simulated'])
@pytest.mark.parametrize('accounts,broker,normalized_accounts,normalized_broker', [
    ([' LX ', 'lx'], 'FUTU', ('lx',), '富途'),
    (['SY', ' LX ', 'sy'], None, ('lx', 'sy'), None),
    (['absent'], None, ('absent',), None),
    (['lx'], 'ibkr', ('lx',), 'ibkr'),
], ids=['normalized', 'aggregate', 'empty-account', 'empty-broker'])
def test_characterization_complete_reduction_and_source(
    archived, fee_mode, accounts, broker, normalized_accounts, normalized_broker,
):
    trades = [event('prior'), event('close', kind='close', at='2026-09-05', target='prior'),
              event('open', at='2026-09-01'), event('foreign-account', account='sy', at='2026-09-02'),
              event('foreign-broker', broker='longbridge', at='2026-09-03')]
    # A trade and fee may share an ID; their namespaces remain distinct.
    fees = [OptionFeeCashEvent('open', 'open', ms('2026-09-01'), 'USD', Decimal('-3'),
                              'actual', 'archive://replacement', replaces_attached_fee=True),
            OptionFeeCashEvent('charge', 'prior', ms('2026-09-06'), 'USD', Decimal('-2'),
                              'estimated', 'archive://estimate'),
            OptionFeeCashEvent('refund', 'close', ms('2026-09-07'), 'USD', Decimal('1'),
                              'actual', 'archive://refund')]
    cutoff = ms('2026-10-01') - 1 if archived else None
    archive = evidence([*trades, *fees]) if archived else None
    before = deepcopy((trades, fees, accounts, archive))
    expected = _expected_offline_reduction(trades, fees, accounts=normalized_accounts,
        broker=normalized_broker, fee_mode=fee_mode, cutoff=cutoff, archive=archive)
    # One-shot, reversed iterables and exact repeats must preserve all results.
    result = calculate_option_performance(iter([*reversed(trades), deepcopy(trades[0])]),
        period=period(), accounts=iter(accounts), broker=broker,
        fee_cash_events=iter([*reversed(fees), deepcopy(fees[0])]), fee_mode=fee_mode,
        knowledge_cutoff_ms=cutoff, input_evidence=archive)
    assert type(result) is PerformanceReduction
    assert result == expected
    assert (trades, fees, accounts, archive) == before
    assert result.bundle['cashflow_source']['input_count'] == 8
    if normalized_accounts == ('lx',) and normalized_broker == '富途':
        cash = result.bundle['period_option_net_cashflow']['by_currency']['USD']
        assert cash['gross']['amount'] == -100
        assert cash['total']['amount'] == (Decimal('-104') if fee_mode == 'simulated' else None)
        assert len(result.facts) == 1  # prior opening contributes only period cash
        assert result.bundle['option_net_cashflow']['by_currency']['USD']['total']['amount'] == 200
    if accounts == ['absent'] or broker == 'ibkr':
        assert result.facts == result.cashflow_facts == result.diagnostics == ()


@pytest.mark.parametrize('archived', [False, True], ids=['corrected', 'archive'])
def test_characterization_empty_snapshot(archived):
    cutoff = ms('2026-10-01') - 1 if archived else None
    archive = {} if archived else None
    result = calculate_option_performance([], period=period(), accounts=['lx'],
        knowledge_cutoff_ms=cutoff, input_evidence=archive)
    assert result == _expected_offline_reduction([], cutoff=cutoff, archive=archive)
    assert result.bundle['cashflow_source']['input_count'] == 0
    assert result.bundle['status'] == 'observed'


@pytest.mark.parametrize('kind', ['void', 'adjust', 'partial-error', 'warning'])
def test_characterization_controls_and_admitted_diagnostics(kind):
    opening = event(at='2026-09-01')
    if kind == 'void':
        control = replace(opening, event_id='control', event_type='void', contracts=0, lot_id=None,
                          event_time_ms=ms('2026-09-02'), target_event_id='open')
    elif kind in ('adjust', 'warning'):
        control = replace(opening, event_id='control', event_type='adjust', contracts=0, lot_id=None,
            event_time_ms=ms('2026-09-02'), target_lot_id='open',
            raw_payload={'patch': {'opened_at': ms('2026-09-03') if kind == 'adjust' else 0}})
    else:
        control = replace(event('control', kind='close', at='2026-09-02', target='open'), multiplier=200)
    trades = [opening, control]
    result = calculate_option_performance(reversed(trades), period=period(), accounts=['lx'])
    assert result == _expected_offline_reduction(trades)
    if kind == 'void':
        assert result.facts == result.cashflow_facts == ()
    elif kind == 'adjust':
        assert result.facts[0].opened_at_ms == ms('2026-09-03')
        assert {item['effective_at_ms'] for item in result.cashflow_facts} == {ms('2026-09-03')}
    elif kind == 'partial-error':
        assert any(item.code == 'target_economic_units_mismatch' and item.severity == 'error'
                   for item in result.diagnostics)
    else:
        assert any(item.code == 'economic_adjust_invalid' and item.severity == 'warning'
                   for item in result.diagnostics)


@pytest.mark.parametrize('bad_account,bad_broker,rejected', [
    ('lx', '富途', True), ('sy', '富途', False), ('lx', '长桥', False),
    ('', '富途', True), ('lx', '', True), ('', '', True),
    ('', '长桥', False), ('sy', '', False),
], ids=['in-scope', 'foreign-account', 'foreign-broker', 'unknown-account', 'unknown-broker',
        'unknown-both', 'unknown-account-foreign-broker', 'foreign-account-unknown-broker'])
def test_characterization_projection_rejection_is_scoped(bad_account, bad_broker, rejected):
    opening = event(at='2026-09-01')
    # Direct dataclass construction can retain incomplete historical identity.
    # The actual projector must fail closed when a corrupt control cannot be scoped.
    corrupt = replace(opening, event_id='bad', event_type='void', contracts=0, lot_id=None,
        target_event_id='absent', event_time_ms=ms('2026-09-02'),
        contract_key=replace(opening.contract_key, account=bad_account, broker=bad_broker))
    trades = [corrupt, opening]
    if rejected:
        with pytest.raises(ValueError) as caught:
            calculate_option_performance(trades, period=period(), accounts=[' LX '], broker='FUTU')
        assert type(caught.value) is ValueError
        assert str(caught.value) == 'invalid frozen ledger projection'
    else:
        result = calculate_option_performance(trades, period=period(), accounts=[' LX '], broker='FUTU')
        assert result == _expected_offline_reduction(trades, broker='富途')
        assert result.diagnostics == ()
        assert result.bundle['cashflow_source']['input_count'] == 2


@pytest.mark.parametrize('foreign_dimension', ['account', 'broker'])
@pytest.mark.parametrize('input_kind', ['trade', 'fee'])
@pytest.mark.parametrize('damage', ['missing', 'payload', 'late'])
def test_characterization_archive_validates_out_of_scope_inputs(foreign_dimension, input_kind, damage):
    opening = event(at='2026-09-01')
    foreign = event('foreign', at='2026-09-02',
                    **({'account': 'sy'} if foreign_dimension == 'account' else {'broker': 'longbridge'}))
    fee = OptionFeeCashEvent('foreign', 'foreign', ms('2026-09-03'), 'USD', Decimal('-1'),
                            'actual', 'archive://foreign')
    trades, fees = [opening, foreign], [fee]
    cutoff = ms('2026-10-01') - 1
    archive = evidence([*trades, *fees])
    key = input_kind + ':foreign'
    if damage == 'missing':
        del archive[key]
        message = 'availability evidence is required for every input'
    elif damage == 'payload':
        archive[key]['payload_sha256'] = 'mismatched'
        message = f'availability evidence payload mismatch: {key}'
    else:
        archive[key]['available_at_ms'] = cutoff + 1
        message = f'input was not available by the declared cutoff: {key}'
    # Projection admission would ignore the foreign scope, but archive validation cannot.
    with pytest.raises(ValueError) as caught:
        calculate_option_performance(trades, period=period(), accounts=['lx'], broker='futu',
            fee_cash_events=fees, knowledge_cutoff_ms=cutoff, input_evidence=archive)
    assert type(caught.value) is ValueError
    assert str(caught.value) == message


@pytest.mark.parametrize('case,message', [
    ('accounts-string', 'accounts must be an explicit nonempty collection'),
    ('accounts-bytes', 'accounts must be an explicit nonempty collection'),
    ('accounts-empty', 'accounts must contain nonblank account names'),
    ('accounts-member', 'accounts must contain nonblank account names'),
    ('broker-blank', 'broker must be a nonblank name'),
    ('broker-type', 'broker must be a nonblank name'),
    ('trade-type', 'trade input has an invalid type'),
    ('trade-identity', 'trade identity is required'),
    ('trade-conflict', 'conflicting input versions: trade:open'),
    ('fee-type', 'fee input has an invalid type'),
    ('fee-conflict', 'conflicting input versions: fee:charge'),
    ('evidence-without-cutoff', 'input_evidence requires knowledge_cutoff_ms'),
    ('cutoff-type', 'knowledge_cutoff_ms must be a positive integer timestamp'),
    ('period-end', 'period extends beyond knowledge cutoff'),
    ('evidence-keys', 'availability evidence is required for every input'),
    ('evidence-fields', 'invalid availability evidence: trade:open'),
    ('available-type', 'available_at_ms must be a positive integer timestamp'),
    ('source', 'archive source is required: trade:open'),
    ('digest', 'availability evidence payload mismatch: trade:open'),
    ('time', 'input was not available by the declared cutoff: trade:open'),
    ('archive-before-projection', 'availability evidence payload mismatch: trade:open'),
    ('projection-before-reducer', 'invalid frozen ledger projection'),
    ('period-before-mode', 'period must be a nonnegative half-open window with positive duration'),
    ('mode-before-fee-link', 'fee_mode must be actual or simulated'),
])
def test_characterization_validation_precedence(case, message):
    opening = event(at='2026-09-01')
    fee = OptionFeeCashEvent('charge', 'open', opening.event_time_ms, 'USD', Decimal('-1'), 'actual', 'archive')
    archive = evidence([opening])
    kwargs = dict(events=[opening], period=period(), accounts=['lx'],
                  knowledge_cutoff_ms=ms('2026-10-01'), input_evidence=archive)
    if case.startswith('accounts-'):
        kwargs.update(accounts={'accounts-string': 'lx', 'accounts-bytes': b'lx',
                                'accounts-empty': [], 'accounts-member': ['lx', None]}[case], broker=' ', events=[{}])
    elif case.startswith('broker-'):
        kwargs.update(broker=' ' if case == 'broker-blank' else 1, events=[{}])
    elif case.startswith('trade-'):
        invalid = {'trade-type': {}, 'trade-identity': replace(opening, event_id=''),
                   'trade-conflict': replace(opening, price=Decimal('4'))}[case]
        kwargs.update(events=[opening, invalid], fee_cash_events=[{}], knowledge_cutoff_ms=False)
    elif case.startswith('fee-'):
        kwargs.update(fee_cash_events=[opening] if case == 'fee-type'
                      else [fee, replace(fee, amount=Decimal('-2'))], knowledge_cutoff_ms=False)
    elif case == 'evidence-without-cutoff':
        kwargs.update(knowledge_cutoff_ms=None, input_evidence={})
    elif case == 'cutoff-type':
        kwargs.update(knowledge_cutoff_ms=True, input_evidence=None)
    elif case == 'period-end':
        kwargs.update(knowledge_cutoff_ms=ms('2026-10-01') - 2, input_evidence=None)
    elif case == 'evidence-keys':
        kwargs['input_evidence'] = {'extra': {}}
    elif case == 'evidence-fields':
        archive['trade:open'] = {'available_at_ms': False}
    elif case == 'available-type':
        archive['trade:open'].update(available_at_ms=True, source='', payload_sha256='bad')
    elif case == 'source':
        archive['trade:open'].update(source=' ', payload_sha256='bad', available_at_ms=1)
    elif case in ('digest', 'archive-before-projection'):
        if case == 'archive-before-projection':
            kwargs['events'] = [replace(opening, event_type='unsupported')]
        archive['trade:open'].update(payload_sha256='bad', available_at_ms=1)
    elif case == 'time':
        # Invalid effective/available time wins without even parsing observations.
        opening.raw_payload['fee_provenance']['observed_at_ms'] = False
        kwargs['input_evidence'] = evidence([opening], available=1)
    elif case == 'projection-before-reducer':
        broken = replace(opening, event_type='unsupported')
        kwargs.update(events=[broken], input_evidence=evidence([broken]), fee_mode='invalid',
                      period=replace(period(), effective_start_at_ms=-1))
    elif case == 'period-before-mode':
        kwargs.update(period=replace(period(), effective_start_at_ms=-1), fee_mode='invalid')
    else:
        kwargs.update(fee_mode='invalid', fee_cash_events=[replace(fee, source_event_id='absent')],
                      input_evidence=evidence([opening, replace(fee, source_event_id='absent')]))
    with pytest.raises(ValueError) as caught:
        calculate_option_performance(**kwargs)
    assert type(caught.value) is ValueError
    assert str(caught.value) == message


def test_characterization_deepcopy_and_sorted_owner_inputs(monkeypatch):
    from domain.domain.performance import offline

    trades = [event('z', at='2026-09-01'), event('a', at='2026-09-01')]
    fees = [OptionFeeCashEvent(name, name, ms('2026-09-01'), 'USD', Decimal('-1'), 'actual', 'archive',
        cash_conversion={'observed_at_ms': ms('2026-09-01'), 'nested': {'label': 'original'}})
        for name in ('z', 'a')]
    archive = evidence([*trades, *fees])
    cutoff = ms('2026-10-01')
    expected = _expected_offline_reduction(trades, fees, accounts=('lx', 'sy'), broker='富途',
                                          cutoff=cutoff, archive=archive)
    owner_calls = []

    def project(copied_trades):
        owner_calls.append('project')
        assert [item.event_id for item in copied_trades] == ['a', 'z']
        for copied, original in zip(copied_trades, reversed(trades)):
            assert copied is not original
            assert copied.raw_payload['fee_provenance'] is not original.raw_payload['fee_provenance']
        # Deterministic caller mutation after the snapshot has been captured.
        # Real projection/reduction still run; neither owner is replaced by a fake result.
        for original in trades:
            original.raw_payload['fee_provenance']['amount'] = 1000
        for original in fees:
            original.cash_conversion['nested']['label'] = 'caller-mutated'
        for entry in archive.values():
            entry['source'] = 'archive://caller-mutated'
        return project_trade_events(copied_trades)

    def reduce(projection, **kwargs):
        owner_calls.append('reduce')
        assert kwargs['accounts'] == ('lx', 'sy')
        assert kwargs['broker'] == '富途'
        copied_fees = kwargs['fee_cash_events']
        assert type(copied_fees) is tuple
        assert [item.fee_id for item in copied_fees] == ['a', 'z']
        for copied, original in zip(copied_fees, reversed(fees)):
            assert copied is not original
            assert copied.cash_conversion['nested'] == {'label': 'original'}
            assert copied.cash_conversion['nested'] is not original.cash_conversion['nested']
        return reduce_option_performance(projection, **kwargs)

    monkeypatch.setattr(offline, 'project_trade_events', project)
    monkeypatch.setattr(offline, 'reduce_option_performance', reduce)
    result = calculate_option_performance(iter(trades), period=period(), accounts=iter(['SY', ' LX ', 'sy']),
        broker='FUTU', fee_cash_events=iter(fees), knowledge_cutoff_ms=cutoff, input_evidence=archive)
    assert owner_calls == ['project', 'reduce']
    assert result == expected


@pytest.mark.parametrize('input_kind', ['trade', 'fee'])
@pytest.mark.parametrize('reverse', [False, True], ids=['caller-z-first', 'caller-a-first'])
def test_characterization_archive_checks_caller_order_before_sorting(input_kind, reverse):
    trades = [event('z', at='2026-09-01'), event('a', at='2026-09-01')]
    fees = [OptionFeeCashEvent(name, name, ms('2026-09-01'), 'USD', Decimal('-1'), 'actual', 'archive')
            for name in ('z', 'a')]
    archive = evidence([*trades, *fees])
    for key in archive:
        if key.startswith(input_kind + ':'):
            archive[key]['payload_sha256'] = 'bad'
    if reverse:
        trades.reverse()
        fees.reverse()
    with pytest.raises(ValueError) as caught:
        calculate_option_performance(trades, period=period(), accounts=['lx'], fee_cash_events=fees,
            knowledge_cutoff_ms=ms('2026-10-01'), input_evidence=archive)
    first = 'a' if reverse else 'z'
    assert type(caught.value) is ValueError
    assert str(caught.value) == f'availability evidence payload mismatch: {input_kind}:{first}'


def test_characterization_trade_archive_checks_precede_fee_archive_checks():
    opening = event('z', at='2026-09-01')
    fee = OptionFeeCashEvent('a', 'z', opening.event_time_ms, 'USD', Decimal('-1'), 'actual', 'archive')
    archive = evidence([fee, opening])  # evidence order and lexical order both put the fee first
    for entry in archive.values():
        entry['payload_sha256'] = 'bad'
    with pytest.raises(ValueError) as caught:
        calculate_option_performance([opening], period=period(), accounts=['lx'], fee_cash_events=[fee],
            knowledge_cutoff_ms=ms('2026-10-01'), input_evidence=archive)
    assert type(caught.value) is ValueError
    assert str(caught.value) == 'availability evidence payload mismatch: trade:z'


@pytest.mark.parametrize('reverse', [False, True])
def test_characterization_reducer_receives_fees_in_identity_order(reverse):
    fees = [OptionFeeCashEvent(name, 'absent', ms('2026-09-01'), 'USD', Decimal('-1'), 'actual', 'archive')
            for name in ('z', 'a')]
    if reverse:
        fees.reverse()
    with pytest.raises(ValueError) as caught:
        calculate_option_performance([], period=period(), accounts=['lx'], fee_cash_events=fees)
    assert type(caught.value) is ValueError
    assert str(caught.value) == 'fee must link to an effective option trade: a'


@pytest.mark.parametrize('cutoff', [0, -1, False, 1.5, '1'])
def test_characterization_cutoff_requires_positive_strict_integer(cutoff):
    with pytest.raises(ValueError) as caught:
        calculate_option_performance([], period=period(), accounts=['lx'], knowledge_cutoff_ms=cutoff,
                                     input_evidence={})
    assert type(caught.value) is ValueError
    assert str(caught.value) == 'knowledge_cutoff_ms must be a positive integer timestamp'


@pytest.mark.parametrize('case,message', [
    ('outer-not-mapping', 'availability evidence is required for every input'),
    ('entry-not-mapping', 'invalid availability evidence: trade:open'),
    ('entry-extra-field', 'invalid availability evidence: trade:open'),
    ('available-zero', 'available_at_ms must be a positive integer timestamp'),
    ('available-string', 'available_at_ms must be a positive integer timestamp'),
    ('source-not-string', 'archive source is required: trade:open'),
    ('effective-zero', 'input was not available by the declared cutoff: trade:open'),
])
def test_characterization_archive_entry_shapes_and_times(case, message):
    opening = event(at='2026-09-01')
    if case == 'effective-zero':
        opening = replace(opening, event_time_ms=0)
    archive = evidence([opening])
    if case == 'outer-not-mapping':
        archive = list(archive)
    elif case == 'entry-not-mapping':
        archive['trade:open'] = []
    elif case == 'entry-extra-field':
        archive['trade:open']['unexpected'] = True
    elif case == 'available-zero':
        archive['trade:open']['available_at_ms'] = 0
    elif case == 'available-string':
        archive['trade:open']['available_at_ms'] = str(opening.event_time_ms)
    elif case == 'source-not-string':
        archive['trade:open']['source'] = 1
    else:
        archive['trade:open']['available_at_ms'] = 1
    with pytest.raises(ValueError) as caught:
        calculate_option_performance([opening], period=period(), accounts=['lx'],
            knowledge_cutoff_ms=ms('2026-10-01'), input_evidence=archive)
    assert type(caught.value) is ValueError
    assert str(caught.value) == message


@pytest.mark.parametrize('location', ['trade-fee', 'trade-fx', 'fee-fx'])
@pytest.mark.parametrize('field', ['observed_at_ms', 'provider_observed_at_ms', 'rate_observed_at_ms', 'rate_timestamp'])
@pytest.mark.parametrize('timing', ['at-availability', 'after-availability', 'invalid'])
def test_characterization_observation_time_validation(location, field, timing):
    opening = event(at='2026-09-01')
    at = opening.event_time_ms
    value = {'at-availability': at, 'after-availability': at + 1, 'invalid': False}[timing]
    if field == 'rate_timestamp':
        value = {'at-availability': '2026-09-01T00:00:00+08:00',
                 'after-availability': '2026-09-01T00:00:00.001+08:00', 'invalid': 'not-a-date'}[timing]
    fees = []
    if location == 'trade-fee':
        opening.raw_payload['fee_provenance'][field] = value
    elif location == 'trade-fx':
        opening.raw_payload['cash_conversions'] = {'option_trade_cash_gross': {field: value}}
    else:
        fees = [OptionFeeCashEvent('charge', 'open', at, 'USD', Decimal('-1'), 'actual', 'archive',
                                  cash_conversion={field: value})]
    archive = evidence([opening, *fees])
    cutoff = ms('2026-10-01')
    if timing == 'at-availability':
        result = calculate_option_performance([opening], period=period(), accounts=['lx'], fee_cash_events=fees,
            knowledge_cutoff_ms=cutoff, input_evidence=archive)
        assert result == _expected_offline_reduction([opening], fees, cutoff=cutoff, archive=archive)
    else:
        with pytest.raises(ValueError) as caught:
            calculate_option_performance([opening], period=period(), accounts=['lx'], fee_cash_events=fees,
                knowledge_cutoff_ms=cutoff, input_evidence=archive)
        key = 'fee:charge' if location == 'fee-fx' else 'trade:open'
        message = (f'{field} must be a positive integer timestamp' if timing == 'invalid'
                   else f'input was not available by the declared cutoff: {key}')
        assert type(caught.value) is ValueError
        assert str(caught.value) == message


@pytest.mark.parametrize('foreign_dimension', ['account', 'broker'])
def test_characterization_adjusted_cutoff_is_global_before_scoped_admission(foreign_dimension):
    foreign = event('foreign', at='2026-09-01',
                    **({'account': 'sy'} if foreign_dimension == 'account' else {'broker': 'longbridge'}))
    foreign = replace(foreign, contract_key=replace(foreign.contract_key, expiration_ymd='2026-12-31'))
    adjustment = replace(foreign, event_id='adjust', event_type='adjust', contracts=0, lot_id=None,
        target_lot_id='foreign', event_time_ms=ms('2026-09-02'),
        raw_payload={'patch': {'opened_at': ms('2026-10-02')}})
    # An independent in-scope error competes with the adjusted effective-time error.
    corrupt = replace(event('bad', at='2026-09-03'), event_type='void', contracts=0, lot_id=None,
                      target_event_id='absent')
    trades = [foreign, adjustment, corrupt]
    with pytest.raises(ValueError) as caught:
        calculate_option_performance(trades, period=period(), accounts=['lx'], broker='futu',
            knowledge_cutoff_ms=ms('2026-10-01'), input_evidence=evidence(trades))
    assert type(caught.value) is ValueError
    assert str(caught.value) == 'effective cash event was not available by the declared cutoff'


@pytest.mark.parametrize('argument', ['accounts', 'events', 'fee_cash_events'])
def test_characterization_noniterable_inputs_preserve_type_error(argument):
    kwargs = dict(events=[], period=period(), accounts=['lx'], fee_cash_events=())
    kwargs[argument] = None
    with pytest.raises(TypeError) as caught:
        calculate_option_performance(**kwargs)
    assert type(caught.value) is TypeError
    assert str(caught.value) == "'NoneType' object is not iterable"


@pytest.mark.parametrize('input_kind', ['trade', 'fee'])
@pytest.mark.parametrize('changed_field', ['source', 'nested-evidence'])
def test_characterization_duplicate_versions_bind_nonfinancial_payload(input_kind, changed_field):
    opening = event('foreign', at='2026-09-01', account='sy')
    fee = OptionFeeCashEvent('foreign', 'foreign', opening.event_time_ms, 'USD', Decimal('-1'),
                            'actual', 'archive', cash_conversion={'note': {'version': 'original'}})
    if input_kind == 'trade':
        changed = replace(opening, source='different-source') if changed_field == 'source' else replace(
            opening, raw_payload={**opening.raw_payload, 'archive_note': {'version': 'different'}})
        trades, fees = [opening, changed], [fee]
    else:
        changed = replace(fee, source='different-source') if changed_field == 'source' else replace(
            fee, cash_conversion={'note': {'version': 'different'}})
        trades, fees = [opening], [fee, changed]
    # Even financially identical, out-of-scope versions must conflict before archive checks.
    with pytest.raises(ValueError) as caught:
        calculate_option_performance(trades, period=period(), accounts=['lx'], fee_cash_events=fees,
            knowledge_cutoff_ms=ms('2026-10-01'), input_evidence={})
    assert type(caught.value) is ValueError
    assert str(caught.value) == f'conflicting input versions: {input_kind}:foreign'


def test_characterization_voided_records_still_require_archive_evidence():
    opening = event(at='2026-09-01')
    void = replace(opening, event_id='void', event_type='void', contracts=0, lot_id=None,
                   target_event_id='open', event_time_ms=ms('2026-09-02'))
    trades = [opening, void]
    archive = evidence(trades)
    cutoff = ms('2026-10-01')
    complete = calculate_option_performance(trades, period=period(), accounts=['lx'],
        knowledge_cutoff_ms=cutoff, input_evidence=archive)
    assert complete == _expected_offline_reduction(trades, cutoff=cutoff, archive=archive)
    assert complete.facts == complete.cashflow_facts == ()
    assert complete.bundle['cashflow_source']['input_count'] == 2
    archive['trade:open']['payload_sha256'] = 'mismatched'
    with pytest.raises(ValueError) as caught:
        calculate_option_performance(trades, period=period(), accounts=['lx'],
            knowledge_cutoff_ms=cutoff, input_evidence=archive)
    assert type(caught.value) is ValueError
    assert str(caught.value) == 'availability evidence payload mismatch: trade:open'
