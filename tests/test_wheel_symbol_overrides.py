"""Offline regressions for independent Wheel symbol policy overlays."""
from copy import deepcopy
import pytest
from domain.domain.wheel import config as wheel


def test_same_round_hk_cc_and_csp_are_independent():
    raw = {"call": {"min_annualized_net_premium_return": .10},
           "overrides": {"0700.HK": {"call": {"min_annualized_net_premium_return": .05}}}}
    before = deepcopy(raw)
    policies = {symbol: wheel.resolve_wheel_symbol_policy(raw, symbol=symbol, direction="call")
                for symbol in ("0700.HK", "3690.HK")}
    assert .07 >= policies["0700.HK"]["min_annualized_net_premium_return"]
    assert .07 < policies["3690.HK"]["min_annualized_net_premium_return"]
    assert wheel.resolve_wheel_symbol_policy(raw, symbol="0700.HK", direction="put") == wheel.WHEEL_PUT_DEFAULTS
    assert raw == before


@pytest.mark.parametrize('direction', ['call', 'put'])
def test_sparse_inheritance_zero_clear_and_legacy(direction):
    raw = {direction: {'min_dte': 15, 'max_dte': 40}, 'overrides': {'腾讯': {direction: {'min_volume': 0}}}}
    assert wheel.resolve_wheel_symbol_policy(raw, symbol='00700.HK', direction=direction)['min_volume'] == 0
    raw[direction]['max_dte'] = 50
    assert wheel.resolve_wheel_symbol_policy(raw, symbol='0700.HK', direction=direction)['max_dte'] == 50
    raw['overrides']['腾讯'][direction].clear()
    assert 'overrides' not in wheel.materialize_wheel_config(raw)
    assert wheel.resolve_wheel_symbol_policy({'min_dte': 35}, symbol='NVDA', direction='put')['min_dte'] == 7


@pytest.mark.parametrize('raw', [None, False, {700: {}}, {'腾讯': None}, {'腾讯': {'call': None}},
    {'腾讯': {'call': False}}, {'腾讯': {'call': {'min_volume': None}}},
    {'腾讯': {'call': {'min_volume': False}}}, {'腾讯': {'other': {}}},
    {'腾讯': {'call': {'unknown': 1}}}, {'0700.HK': {}, '腾讯': {}},
    {'0700.HK': {}, 'NVDA': {}}, {'SH.600519': {}}, {'not valid!': {}}])
def test_invalid_overrides_rejected(raw):
    with pytest.raises(ValueError):
        wheel.normalize_wheel_overrides(raw)


def test_empty_hashes_unchanged_and_nonempty_drifts():
    from src.application.opening_candidate_snapshot import strategy_policy_hash
    from src.application.wheel.workflows import _activation_effective_config
    base = {'wheel': wheel.materialize_wheel_config({'accounts': ['lx']})}
    empty = {'wheel': wheel.materialize_wheel_config({**base['wheel'], 'overrides': {}})}
    assert base == empty
    assert strategy_policy_hash(base) == strategy_policy_hash(empty)
    assert _activation_effective_config(base) == _activation_effective_config(empty)
    assert wheel.build_wheel_policy_hash(base, market='hk', account='lx') == wheel.build_wheel_policy_hash(empty, market='hk', account='lx')
    changed = deepcopy(base)
    changed['wheel']['overrides'] = {'0700.HK': {'call': {'min_volume': 0}}}
    assert wheel.build_wheel_policy_hash(base, market='hk', account='lx') != wheel.build_wheel_policy_hash(changed, market='hk', account='lx')


def test_yaml_explain_dotted_symbol_dte_sources_and_sparse_get(tmp_path):
    import yaml
    from pathlib import Path
    from test_config_yaml import _minimal_yaml
    from src.application.config_yaml import resolve_yaml_runtime_config, explain_yaml_config_key
    from src.application.config_primitives import config_key_parts, config_path_get
    from src.application.agent_tool_contracts import AgentToolError
    doc = yaml.safe_load(_minimal_yaml())
    doc['markets']['hk']['features'] = {'wheel': {'call': {'dte': [15, 55]}, 'overrides': {'腾讯': {'call': {'min_volume': 0}}}}}
    source = tmp_path / 'synthetic.yaml'
    source.write_text(yaml.safe_dump(doc, allow_unicode=True))
    kwargs = dict(repo_root=Path(__file__).resolve().parents[1], market='hk', config_path=source)
    cfg, _ = resolve_yaml_runtime_config(**kwargs)
    result = explain_yaml_config_key(**kwargs, key='wheel.overrides.00700.HK.call')
    assert result['value']['min_dte'] == 15
    assert result['field_sources']['min_dte'].endswith('wheel.call.min_dte')
    assert '.overrides.0700.HK.call.min_volume' in result['field_sources']['min_volume']
    assert config_path_get(cfg, config_key_parts('wheel.overrides.腾讯.call')) == (True, {'min_volume': 0})
    for key in ('wheel.overrides.0700.HK.call.dte', 'wheel.overrides.NVDA.call'):
        with pytest.raises(AgentToolError):
            explain_yaml_config_key(**kwargs, key=key)


@pytest.mark.parametrize('overlay', [{'call': {'min_dte': 50}}, {'call': {'min_volume': -1}}, {'put': {'max_abs_delta': .1}}])
def test_merged_invalid_configuration_is_atomic(overlay):
    from src.application.config_validator import _validate_wheel_config
    config = {'call': {'max_dte': 45}, 'overrides': {'0700.HK': overlay}}
    before = deepcopy(config)
    with pytest.raises(SystemExit):
        _validate_wheel_config(config, 'wheel', [], 'hk')
    assert config == before


def test_same_round_scanner_uses_symbol_policy_and_records_both_stages(monkeypatch):
    import pandas as pd
    import src.application.wheel.scanning as scan
    from test_wheel_scanning import _read_model, _converter, AS_OF
    model = _read_model()
    branch = model['batches'][0]
    stock = model['assigned_stock_projection']['_all_assigned_stock_lots'][0]
    branch.update(symbol='0700.HK', currency='HKD', wheel_branch_id='stock-1')
    stock.update(symbol='0700.HK', currency='HKD', remaining_stock_cost_basis=10010)
    model['batches'].append({**branch, 'symbol': '3690.HK', 'stock_lot_id': 'stock-2', 'wheel_branch_id': 'stock-2'})
    model['assigned_stock_projection']['_all_assigned_stock_lots'].append({**stock, 'symbol': '3690.HK', 'stock_lot_id': 'stock-2'})
    # Freeze already-calculated 7% metrics: no provider, fees or market I/O.
    def universe(**kw):
        symbol = kw['symbols'][0]
        return pd.DataFrame([{'symbol': symbol, 'contract_symbol': symbol + '-C', 'currency': 'HKD',
             'option_type': 'call', 'multiplier': 100, 'dte': 35, 'strike': 110, 'spot': 100,
             'delta': .12, 'net_income': 100, 'net_income_cny': 92, 'covered_contracts_available': 1, 'max_new_contracts': 1,
             'annualized_net_premium_return': .07, 'iv_rv_ratio': 1.5, 'iv_minus_rv': .1, 'spread_ratio': .1}]), []
    monkeypatch.setattr(scan, '_candidate_universe', universe)
    config = {'overrides': {'0700.HK': {'call': {'min_annualized_net_premium_return': .05}}}}
    result = scan.run_wheel_call_scan(model, config, {'frames': {symbol: pd.DataFrame([{'symbol': symbol}]) for symbol in ('0700.HK', '3690.HK')}}, {}, {'exchange_rate_converter': _converter()},
                                      decision_time_ms=int(AS_OF.timestamp()*1000))
    scopes = {row['symbol']: row for row in result['scope_results']}
    assert scopes['0700.HK']['effective_policy']['min_annualized_net_premium_return'] == .05
    assert scopes['3690.HK']['policy_rejections']
    assert any(row['stage'] == 1 and row['threshold'] == .1 for row in scopes['3690.HK']['policy_rejections'])
    assert scopes['0700.HK']['candidate_count'] == 1, str(scopes['0700.HK'])
    config['overrides']['0700.HK']['call'].update(min_abs_delta=.05, max_abs_delta=.1)
    result = scan.run_wheel_call_scan(model, config, {'frames': {symbol: pd.DataFrame([{'symbol': symbol}]) for symbol in ('0700.HK', '3690.HK')}}, {}, {'exchange_rate_converter': _converter()},
                                      decision_time_ms=int(AS_OF.timestamp()*1000))
    assert any(row['stage'] == 2 and row['threshold'] == .1 for row in result['scope_results'][0]['policy_rejections'])


@pytest.mark.parametrize('direction', ['call', 'put'])
def test_prefetch_uses_canonical_overlay_dte_without_changing_ordinary_pool(direction):
    from src.application.required_data_prefetch_planning import merge_wheel_requirements_into_prefetch_config
    config = {'wheel': {'accounts': ['lx'], 'overrides': {'腾讯': {direction: {'min_dte': 15, 'max_dte': 25}}}},
        'symbols': [{'symbol': '0700.HK', 'fetch': {'source': 'futu', 'host': '127.0.0.1', 'port': 11111},
                     'sell_put': {'enabled': False}, 'sell_call': {'enabled': False}}]}
    before = deepcopy(config)
    merged = merge_wheel_requirements_into_prefetch_config(base_config=config, candidate_config=config,
        account_configs={'lx': config}, allowed_symbols={'00700.HK'}, wheel_read_models={'lx': {'batches': [{
            'symbol': '00700.HK', 'direction': direction, 'lifecycle_status': 'active', 'integrity_status': 'trusted',
            'phase': 'ready', 'monitoring_gate': 'enabled', 'shares_remaining': 100, 'remaining_contracts': 1, 'multiplier': 100}]}})
    assert len(merged['symbols']) == 1
    assert merged['symbols'][0][f'_wheel_{direction}']['min_dte'] == 15
    assert merged['symbols'][0][f'_wheel_{direction}']['max_dte'] == 25
    assert config == before
    assert merged['symbols'][0]['sell_call'] == config['symbols'][0]['sell_call']


@pytest.mark.parametrize('old', [False, True])
@pytest.mark.parametrize('selector', ['explicit', 'latest_notification'])
def test_wheel_explanation_without_opening_reads_only_sealed_batches(monkeypatch, tmp_path, old, selector):
    import src.application.agent_tools.candidate_filter_impl as query
    batch = {'symbol': '0700.HK', 'direction': 'call', 'wheel_branch_id': 'one'}
    if not old:
        batch.update(candidate_status='completed', reason_code='no_candidate', effective_policy=deepcopy(wheel.WHEEL_CALL_DEFAULTS), policy_rejections=[{
            'stage': 2, 'rule': 'wheel_call_abs_delta_above_max', 'threshold': .35,
            'contract_count': 2, 'sample': {'contract_symbol': 'sample', 'actual': .4}}])
    snapshot = {'run_id': 'synthetic', 'market': 'hk', 'batches': [batch, {**batch, 'wheel_branch_id': 'two'}],
                'content_sha256': 'a'*64, 'scope_results': []}
    monkeypatch.setattr(query, '_load_explanation_bundle', lambda **_: {'owners': {'wheel': snapshot}, 'manifest': {'markets': ['hk']}})
    monkeypatch.setattr(query, '_resolve_notification_run', lambda **_: {'run_id': 'synthetic', 'market': 'HK'})
    payload = {'account': 'lx', 'symbol': '腾讯', 'function': 'wheel_call', 'runtime_root': str(tmp_path)}
    payload.update({'run_id': 'synthetic'} if selector == 'explicit' else {'run_selector': 'latest_notification'})
    data, _, _ = query.candidate_filter_explain_tool(payload, repo_base=lambda: tmp_path, mask_path=str)
    assert data['scope']['market'] == 'HK'
    assert data['candidate_evidence_available'] is (not old)
    events = data['functions'][0]['events']
    assert len(events) == (0 if old else 4)
    assert not old or data['conclusion_status'] == 'indeterminate'


def test_overlay_change_preserves_activation_boundary_and_refuses_drift():
    raw = {'accounts': ['lx'], 'activation_by_account': {'lx': {'generation': 1, 'activated_at_ms': 10, 'deactivated_at_ms': None}}}
    prior = wheel.resolve_wheel_activation_descriptor({'wheel': raw}, market='hk', account='lx')
    changed = deepcopy(raw)
    changed['overrides'] = {'腾讯': {'call': {'min_volume': 0}}}
    current = wheel.resolve_wheel_activation_descriptor({'wheel': changed}, market='hk', account='lx')
    result = wheel.evaluate_wheel_activation_readiness(current, prior, account_configured=True)
    assert result['policy_drift'] is True and result['ready'] is False
    for field in ('generation', 'activated_at_ms', 'deactivated_at_ms'):
        assert prior[field] == current[field]


@pytest.mark.parametrize('blocks', [None, False, {700: {}}, {'腾讯': {'call': {'dte': [15, 25], 'min_dte': 20}}},
                                    {'腾讯': {'call': {'dte': [None, 25]}}}, {'NVDA': {'put': {'min_volume': 0}}}])
def test_authoring_strict_rejections(blocks):
    from src.application.config_yaml import _normalize_wheel
    from src.application.agent_tool_contracts import AgentToolError
    with pytest.raises(AgentToolError):
        _normalize_wheel({'overrides': blocks}, path='wheel', market='hk')


@pytest.mark.parametrize('symbols', [[{'symbol': 'NVDA'}], 'bad', [None, 'bad', {'symbol': None}]])
def test_validate_config_market_inference_is_safe(symbols):
    from src.application.config_validator import validate_config
    config = {'symbols': symbols, 'wheel': {'overrides': {'0700.HK': {}, 'NVDA': {}}}}
    with pytest.raises(SystemExit):
        validate_config(config)


@pytest.mark.parametrize('direction', ['call', 'put'])
def test_authoring_expands_both_direction_dte(direction):
    from src.application.config_yaml import _normalize_wheel
    config = _normalize_wheel({'overrides': {'腾讯': {direction: {'dte': [15, 25]}}}}, path='wheel', market='hk')
    assert config['overrides']['0700.HK'][direction] == {'min_dte': 15, 'max_dte': 25}


def test_sealed_policy_evidence_and_brief_use_same_snapshot(tmp_path):
    import pandas as pd
    from conftest import phase2_opening_row
    from test_wheel_scanning import _read_model, _call_row, _converter, AS_OF, _seal_dependencies
    from src.application.wheel.scanning import run_wheel_call_scan
    from src.application.wheel.capacity import finalize_wheel_capacity
    from src.application.wheel.candidate_snapshot import seal_wheel_candidate_snapshot, load_wheel_candidate_snapshot
    from src.application.daily_decision_brief_service import _load_wheel_snapshot_family
    model = _read_model()
    policy = {'overrides': {'NVDA': {'call': {'max_abs_delta': .3}}}}
    scan = run_wheel_call_scan(model, policy, {'frames': {'NVDA': pd.DataFrame([phase2_opening_row(_call_row())])}},
                              {}, {'exchange_rate_converter': _converter()}, decision_time_ms=int(AS_OF.timestamp()*1000))
    finalized = finalize_wheel_capacity(account='lx', wheel_read_model=model, wheel_scan=scan,
                                        opening_call_candidates=[], coverage_facts=[])
    snapshot = seal_wheel_candidate_snapshot(base=tmp_path, run_id='synthetic', account='lx', market='us',
        account_config_sha256='a'*64, strategy_policy_sha256='b'*64, dependencies=_seal_dependencies(),
        scope_results=finalized['scope_results'], batches=finalized['batches'],
        capacity_allocations=finalized['allocations'], run_mode={'scan_mode': 'standard', 'executable': True}, sealed_at=AS_OF)
    assert load_wheel_candidate_snapshot(base=tmp_path, run_id='synthetic', account='lx') == snapshot
    batch = snapshot['batches'][0]
    assert batch['effective_policy']['max_abs_delta'] == .3
    assert batch['policy_rejections'][0]['stage'] == 2
    assert batch['policy_rejections'][0]['rule'] == 'wheel_call_abs_delta_above_max'
    assert batch['policy_rejections'][0]['sample']['actual'] == .35
    views, _, available = _load_wheel_snapshot_family(run_id='synthetic', account='lx', market='US',
                                                     source_artifacts=[], data_gaps=[], snapshot=snapshot)
    assert available and views[0]['has_final_candidate'] is False
    assert views[0]['recommended_contracts'] == 0


@pytest.mark.parametrize('field,value', [('effective_policy', []), ('policy_rejections', {}),
                                       ('policy_rejections', [{'stage': 3}])])
def test_snapshot_rejects_malformed_optional_evidence(field, value):
    from src.application.wheel.candidate_snapshot import _batches, WHEEL_CANDIDATE_SNAPSHOT_SCHEMA
    from src.application.candidate_snapshot_contract import CandidateSnapshotContractError
    row = {'wheel_branch_id': 'one', 'direction': 'call', 'account': 'lx', 'batch_generation_hash': 'a'*64,
           'projection_hash': 'b'*64, field: value}
    with pytest.raises(CandidateSnapshotContractError):
        _batches([row], account='lx', schema_version=WHEEL_CANDIDATE_SNAPSHOT_SCHEMA)


def test_empty_overlay_matches_preimplementation_hashes():
    from src.application.opening_candidate_snapshot import strategy_policy_hash
    # Captured from HEAD=00c91d28 before the implementation; no generated-at inputs.
    raw = {'accounts': ['lx'], 'call': {'min_dte': 20, 'max_dte': 50}}
    for overlays in ({}, {'0700.HK': {'call': {}}}):
        cfg = {'wheel': wheel.materialize_wheel_config({**raw, 'overrides': overlays})}
        assert wheel.build_wheel_policy_hash(cfg, market='hk', account='lx') == 'c96f23a07335a46fea47dc0421c9b0c7efe8b4c5e4baf3afd8fc03867f637968'
        assert strategy_policy_hash(cfg) == 'd41fdd971c36e265909ac33444402bd5c331684e49a7a161e9267593df194abc'


@pytest.mark.parametrize('direction', ['call', 'put'])
@pytest.mark.parametrize('skip', ['pending', 'disabled', 'integrity', 'capacity', 'missing_stock'])
def test_unscanned_sibling_does_not_inherit_contract_evidence(direction, skip):
    import pandas as pd
    from conftest import phase2_opening_row
    from test_wheel_scanning import _read_model, _eligibility_model, _call_row, _converter, AS_OF
    from src.application.wheel.scanning import run_wheel_call_scan, run_wheel_put_scan
    model = _read_model() if direction == 'call' else _eligibility_model('put')
    key = 'batches' if direction == 'call' else 'wheel_branches'
    sibling = {**model[key][0], 'stock_lot_id': 'skip', 'wheel_branch_id': 'skip'}
    if skip == 'pending':
        sibling['lifecycle_status'] = 'pending_decision'
    elif skip == 'disabled':
        sibling['monitoring_gate'] = 'disabled'
    elif skip == 'integrity':
        sibling['integrity_status'] = 'untrusted'
    elif skip == 'capacity':
        sibling.update(shares_remaining=0, remaining_contracts=0)
    elif direction == 'put':
        sibling['reason_codes'] = ['principal_anchor_unavailable']
    model[key].append(sibling)
    row = phase2_opening_row(_call_row(option_type=direction, strike=110 if direction == 'call' else 99,
                                       delta=.3 if direction == 'call' else -.3))
    policy = {'call': {'min_annualized_net_premium_return': 1}, 'put': {'min_annualized_net_premium_return': 1}}
    args = (model, policy, {'frames': {'NVDA': pd.DataFrame([row])}})
    fee = {'exchange_rate_converter': _converter()}
    result = (run_wheel_call_scan(*args, {}, fee, decision_time_ms=int(AS_OF.timestamp()*1000)) if direction == 'call'
              else run_wheel_put_scan(*args, fee, decision_time_ms=int(AS_OF.timestamp()*1000)))
    scopes = {item['wheel_branch_id']: item for item in result['scope_results']}
    assert scopes['stock-1']['policy_rejections']
    assert 'policy_rejections' not in scopes['skip']


@pytest.mark.parametrize('stage', [True, False])
def test_snapshot_rejects_boolean_stage(stage):
    from src.application.wheel.candidate_snapshot import _batches, WHEEL_CANDIDATE_SNAPSHOT_SCHEMA
    from src.application.candidate_snapshot_contract import CandidateSnapshotContractError
    row = {'wheel_branch_id': 'one', 'direction': 'call', 'account': 'lx', 'batch_generation_hash': 'a'*64,
           'projection_hash': 'b'*64, 'policy_rejections': [{'stage': stage, 'rule': 'risk_delta',
             'threshold': .3, 'contract_count': 1, 'sample': {'contract_symbol': 'one'}}]}
    with pytest.raises(CandidateSnapshotContractError):
        _batches([row], account='lx', schema_version=WHEEL_CANDIDATE_SNAPSHOT_SCHEMA)


@pytest.mark.parametrize('key', ['NVDA.other', 'NVDA.cc', 'NVDA.csp', 'NVDA.CALL', 'BRK.B.foo', 'nvda.other', 'brk.b.foo'])
def test_explain_rejects_obvious_invalid_directions(tmp_path, key):
    from pathlib import Path
    from test_config_yaml import _minimal_yaml
    from src.application.config_yaml import explain_yaml_config_key
    from src.application.agent_tool_contracts import AgentToolError
    path = tmp_path / 'synthetic.yaml'
    path.write_text(_minimal_yaml())
    with pytest.raises(AgentToolError) as err:
        explain_yaml_config_key(repo_root=Path(__file__).resolve().parents[1], market='us', config_path=path,
                                key='wheel.overrides.'+key)
    assert err.value.code == 'INPUT_ERROR'


@pytest.mark.parametrize('symbol', ['BRK.B', 'ABC.PR', 'ABC.XYZ', 'ABC.CC', 'US.CALL', 'US.PUT', 'US.BRK.B', '0700.HK', '00700.HK', 'HK.00700'])
def test_query_preserves_actual_dotted_symbol_syntax(symbol):
    from src.application.config_primitives import config_key_parts
    from domain.domain.symbol_identity import canonical_symbol
    assert config_key_parts('wheel.overrides.'+symbol) == ['wheel', 'overrides', canonical_symbol(symbol)]
    assert config_key_parts('wheel.overrides.'+symbol+'.put') == ['wheel', 'overrides', canonical_symbol(symbol), 'put']


def test_stage_one_missing_input_is_diagnostic_not_policy_rejection():
    from src.application.wheel.scanning import _policy_rejections, _common_policy_decision
    from test_wheel_scanning import _policy
    candidate = {'symbol': 'NVDA', 'contract_symbol': 'missing-cny', 'dte': 35, 'spot': 100, 'strike': 110,
        'net_income_cny': None, 'annualized_net_premium_return': .2, 'covered_contracts_available': 1,
        'spread_ratio': .1, 'iv_rv_ratio': 2, 'iv_minus_rv': .1}
    decision = _common_policy_decision(candidate, direction='call', policy=_policy())
    decision['_wheel_policy_stage'] = 1
    assert any(item['reason'] == 'input_missing' for item in decision['rejects'])
    assert not _policy_rejections([decision], stage=1, policy=_policy())


@pytest.mark.parametrize('direction', ['call', 'put'])
@pytest.mark.parametrize('market', ['hk', 'us'])
def test_real_both_direction_scan_uses_dte_and_market_delta_semantics(direction, market):
    import pandas as pd
    from conftest import phase2_opening_row
    from test_wheel_scanning import _read_model, _eligibility_model, _call_row, _converter, AS_OF
    from src.application.wheel.scanning import run_wheel_call_scan, run_wheel_put_scan
    symbol = '0700.HK' if market == 'hk' else 'NVDA'
    model = _read_model() if direction == 'call' else _eligibility_model('put')
    key = 'batches' if direction == 'call' else 'wheel_branches'
    branch = model[key][0]
    branch.update(symbol=symbol, currency='HKD' if market == 'hk' else 'USD', wheel_branch_id='stock-1')
    model['assigned_stock_projection']['_all_assigned_stock_lots'][0].update(symbol=symbol,
        currency='HKD' if market == 'hk' else 'USD', remaining_stock_cost_basis=10010)
    row = phase2_opening_row(_call_row(symbol=symbol, currency=branch['currency'], option_type=direction,
        strike=110 if direction == 'call' else 99, delta=.12 if direction == 'call' else -.12))
    config = {'overrides': {symbol: {direction: {'min_abs_delta': .3, 'min_dte': 34, 'max_dte': 36}}}}
    def scan():
        args = (model, config, {'frames': {symbol: pd.DataFrame([row])}})
        fees = {'exchange_rate_converter': _converter(), 'stock_assignment_fee_fact_fn': lambda *_: {'basis': 'estimated', 'amount': 10}}
        return (run_wheel_call_scan(*args, {}, fees, decision_time_ms=int(AS_OF.timestamp()*1000)) if direction == 'call'
                else run_wheel_put_scan(*args, fees, decision_time_ms=int(AS_OF.timestamp()*1000)))
    result = scan()
    scope = result['scope_results'][0]
    assert scope['effective_policy']['min_dte'] == 34 and scope['effective_policy']['max_dte'] == 36
    if market == 'hk':
        assert scope['candidate_count'] == 1
    else:
        assert any(item['rule'] == f'wheel_{direction}_abs_delta_below_min' for item in scope['policy_rejections'])
    config['overrides'][symbol][direction]['min_dte'] = 36
    assert any(item['stage'] == 1 and item['rule'] == 'hard_dte' and item['threshold'] == 36
               for item in scan()['scope_results'][0]['policy_rejections'])


def _seal_wheel_explanation_fixture(base, direction, *, old=False, scenario=None):
    import pandas as pd
    from conftest import phase2_opening_row
    from test_wheel_scanning import _read_model, _eligibility_model, _call_row, _converter, AS_OF, _seal_dependencies
    from src.application.wheel.scanning import run_wheel_call_scan, run_wheel_put_scan
    from src.application.wheel.capacity import finalize_wheel_capacity, finalize_wheel_put_capacity
    from tests.cash_evidence_helpers import cash_portfolio
    from src.application.wheel.candidate_snapshot import seal_wheel_candidate_snapshot
    from src.application.strategy_scan_status import publish_strategy_scan_status, publish_strategy_scan_status_index
    from src.application.candidate_snapshot_manifest import publish_candidate_snapshot_manifest
    model = _read_model() if direction == 'call' else _eligibility_model('put')
    key = 'batches' if direction == 'call' else 'wheel_branches'
    model[key].append({**model[key][0], 'stock_lot_id': 'skip', 'wheel_branch_id': 'skip', 'monitoring_gate': 'disabled'})
    rows = [phase2_opening_row(_call_row(option_type=direction, strike=110 if direction == 'call' else 99,
                delta=.3 if direction == 'call' else -.3, contract_symbol='accepted')),
            phase2_opening_row(_call_row(option_type=direction, strike=110 if direction == 'call' else 99,
                delta=.4 if direction == 'call' else -.4, contract_symbol='stage2')),
            phase2_opening_row(_call_row(option_type=direction, strike=110 if direction == 'call' else 99,
                delta=.3 if direction == 'call' else -.3, contract_symbol='stage1', bid=.4, ask=.5, mid=.45)),
            phase2_opening_row(_call_row(option_type=direction, contract_symbol='missing-rv', term_matched_rv_status='missing'))]
    if scenario == 'all_skipped':
        for branch in model[key]:
            branch['monitoring_gate'] = 'disabled'
    elif scenario == 'no_candidate':
        rows = [rows[2]]
    elif scenario == 'diagnostic':
        rows = [rows[3]]
    config = {'overrides': {'NVDA': {direction: {'min_volume': 0}}}}
    args = (model, config, {'frames': {'NVDA': pd.DataFrame(rows)}})
    fees = {'exchange_rate_converter': _converter(), 'stock_assignment_fee_fact_fn': lambda *_: {'basis': 'estimated', 'amount': 10}}
    if direction == 'call':
        scan = run_wheel_call_scan(*args, {}, fees, decision_time_ms=int(AS_OF.timestamp()*1000))
        finalized = finalize_wheel_capacity(account='lx', wheel_read_model=model, wheel_scan=scan,
            opening_call_candidates=[], coverage_facts=[{'account': 'lx', 'symbol': 'NVDA', 'status': 'available',
                'shares_eligible': 100, 'shares_locked': 0, 'shares_reserved': 0, 'capacity_identity_hash': 'c'*64}])
    else:
        scan = run_wheel_put_scan(*args, fees, decision_time_ms=int(AS_OF.timestamp()*1000))
        finalized = finalize_wheel_put_capacity(account='lx', wheel_read_model=model, wheel_scan=scan,
            opening_put_candidates=[], cash_capacity_fact=cash_portfolio({'account': 'lx', 'status': 'available',
                'cash_by_currency': {'USD': 100000}, 'wheel_intent_reservations': [], 'capacity_identity_hash': 'c'*64,
                'cash_authority': {'status': 'available', 'logical_account': 'lx'}, 'cash_authority_hash': 'synthetic-authority',
                'cash_secured_by_currency': {}, 'fx_snapshot': {'rates': {}}}),
            exchange_rate_converter=_converter())
    account_dir = base / 'output_runs' / 'synthetic' / 'accounts' / 'lx'
    scopes = finalized['scope_results']
    for scope in scopes:
        publish_strategy_scan_status(report_dir=account_dir, run_id='synthetic', account='lx', market='US',
            symbol=scope['symbol'], strategy_family='wheel', direction=direction, status=scope['status'],
            candidate_count=scope['candidate_count'], reason=scope.get('reason_code'))
    expected = [{'market': 'US', 'symbol': 'NVDA', 'strategy_family': 'wheel', 'direction': direction,
        'strategy_mode': 'wheel', 'candidate_owner': 'wheel', 'account_config_sha256': 'a'*64}]
    publish_strategy_scan_status_index(report_dir=account_dir, run_id='synthetic', account='lx',
        account_config_sha256='a'*64, expected=expected, run_mode={'scan_mode': 'standard', 'executable': True})
    if old:
        for batch in finalized['batches']:
            batch.pop('effective_policy', None)
            batch.pop('policy_rejections', None)
    snapshot = seal_wheel_candidate_snapshot(base=base, run_id='synthetic', account='lx', market='us',
        account_config_sha256='a'*64, strategy_policy_sha256='b'*64, dependencies=_seal_dependencies(),
        scope_results=scopes, batches=finalized['batches'], capacity_allocations=finalized['allocations'],
        run_mode={'scan_mode': 'standard', 'executable': True}, sealed_at=AS_OF)
    publish_candidate_snapshot_manifest(base=base, run_id='synthetic', account='lx', strategy_policy_sha256='b'*64)
    return snapshot


@pytest.mark.parametrize('direction', ['call', 'put'])
def test_real_tool_sealed_wheel_states_pagination_and_bot(tmp_path, direction, monkeypatch):
    from src.application import query_cursor
    monkeypatch.setattr(query_cursor, "_key", lambda: "synthetic-offline-key")
    import json
    from src.application.tool_execution import execute_tool
    from src.application.bot.control.renderer import _render_candidate_filter_explain
    snapshot = _seal_wheel_explanation_fixture(tmp_path, direction)
    query = {'runtime_root': str(tmp_path), 'account': 'lx', 'run_id': 'synthetic',
             'symbol': 'NVDA', 'function': 'wheel_'+direction, 'limit': 2}
    result = execute_tool('candidate_filter_explain', query)
    assert result['ok'], result
    data = result['data']
    assert data['scope'] == data['coverage']['scope']
    assert data['scope']['page_range'] == {'start': 0, 'end': 2}
    assert data['scope']['source_hash'] == data['source_hash']
    assert data['source_run_id'] == 'synthetic'
    assert data['candidate_evidence_available'] is True
    assert data['functions'][0]['status'] == 'accepted', str(snapshot['batches'])
    rendered = _render_candidate_filter_explain(data)
    assert rendered.splitlines()[-1] == '数据来源：OM Wheel 候选快照'
    assert f'- wheel_{direction}: accepted' in rendered
    events = list(data['functions'][0]['events'])
    while data['pagination']['has_more']:
        next_result = execute_tool('candidate_filter_explain', {**query, 'cursor': data['next_cursor']})
        assert next_result['ok'], next_result
        data = next_result['data']
        events.extend(data['functions'][0]['events'])
    assert any(event['rule'] == 'candidate_accepted' for event in events)
    assert any(event['rule'] == 'wheel_disabled' and 'effective_policy' not in event for event in events)
    assert any(event['rule'] == f'wheel_{direction}_abs_delta_above_max' and event['stage'] == 2 for event in events)
    assert any(event.get('stage') == 1 for event in events)
    assert any('diagnostic' in event for event in events)
    assert all(len(json.dumps(page, ensure_ascii=False).encode()) <= 4000
               for page in [result['data']['functions'][0]['events']])
    filtered = execute_tool('candidate_filter_explain', {**query, 'rule': f'wheel_{direction}_abs_delta_above_max'})
    assert filtered['ok'], filtered
    assert filtered['data']['pagination']['matched_count'] == 1
    assert filtered['data']['pagination']['total_count'] == len(events)
    empty = execute_tool('candidate_filter_explain', {**query, 'symbol': 'AAPL'})
    assert empty['ok'] and empty['warnings'] == ['no_matching_snapshot_scope']
    for batch in snapshot['batches']:
        if batch['wheel_branch_id'] == 'skip':
            assert 'policy_rejections' not in batch


def test_pool_external_dotted_symbol_public_config_lifecycle_and_atomic_build(tmp_path):
    import json, yaml
    from pathlib import Path
    from test_config_yaml import _wheel_yaml
    from src.application.config_yaml import build_yaml_runtime_config_file, validate_yaml_runtime_config, explain_yaml_config_key
    from src.application.config_edit import get_runtime_config_value
    from src.application.agent_tool_contracts import AgentToolError
    root = Path(__file__).resolve().parents[1]
    source, output = tmp_path/'synthetic.yaml', tmp_path/'config.us.json'
    doc = yaml.safe_load(_wheel_yaml())
    policy = doc['markets']['us']['features']['wheel']
    policy['overrides'] = {'BRK.B': {'call': {'min_volume': 0, 'dte': [15, 45]}, 'put': {'dte': [7, 20]}}}
    def save():
        source.write_text(yaml.safe_dump(doc))
    def build():
        return build_yaml_runtime_config_file(repo_root=root, market='us', config_path=source, output_config_path=output)
    def explain(key):
        return explain_yaml_config_key(repo_root=root, market='us', config_path=source, key=key)
    def get(key):
        return get_runtime_config_value(repo_root=root, config_path=output, key=key)
    save()
    assert validate_yaml_runtime_config(repo_root=root, market='us', config_path=source)['ok']
    build()
    assert all(row['symbol'] != 'BRK.B' for row in json.loads(output.read_text())['symbols'])
    assert get('wheel.overrides.BRK.B.call')['value'] == {'min_volume': 0, 'min_dte': 15, 'max_dte': 45}
    assert explain('wheel.overrides.BRK.B.call.min_volume')['value'] == 0
    assert not any('covered_call' in note for note in explain('wheel.overrides.BRK.B.call')['notes'])
    policy['call']['min_iv_rv_ratio'] = 2
    save()
    changed = build()
    assert changed['wheel_policy_drift']['policy_accounts'] == ['lx']
    assert changed['wheel_policy_drift']['boundary_accounts'] == []
    assert explain('wheel.overrides.BRK.B.call.min_iv_rv_ratio')['value'] == 2
    policy['overrides']['BRK.B'].pop('call')
    save()
    build()
    assert explain('wheel.overrides.BRK.B.call.min_volume')['value'] == wheel.WHEEL_CALL_DEFAULTS['min_volume']
    with pytest.raises(AgentToolError) as err:
        get('wheel.overrides.BRK.B.call')
    assert err.value.code == 'CONFIG_KEY_NOT_FOUND'
    policy['overrides'].clear()
    save()
    build()
    assert 'overrides' not in json.loads(output.read_text())['wheel']
    before = output.read_bytes()
    policy['overrides'] = {'BRK.B': {'call': {'min_dte': 100}}}
    save()
    with pytest.raises(AgentToolError):
        build()
    assert output.read_bytes() == before


@pytest.mark.parametrize('direction', ['call', 'put'])
def test_tool_and_bot_missing_wheel_owner_ordinary_and_status_only(tmp_path, direction):
    from tests.candidate_evidence_helpers import seal_opening_candidate_fixture
    from src.application.tool_execution import execute_tool
    from src.application.bot.control.renderer import _render_candidate_filter_explain
    from src.application.strategy_scan_status import publish_strategy_scan_status, publish_strategy_scan_status_index
    seal_opening_candidate_fixture(tmp_path, run_id='ordinary', rejected_rows=[{
        'symbol': 'NVDA', 'contract_symbol': 'ordinary-contract', 'rule': 'risk_spread'}])
    query = {'runtime_root': str(tmp_path), 'account': 'lx', 'run_id': 'ordinary', 'symbol': 'NVDA'}
    ordinary = execute_tool('candidate_filter_explain', query)
    assert ordinary['ok'], ordinary
    assert _render_candidate_filter_explain(ordinary['data']).splitlines()[-1] == '数据来源：OM sealed opening candidate snapshot'
    missing = execute_tool('candidate_filter_explain', {**query, 'function': 'wheel_'+direction})
    assert not missing['ok'] and missing['error']['code'] == 'DEPENDENCY_MISSING'
    assert 'wheel candidate snapshot' in missing['error']['message']
    account_dir = tmp_path/'output_runs'/'status-only'/'accounts'/'lx'
    publish_strategy_scan_status(report_dir=account_dir, run_id='status-only', account='lx', market='US', symbol='NVDA',
                                 strategy_family='wheel', direction=direction, status='unavailable', reason='data_unavailable')
    publish_strategy_scan_status_index(report_dir=account_dir, run_id='status-only', account='lx', account_config_sha256='a'*64,
        expected=[{'market': 'US', 'symbol': 'NVDA', 'strategy_family': 'wheel', 'direction': direction,
                   'candidate_owner': 'wheel', 'strategy_mode': 'wheel', 'account_config_sha256': 'a'*64}],
        run_mode={'scan_mode': 'standard', 'executable': True}, status_only=True)
    missing = execute_tool('candidate_filter_explain', {**query, 'run_id': 'status-only', 'function': 'wheel_'+direction})
    assert not missing['ok'] and missing['error']['code'] == 'DEPENDENCY_MISSING'
    assert 'wheel candidate snapshot' in missing['error']['message']
    # A selector alone cannot change the renderer's source label.
    assert _render_candidate_filter_explain({**ordinary['data'], 'scope': {'function': 'wheel_'+direction}}).splitlines()[-1] == '数据来源：OM sealed opening candidate snapshot'


@pytest.mark.parametrize('direction', ['call', 'put'])
def test_real_wheel_tool_config_market_scope(tmp_path, direction):
    from pathlib import Path
    from test_config_yaml import _minimal_yaml
    from src.application.config_yaml import build_yaml_runtime_config_file
    from src.application.tool_execution import execute_tool
    _seal_wheel_explanation_fixture(tmp_path, direction)
    source = tmp_path/'synthetic.yaml'
    source.write_text(_minimal_yaml())
    output = tmp_path/'config.hk.json'
    build_yaml_runtime_config_file(repo_root=Path(__file__).resolve().parents[1], market='hk', config_path=source, output_config_path=output)
    result = execute_tool('candidate_filter_explain', {'runtime_root': str(tmp_path), 'account': 'lx', 'run_id': 'synthetic',
        'symbol': 'NVDA', 'function': 'wheel_'+direction, 'config_path': str(output), 'config_key': 'hk'})
    assert not result['ok'] and result['error']['code'] == 'PERMISSION_DENIED'


@pytest.mark.parametrize('direction', ['call', 'put'])
def test_real_tool_older_v3_reports_state_without_invented_policy(tmp_path, direction):
    from src.application.tool_execution import execute_tool
    from src.application.bot.control.renderer import _render_candidate_filter_explain
    _seal_wheel_explanation_fixture(tmp_path, direction, old=True)
    result = execute_tool('candidate_filter_explain', {'runtime_root': str(tmp_path), 'account': 'lx', 'run_id': 'synthetic',
                                                      'symbol': 'NVDA', 'function': 'wheel_'+direction})
    assert result['ok'], result
    data = result['data']
    assert data['candidate_evidence_available'] is False
    assert data['functions'][0]['status'] == 'accepted'
    assert not any('effective_policy' in item or item.get('stage') in (1, 2) for item in data['functions'][0]['events'])
    assert _render_candidate_filter_explain(data).splitlines()[-1] == '数据来源：OM Wheel 候选快照'


@pytest.mark.parametrize('direction', ['call', 'put'])
def test_alias_scan_capacity_preserves_partial_data_and_coverage(direction):
    import pandas as pd
    from conftest import phase2_opening_row
    from test_wheel_scanning import _read_model, _eligibility_model, _call_row, _converter, AS_OF
    from src.application.wheel.scanning import run_wheel_call_scan, run_wheel_put_scan
    from src.application.wheel.capacity import finalize_wheel_capacity, finalize_wheel_put_capacity
    model = _read_model() if direction == 'call' else _eligibility_model('put')
    branch = model['batches' if direction == 'call' else 'wheel_branches'][0]
    branch.update(symbol='00700.HK', currency='HKD', wheel_branch_id='stock-1')
    model['assigned_stock_projection']['_all_assigned_stock_lots'][0].update(symbol='00700.HK', currency='HKD')
    row = phase2_opening_row(_call_row(symbol='0700.HK', currency='HKD', option_type=direction, term_matched_rv_status='missing'))
    frame = pd.DataFrame([row])
    # Capacity propagation is under test; detailed coverage validation has separate contract tests.
    frame.attrs['required_data_coverage'] = {'status': 'partial'}
    args = (model, {'call': {}, 'put': {}}, {'frames': {'00700.HK': frame}})
    fees = {'exchange_rate_converter': _converter()}
    scan = (run_wheel_call_scan(*args, {}, fees, decision_time_ms=int(AS_OF.timestamp()*1000)) if direction == 'call'
            else run_wheel_put_scan(*args, fees, decision_time_ms=int(AS_OF.timestamp()*1000)))
    scope = scan['scope_results'][0]
    assert scope['symbol'] == '0700.HK' and scope['candidate_diagnostics']
    if direction == 'call':
        result = finalize_wheel_capacity(account='lx', wheel_read_model=model, wheel_scan=scan, opening_call_candidates=[], coverage_facts=[])
    else:
        result = finalize_wheel_put_capacity(account='lx', wheel_read_model=model, wheel_scan=scan, opening_put_candidates=[],
                                             cash_capacity_fact={}, exchange_rate_converter=_converter())
    assert result['scope_results'][0]['symbol'] == '0700.HK'
    assert result['scope_results'][0]['required_data_coverage'] == scope['required_data_coverage']
    assert result['batches'][0]['candidate_diagnostics'] == scope['candidate_diagnostics']


@pytest.mark.parametrize('symbol', ['NVDA', '0700.HK'])
def test_same_symbol_call_put_dte_are_independent_in_real_scans(symbol):
    import pandas as pd
    from conftest import phase2_opening_row
    from test_wheel_scanning import _read_model, _eligibility_model, _call_row, _converter, AS_OF
    from src.application.wheel.scanning import run_wheel_call_scan, run_wheel_put_scan
    currency = 'HKD' if symbol.endswith('HK') else 'USD'
    config = {'overrides': {symbol: {'call': {'min_dte': 34, 'max_dte': 36}, 'put': {'min_dte': 14, 'max_dte': 20}}}}
    before = deepcopy(config)
    for direction in ('call', 'put'):
        for days, expiry in [(35, '2026-05-06'), (17, '2026-04-18')]:
            model = _read_model() if direction == 'call' else _eligibility_model('put')
            model['batches' if direction == 'call' else 'wheel_branches'][0].update(symbol=symbol, currency=currency)
            model['assigned_stock_projection']['_all_assigned_stock_lots'][0].update(symbol=symbol, currency=currency)
            row = phase2_opening_row(_call_row(symbol=symbol, currency=currency, option_type=direction,
                strike=110 if direction == 'call' else 99, delta=.3 if direction == 'call' else -.3, expiration=expiry, dte=days))
            args = (model, config, {'frames': {symbol: pd.DataFrame([row])}})
            fees = {'exchange_rate_converter': _converter(), 'stock_assignment_fee_fact_fn': lambda *_: {'basis': 'estimated', 'amount': 10}}
            scan = (run_wheel_call_scan(*args, {}, fees, decision_time_ms=int(AS_OF.timestamp()*1000)) if direction == 'call'
                    else run_wheel_put_scan(*args, fees, decision_time_ms=int(AS_OF.timestamp()*1000)))
            expected = int((direction == 'call' and days == 35) or (direction == 'put' and days == 17))
            assert scan['scope_results'][0]['candidate_count'] == expected, scan
    assert config == before


def test_put_same_round_two_symbols_sparse_overlay_is_independent(monkeypatch):
    import pandas as pd
    import src.application.wheel.scanning as scanning
    from test_wheel_scanning import _eligibility_model, _converter, AS_OF
    model = _eligibility_model('put')
    model['wheel_branches'].append({**model['wheel_branches'][0], 'symbol': 'AAPL', 'wheel_branch_id': 'apple'})
    def universe(**kw):
        symbol = kw['symbols'][0]
        return pd.DataFrame([{'symbol': symbol, 'contract_symbol': symbol+'-put', 'currency': 'USD', 'option_type': 'put',
            'multiplier': 100, 'dte': 35, 'strike': 99, 'spot': 100, 'delta': -.3, 'net_income': 100, 'net_income_cny': 700,
            'max_new_contracts': 1, 'annualized_net_return_on_cash_basis': .07, 'iv_rv_ratio': 1.5, 'iv_minus_rv': .1, 'spread_ratio': .1}]), []
    monkeypatch.setattr(scanning, '_candidate_universe', universe)
    config = {'overrides': {'NVDA': {'put': {'min_annualized_net_premium_return': .05}}}}
    before = deepcopy(config)
    scan = scanning.run_wheel_put_scan(model, config,
        {'frames': {symbol: pd.DataFrame([{'symbol': symbol}]) for symbol in ('NVDA', 'AAPL')}},
        {'exchange_rate_converter': _converter(), 'stock_assignment_fee_fact_fn': lambda *_: {'basis': 'estimated', 'amount': 10}},
        decision_time_ms=int(AS_OF.timestamp()*1000))
    scopes = {scope['symbol']: scope for scope in scan['scope_results']}
    assert scopes['NVDA']['candidate_count'] == 1, str(scopes['NVDA'])
    assert scopes['AAPL']['candidate_count'] == 0
    assert any(rule['rule'] == 'return_annualized' for rule in scopes['AAPL']['policy_rejections'])
    assert config == before


@pytest.mark.parametrize('direction', ['call', 'put'])
def test_real_wheel_tool_latest_delivered_notification(tmp_path, direction):
    from datetime import datetime, timezone
    from test_candidate_filter_run_resolution import _write_delivered
    from src.application.tool_execution import execute_tool
    _seal_wheel_explanation_fixture(tmp_path, direction)
    _write_delivered(tmp_path, run_id='synthetic', event_at_utc=datetime.now(timezone.utc))
    result = execute_tool('candidate_filter_explain', {'runtime_root': str(tmp_path), 'account': 'lx',
        'symbol': 'NVDA', 'function': 'wheel_'+direction, 'run_selector': 'latest_notification'})
    assert result['ok'], result
    assert result['data']['scope']['market'] == 'US'
    assert result['data']['source_run_id'] == 'synthetic'


@pytest.mark.parametrize('ticker', ['ABC.pr', 'NVDA.CALL', 'NVDA.cc', 'nvda.other', 'brk.b.foo'])
def test_literal_configured_dotted_ticker_wins_over_direction_ambiguity(tmp_path, ticker):
    import yaml
    from pathlib import Path
    from test_config_yaml import _wheel_yaml
    from domain.domain.symbol_identity import canonical_symbol
    from src.application.config_yaml import build_yaml_runtime_config_file, explain_yaml_config_key
    from src.application.config_edit import get_runtime_config_value
    source, output = tmp_path/'synthetic.yaml', tmp_path/'config.us.json'
    doc = yaml.safe_load(_wheel_yaml())
    doc['markets']['us']['features']['wheel']['overrides'] = {ticker: {'call': {'min_volume': 0}}}
    source.write_text(yaml.safe_dump(doc))
    root = Path(__file__).resolve().parents[1]
    build_yaml_runtime_config_file(repo_root=root, market='us', config_path=source, output_config_path=output)
    key = 'wheel.overrides.'+ticker
    assert get_runtime_config_value(repo_root=root, config_path=output, key=key)['value'] == {'call': {'min_volume': 0}}
    result = explain_yaml_config_key(repo_root=root, market='us', config_path=source, key=key)
    assert result['value'] == {'call': {'min_volume': 0}}
    assert result['runtime_path'] == 'wheel.overrides.'+canonical_symbol(ticker)


@pytest.mark.parametrize('direction', ['call', 'put'])
@pytest.mark.parametrize('scenario', ['all_skipped', 'no_candidate', 'diagnostic'])
def test_real_wheel_evidence_authority_distinguishes_recorded_facts(tmp_path, direction, scenario):
    from src.application.tool_execution import execute_tool
    snapshot = _seal_wheel_explanation_fixture(tmp_path, direction, old=True, scenario=scenario)
    query = {'runtime_root': str(tmp_path), 'account': 'lx', 'run_id': 'synthetic',
             'symbol': 'NVDA', 'function': 'wheel_'+direction}
    result = execute_tool('candidate_filter_explain', query)
    assert result['ok'], result
    data = result['data']
    assert data['candidate_evidence_available'] is False
    events = data['functions'][0]['events']
    assert any(item['rule'] == 'wheel_disabled' for item in events)
    if scenario == 'no_candidate':
        active = next(row for row in snapshot['batches'] if row['wheel_branch_id'] == 'stock-1')
        assert active['candidate_status'] == 'completed' and active['reason_code'] == 'no_candidate'
        assert active['final_candidate'] is None and not active.get('candidate_diagnostics')
        assert data['conclusion_status'] == 'indeterminate'
        assert data['evidence_status'] == 'unavailable'
    else:
        assert data['conclusion_status'] == 'supported'
        assert data['evidence_status'] == 'available'
        if scenario == 'diagnostic':
            assert any('diagnostic' in item for item in events)
        else:
            assert all(row['candidate_status'] == 'not_applicable' for row in snapshot['batches'])
            assert not any('effective_policy' in item or item.get('stage') in (1, 2) for item in events)
