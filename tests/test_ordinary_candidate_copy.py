"""Ordinary option copy contracts: supplied per-contract economics, no repricing."""
from copy import deepcopy
import json
from pathlib import Path

import pandas as pd
import pytest

from src.application import daily_decision_brief_renderer as renderer
from src.application.daily_decision_brief_service import _candidate_view

INPUTS = json.loads((Path(__file__).parent/'fixtures/ordinary_candidate_copy/candidates.json').read_text())
EXPECTED_3690 = '\n'.join([
    '**3690.HK｜02-25 HK$55 Put（策略排序 2）**',
    '**持有期净收益 3.4% · 净权利金 HK$899.00/张**',
    '建议卖出限价 HK$1.84 · 最多 8 手',
    '80 天 · Delta -0.21 · 折算年化 15.4%',
    'Position Sizing：当前 0.0%', '指派后 0.0%', '再卖 1 张指派后 0.8%'])

EXPECTED_CC = '\n'.join([
    '**9992.HK｜09-29 HK$200 Call（策略排序 1）**',
    '**净权利金 HK$554.00/张**',
    '建议卖出限价 — · 最多 5 手',
    '60 天 · Delta 0.33 · 折算年化 10.3%',
    'Position Sizing：当前 暂不可用', '指派后 暂不可用', '再卖 1 张指派后 暂不可用'])


def brief_for(raw, family):
    return {'account':'fixture','market':'HK' if raw['currency']=='HKD' else 'US',
        'generated_at_utc':'2026-12-07T02:00:00+00:00','actionability':'live_actionable',
        'candidates':{family:[_candidate_view(raw,family=family,rank=raw['rank'],
            capacity={'contracts_available':raw.get('max_new_contracts',raw.get('covered_contracts_available'))},
            event_risk={'user_state':'confirmed_none'})]}}


def test_approved_3690_seven_lines_and_all_brief_paths():
    brief=brief_for(INPUTS['csp'],'sell_put')
    assert INPUTS["csp"]["sell_limit"]*500-21==899
    before=deepcopy(brief)
    card=renderer.render_fixed_report_card_markdown(brief)
    assert EXPECTED_3690 in card
    assert len(EXPECTED_3690.splitlines())==7
    for render in (renderer.render_fixed_report,renderer.render_fixed_report_text,
                   renderer.render_query_brief,renderer.render_full_brief):
        text=render(brief)
        assert '3690.HK｜02-25 HK$55 Put（策略排序 2）' in text
        assert '净权利金 HK$899.00/张' in text and '建议卖出限价 HK$1.84' in text
        assert '折算年化 15.4%' in text
        assert any(line.strip('# 【】') == 'CSP' for line in text.splitlines())
        assert '3690.HK｜CSP' not in text and '中点' not in text
        assert not any(line.strip('# ')=='' and line.startswith('#') for line in text.splitlines())
    assert brief==before


@pytest.mark.parametrize('family',['sell_put','covered_call'])
@pytest.mark.parametrize('currency,prefix',[('HKD','HK$'),('USD','$')])
@pytest.mark.parametrize('qty',[1,8])
@pytest.mark.parametrize('limit',[None,.00005,1.845])
def test_native_limit_and_single_contract_income(family,currency,prefix,qty,limit):
    raw={**INPUTS['csp'],'currency':currency,'symbol':'3690.HK' if currency=='HKD' else 'NVDA',
        'mid':9.99,'sell_limit':limit,'max_new_contracts':qty,'covered_contracts_available':qty}
    brief=brief_for(raw,family)
    text=renderer.render_fixed_report_card_markdown(brief)
    price='—' if limit is None else prefix+('0.00005' if limit==.00005 else '1.845')
    assert '建议卖出限价 '+price in text
    assert f'净权利金 {prefix}899.00/张' in text
    assert f'最多 {qty} 手' in text
    assert '9.99' not in text
    assert '｜CC｜' not in text


def test_real_archived_cc_missing_limit_is_not_replaced_by_mid():
    raw=INPUTS['cc']
    assert raw['mid']*raw['multiplier']-raw['futu_fee']==raw['net_income']==554
    assert 'sell_limit' not in raw
    text=renderer.render_fixed_report_card_markdown(brief_for(raw,'covered_call'))
    assert EXPECTED_CC in text
    assert '建议卖出限价 — · 最多 5 手' in text
    assert '净权利金 HK$554.00/张' in text
    assert '折算年化 10.3%' in text
    assert 'HK$2.88' not in text and 'HK$2.875' not in text


@pytest.mark.parametrize('render', [
    renderer.render_fixed_report, renderer.render_fixed_report_card_markdown,
    renderer.render_fixed_report_text, renderer.render_full_brief, renderer.render_query_brief,
    renderer.render_candidate_alert, renderer.render_candidate_alert_card_markdown,
    renderer.render_candidate_alert_text])
def test_csp_title_omits_middle_label_and_keeps_section_across_brief_entries(render):
    from domain.domain.daily_decision_brief import build_daily_brief_candidate_identity
    brief = brief_for(INPUTS['csp'], 'sell_put')
    candidate = brief['candidates']['sell_put'][0]
    identity = build_daily_brief_candidate_identity(
        account='fixture', market='HK', symbol='3690.HK', strategy_family='sell_put')
    brief['candidate_index'] = [{'identity': identity, 'symbol': '3690.HK',
        'strategy_family': 'sell_put', 'representative': candidate, 'contract_count': 1}]
    before = deepcopy(brief)
    args = [identity] if render.__name__.startswith('render_candidate_alert') else None
    text = render(brief, args) if args is not None else render(brief)
    assert '3690.HK｜02-25 HK$55 Put（策略排序 2）' in text
    assert '｜CSP｜' not in text
    assert any(line.strip('# 【】') == 'CSP' for line in text.splitlines())
    assert '建议卖出限价 HK$1.84' in text and '净权利金 HK$899.00/张' in text
    assert '折算年化 15.4%' in text
    assert brief == before
    view = renderer.build_daily_brief_user_view(brief, delivery_kind='fixed_report')
    assert view['candidates'][0]['event_identity'] == '3690.HK · 02-25 HK$55 Put（策略排序 2）'


@pytest.mark.parametrize('render', [
    renderer.render_fixed_report, renderer.render_fixed_report_card_markdown,
    renderer.render_fixed_report_text, renderer.render_full_brief, renderer.render_query_brief,
    renderer.render_candidate_alert, renderer.render_candidate_alert_card_markdown,
    renderer.render_candidate_alert_text])
def test_cc_title_omits_middle_label_and_keeps_section_across_brief_entries(render):
    from domain.domain.daily_decision_brief import build_daily_brief_candidate_identity
    brief = brief_for(INPUTS['cc'], 'covered_call')
    candidate = brief['candidates']['covered_call'][0]
    identity = build_daily_brief_candidate_identity(
        account='fixture', market='HK', symbol='9992.HK', strategy_family='covered_call')
    brief['candidate_index'] = [{'identity': identity, 'symbol': '9992.HK',
        'strategy_family': 'covered_call', 'representative': candidate, 'contract_count': 1}]
    before = deepcopy(brief)
    args = [identity] if render.__name__.startswith('render_candidate_alert') else None
    text = render(brief, args) if args is not None else render(brief)
    assert '9992.HK｜09-29 HK$200 Call（策略排序 1）' in text
    assert '｜CC｜' not in text
    assert any(line.strip('# ') == 'CC' for line in text.splitlines())
    assert '建议卖出限价 —' in text and '净权利金 HK$554.00/张' in text
    assert '折算年化 10.3%' in text
    assert brief == before
    view = renderer.build_daily_brief_user_view(brief, delivery_kind='fixed_report')
    assert view['candidates'][0]['event_identity'] == '9992.HK · 09-29 HK$200 Call（策略排序 1）'


@pytest.mark.parametrize('family',['sell_put','covered_call'])
@pytest.mark.parametrize('style',['legacy','compact'])
def test_actual_summary_alert_notify_chain_preserves_price_and_unit(family,style):
    from src.application.report_summaries import summarize_sell_put,summarize_sell_call
    from src.application.summary_formatting import format_summary_row
    from src.application.alert_engine import top_pick_line
    from src.application.notify_symbols import build_notification
    raw={**INPUTS['csp'],'sell_limit':.00005,'mid':9.99,'risk_label':'保守',
         'annualized_net_premium_return':.154,'covered_contracts_available':5,
         'shares_total':2500,'shares_locked':0}
    summarize=summarize_sell_put if family=='sell_put' else summarize_sell_call
    summary=summarize(pd.DataFrame([raw]),raw['symbol'])
    assert summary['sell_limit']==.00005 and summary['net_income']==899
    line=format_summary_row(pd.Series(summary))
    assert '净权利金 HK$899.00/张' in line and '建议卖出限价 HK$0.00005' in line
    alert=top_pick_line(pd.Series(summary))
    heading='高优先级' if family=='sell_put' else '中优先级'
    output=build_notification('',f'# Symbols Alerts\n## {heading}\n- {alert}\n',account_label='fixture',render_style=style)
    assert '净权利金 HK$899.00/张' in output
    assert '建议卖出限价 HK$0.00005' in output and '9.99' not in output
    assert '折算年化' in output
    if style == 'legacy':
        expected_label = 'CSP' if family == 'sell_put' else 'CC'
        assert f"**[fixture] {raw['symbol']}｜{summary['top_contract']}**" in output
        assert f'｜{expected_label}｜' not in output
        assert any(line.strip('# ') == expected_label for line in output.splitlines())


def test_shared_capacity_reminder_keeps_its_original_trigger():
    brief=brief_for(INPUTS['csp'],'sell_put')
    other=deepcopy(brief['candidates']['sell_put'][0]); other['symbol']='9992.HK'
    brief['candidates']['sell_put'].append(other)
    text=renderer.render_fixed_report_card_markdown(brief)
    assert '多个候选共享同一现金额度，手数不能相加' in text
    assert '多个 CSP 候选共享' not in text


def test_other_strategy_metric_copy_is_unchanged():
    row={'metrics':{'mid':2,'net_income':100,'period_net_return':.01}}
    fields=renderer._candidate_metric_fields(row,family='combo_yield',market='US')
    assert fields['quote']=='权利金 $2.00'
    assert fields['income']=='预计净收入 $100.00'


@pytest.mark.parametrize('family',['sell_put','covered_call'])
def test_fine_tick_through_real_csv_alert_and_notify_entry(tmp_path,family,monkeypatch):
    from src.application.report_summaries import summarize_sell_put,summarize_sell_call
    from src.application.alert_engine import main as alert_main
    from src.application.notify_symbols import main as notify_main
    raw={**INPUTS['csp'],'sell_limit':.00005,'mid':9.99,'risk_label':'保守',
         'annualized_net_premium_return':.154,'covered_contracts_available':5,
         'shares_total':2500,'shares_locked':0,'shares_available':2500,
         'cash_native_currency':'HKD','cash_required_native':27500,
         'cash_free_effective_native':220000,'cash_available_effective_native':220000,
         'cash_capacity_basis':'native_cash_first','cash_fx_status':'ok'}
    summarize=summarize_sell_put if family=='sell_put' else summarize_sell_call
    summary=summarize(pd.DataFrame([raw]),raw['symbol'])
    path=tmp_path/'summary.csv'
    pd.DataFrame([summary]).to_csv(path,index=False)
    alerts,changes,output=(tmp_path/name for name in ('alerts.txt','changes.txt','notification.txt'))
    assert alert_main(['--summary-input',str(path),'--output',str(alerts),
        '--changes-output',str(changes),'--state-dir',str(tmp_path/'state')])==0
    import sys
    monkeypatch.setattr(sys,'argv',['notify_symbols','--alerts-input',str(alerts),'--changes-input',str(changes),
        '--output',str(output),'--state-dir',str(tmp_path/'state')])
    assert notify_main() is None
    text=output.read_text()
    assert '建议卖出限价 HK$0.00005' in text
    assert '净权利金 HK$899.00/张' in text
    assert '9.99' not in text


@pytest.mark.parametrize('family',['sell_put','covered_call'])
@pytest.mark.parametrize('style',['compact','legacy'])
@pytest.mark.parametrize('amount',[1234.56,-1234.56])
def test_review_f1_grouped_amount_through_formal_summary_alert_notify(family,style,amount):
    from src.application.report_summaries import summarize_sell_put,summarize_sell_call
    from src.application.alert_engine import top_pick_line
    from src.application.notify_symbols import build_notification
    raw={**INPUTS['csp'],'net_income':amount,'risk_label':'保守',
         'annualized_net_premium_return':.154,'covered_contracts_available':5}
    summarize=summarize_sell_put if family=='sell_put' else summarize_sell_call
    summary=summarize(pd.DataFrame([raw]),raw['symbol'])
    alert=top_pick_line(pd.Series(summary))
    assert ('1,234.56' in alert)
    text=build_notification('',f'# Symbols Alerts\n## 中优先级\n- {alert}\n',render_style=style)
    expected=('-' if amount<0 else '')+'HK$1,234.56/张'
    assert '净权利金 '+expected in text
    assert '净权利金 —' not in text


@pytest.mark.parametrize('symbol,currency,prefix',[
    ('3690.hk',None,'HK$'),('NVDA',float('nan'),'$'),('3690.hk','  ','HK$'),
    ('3690.hk',' usd ','$'),('NVDA',' hkd ','HK$')])
def test_review_f3_summary_and_old_alert_use_canonical_currency(symbol,currency,prefix):
    from src.application.summary_formatting import format_summary_row
    from src.application.notify_symbols import build_notification
    row={'symbol':symbol,'strategy':'sell_put','candidate_count':1,'top_contract':'2027-02-25 55P',
         'annualized_return':.154,'net_income':1234.56,'dte':80,'strike':55,'risk_label':'保守','note':'',
         'sell_limit':1.84,'option_ccy':currency}
    text=format_summary_row(pd.Series(row))
    assert f'净权利金 {prefix}1,234.56/张' in text
    assert f'建议卖出限价 {prefix}1.84' in text
    ccy_token='' if currency is None or pd.isna(currency) or not str(currency).strip() else f' | ccy {currency}'
    alert=f'{symbol} | sell_put | 2027-02-25 55P | 年化 15.40% | 净收入 1,234.56 | DTE 80 | sell_limit 1.84{ccy_token}'
    for style in ('compact','legacy'):
        text=build_notification('',f'# Symbols Alerts\n## 中优先级\n- {alert}\n',render_style=style)
        assert f'净权利金 {prefix}1,234.56/张' in text
        assert f'建议卖出限价 {prefix}1.84' in text


@pytest.mark.parametrize('family',['sell_put','covered_call'])
@pytest.mark.parametrize('market',['','US','HK'])
@pytest.mark.parametrize('currency',[' hkd ',None,float('nan'),' '])
def test_review_f4_explicit_native_currency_is_consistent_in_full_brief(family,market,currency):
    raw={**INPUTS['csp'],'currency':currency,'sell_limit':.0015,'mid':None,'bid':.0005,'ask':.0015,'net_income':-.001}
    brief=brief_for(raw,family)
    brief['market']=market
    text=renderer.render_fixed_report_card_markdown(brief)
    assert 'HK$55 '+('Put' if family=='sell_put' else 'Call') in text
    assert '建议卖出限价 HK$0.0015 · Bid/Ask HK$0.0005/HK$0.0015' in text
    assert '净权利金 HK$0.00/张' in text
    assert '-HK$0.00' not in text and '$0.0005' in text
    row=brief['candidates'][family][0]
    fields=renderer._regular_candidate_card_fields(row,family=family,market=market)
    assert fields['income_card']=='HK$0.0015 / 净权利金 HK$0.00/张'


@pytest.mark.parametrize('amount,expected',[(-.004,'HK$0.00'),(-.005,'-HK$0.01'),(1.005,'HK$1.01')])
def test_review_f4_native_money_rounds_before_zero_sign(amount,expected):
    from src.application.report_formatting import native_option_amount
    assert native_option_amount(amount,' hkd ')==expected


@pytest.mark.parametrize('limit',[float('inf'),float('-inf'),float('nan')])
def test_review_f4_cc_nonfinite_limit_is_not_transported(limit):
    from src.application.report_summaries import summarize_sell_call
    from src.application.alert_engine import top_pick_line
    from src.application.notify_symbols import build_notification
    raw={**INPUTS['cc'],'sell_limit':limit}
    summary=summarize_sell_call(pd.DataFrame([raw]),raw['symbol'])
    # Exercise alert validation itself rather than relying on summary's normalization.
    summary['sell_limit']=limit
    alert=top_pick_line(pd.Series(summary))
    assert 'sell_limit' not in alert
    text=build_notification('',f'# Symbols Alerts\n## 中优先级\n- {alert}\n')
    assert '建议卖出限价 —' in text
    assert '净权利金 HK$554.00/张' in text


@pytest.mark.parametrize('family',['sell_put','covered_call'])
def test_review_f3_formal_summary_keeps_supplied_native_currency(family):
    from src.application.report_summaries import summarize_sell_put,summarize_sell_call
    from src.application.summary_formatting import format_summary_row
    raw={**INPUTS['csp'],'currency':' usd ','annualized_net_premium_return':.154}
    summary=(summarize_sell_put if family=='sell_put' else summarize_sell_call)(pd.DataFrame([raw]),'3690.hk')
    assert summary['option_ccy']=='USD'
    assert '净权利金 $899.00/张' in format_summary_row(pd.Series(summary))
