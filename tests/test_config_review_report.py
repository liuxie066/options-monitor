from __future__ import annotations

import json
from pathlib import Path

import pytest


def _write_configs(root: Path) -> None:
    hk = {
        "symbols": [
            {
                "symbol": "0700.HK",
                "use": ["put_base", "call_base"],
                "sell_put": {"max_strike": 450},
                "sell_call": {"enabled": True, "min_strike": 550},
                "combo_yield": {"enabled": True, "call": {"min_strike": 560, "max_strike": 700}, "min_dte": 30},
            },
            {
                "symbol": "9992.HK",
                "use": "put_base",
                "sell_put": {"max_strike": 145},
            },
        ]
    }
    us = {
        "symbols": [
            {
                "symbol": "NVDA",
                "use": ["put_base", "call_base"],
                "sell_put": {"max_strike": 150, "min_strike": 100, "min_dte": 20, "max_dte": 45},
                "sell_call": {"enabled": True, "min_strike": 190},
                "combo_yield": {"enabled": True},
            },
            {
                "symbol": "PDD",
                "use": ["put_base"],
                "sell_put": {"max_strike": 85},
            },
        ]
    }
    (root / "user.hk.json").write_text(json.dumps(hk), encoding="utf-8")
    (root / "user.us.json").write_text(json.dumps(us), encoding="utf-8")


def _write_prices(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "generated_at_utc": "2026-11-12T00:00:00Z",
                "prices": {"0700.HK": 403.2, "NVDA": 173.73, "PDD": 79.01},
            }
        ),
        encoding="utf-8",
    )
    return path


def test_config_review_renders_boundaries_prices_and_distances(tmp_path: Path) -> None:
    from src.application.reports.config_review import build_config_review

    configs = tmp_path / "configs"
    configs.mkdir()
    _write_configs(configs)
    prices = _write_prices(tmp_path / "prices.json")

    result = build_config_review(configs_root=configs, runtime_root=tmp_path, prices_file=prices)

    payload = result.payload
    assert payload["schema_version"] == "config_review.v2"
    assert payload["summary"]["symbol_count"] == 4
    assert payload["summary"]["market_counts"] == {"HK": 2, "US": 2}
    assert payload["summary"]["price_available"] == 3
    assert payload["summary"]["price_missing"] == 1
    assert payload["summary"]["put_cap_configured"] == 4
    assert payload["summary"]["call_floor_configured"] == 2
    assert "combo_enabled" not in payload["summary"]
    assert payload["conclusion"]["state"] == "观察"
    assert payload["strike_rejections"]["count"] is None

    markdown = result.detail_markdown
    assert markdown.index("**结论：观察**") < markdown.index("## 行权价边界筛选")
    assert "该期无数据" in markdown
    assert payload["period"]["label"] in markdown
    assert "距离定义：(现价 − 边界) ÷ 边界 × 100%" in markdown
    assert "候选数暂不统计" not in markdown
    assert "÷ 现价" not in markdown
    assert "| 标的 | 现价 | 卖出看跌上限 | 现价相对上限 | 卖出看涨下限 | 现价相对下限 |" in markdown
    assert "| 0700.HK | 403.20 | 450 | 低于 10.4% | 550 | 低于 26.7% |" in markdown
    assert "Combo Yield" not in markdown
    assert "Combo 看涨" not in markdown
    assert "组合增强" not in markdown
    assert "## 配置清单与系统总览" in markdown
    assert "DTE 20–45" in markdown
    assert "| 9992.HK | — | 145 | — |" in markdown
    assert "9992.HK：无数据" in markdown
    assert "| NVDA | 173.73 | 150 | 高于 15.8% | 190 |" in markdown
    assert "配置上限生效" in markdown

    nvda = next(
        symbol
        for market in payload["markets"]
        for symbol in market["symbols"]
        if symbol["symbol"] == "NVDA"
    )
    distances = {item["path"]: item for item in nvda["distances"]}
    assert distances["sell_put.max_strike"]["signed_pct"] == 15.82
    assert distances["sell_put.max_strike"]["binding"] == "config_bound"
    assert distances["sell_put.min_strike"]["binding"] is None
    assert distances["sell_call.min_strike"]["relation"] == "below"
    hk_0700 = next(
        symbol
        for market in payload["markets"]
        for symbol in market["symbols"]
        if symbol["symbol"] == "0700.HK"
    )
    assert "combo_yield" not in hk_0700["strategies"]
    assert all(not item["path"].startswith("combo_yield.") for item in hk_0700["distances"])


def test_config_review_inherits_market_defaults_for_undeclared_fields(tmp_path: Path) -> None:
    from src.application.reports.config_review import build_config_review

    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "system.json").write_text(
        json.dumps(
            {
                "markets": {
                    "hk": {
                        "symbol_defaults": {
                            "sell_put": {"enabled": True, "min_dte": 7, "max_dte": 60},
                            "sell_call": {"enabled": False, "min_dte": 7, "max_dte": 60},
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (configs / "user.hk.json").write_text(
        json.dumps(
            {
                "symbols": [
                    {
                        "symbol": "0700.HK",
                        "sell_put": {"max_strike": 450},
                        "sell_call": {"min_strike": 550},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    result = build_config_review(configs_root=configs, runtime_root=tmp_path)

    assert result.payload["system_config"]["exists"] is True
    row = result.payload["markets"][0]["symbols"][0]
    assert row["strategies"]["sell_put"]["enabled"] is True
    assert row["strategies"]["sell_put"]["enabled_source"] == "market_default"
    assert row["strategies"]["sell_put"]["min_dte"] == 7
    assert row["strategies"]["sell_put"]["dte_source"] == "market_default"
    assert row["strategies"]["sell_call"]["enabled"] is False
    assert row["strategies"]["sell_call"]["enabled_source"] == "market_default"

    assert "启用" in result.detail_markdown
    assert "DTE 7–60（继承）" in result.detail_markdown
    assert "停用" in result.detail_markdown
    assert "仅用于用户配置未声明字段的回退" not in result.detail_markdown
    assert "（继承）" in result.detail_markdown


def test_config_review_marks_missing_market_file_as_data_gap(tmp_path: Path) -> None:
    from src.application.reports.config_review import build_config_review

    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "user.hk.json").write_text(
        json.dumps({"symbols": [{"symbol": "0700.HK", "sell_put": {"max_strike": 450}}]}),
        encoding="utf-8",
    )
    result = build_config_review(configs_root=configs, runtime_root=tmp_path)
    assert any("US" in gap for gap in result.payload["data_gaps"])
    assert result.payload["summary"]["market_counts"] == {"HK": 1}
    assert result.payload["price_source"] == "runtime_scan"


def test_config_review_requires_at_least_one_market_config(tmp_path: Path) -> None:
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.reports.config_review import build_config_review

    configs = tmp_path / "configs"
    configs.mkdir()
    with pytest.raises(AgentToolError) as exc:
        build_config_review(configs_root=configs, runtime_root=tmp_path)
    assert exc.value.code == "REPORT_CONFIG_MISSING"


def test_config_review_rejects_invalid_boundary_values(tmp_path: Path) -> None:
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.reports.config_review import build_config_review

    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "user.hk.json").write_text(
        json.dumps({"symbols": [{"symbol": "0700.HK", "sell_put": {"max_strike": "not-a-number"}}]}),
        encoding="utf-8",
    )
    with pytest.raises(AgentToolError) as exc:
        build_config_review(configs_root=configs, runtime_root=tmp_path)
    assert exc.value.code == "REPORT_CONFIG_INVALID"
    assert "0700.HK.sell_put.max_strike" in " ".join(exc.value.details["errors"])


def test_runtime_brief_prices_use_newest_observation(tmp_path: Path) -> None:
    from src.application.reports.config_review import build_config_review
    from src.application.reports.prices import load_runtime_brief_prices

    configs = tmp_path / "configs"
    configs.mkdir()
    _write_configs(configs)
    lx_state = tmp_path / "output_accounts" / "lx" / "state"
    sy_state = tmp_path / "output_accounts" / "sy" / "state"
    lx_state.mkdir(parents=True)
    sy_state.mkdir(parents=True)
    (lx_state / "daily_decision_brief.HK.current.json").write_text(
        json.dumps(
            {
                "generated_at_utc": "2026-11-11T07:55:03Z",
                "candidate_index": [
                    {"representative": {"metrics": {"symbol": "0700.HK", "spot": 403.2}}},
                    {"representative": {"metrics": {"symbol": "9992.HK", "spot": None}}},
                ],
            }
        ),
        encoding="utf-8",
    )
    (sy_state / "daily_decision_brief.HK.current.json").write_text(
        json.dumps(
            {
                "generated_at_utc": "2026-11-10T07:55:03Z",
                "candidate_index": [
                    {"representative": {"metrics": {"symbol": "0700.HK", "spot": 999.0}}},
                ],
            }
        ),
        encoding="utf-8",
    )
    snapshot = load_runtime_brief_prices(tmp_path, markets=["HK"])
    assert snapshot.get("0700.HK").price == 403.2
    assert snapshot.get("9992.HK") is None

    result = build_config_review(configs_root=configs, runtime_root=tmp_path)
    assert snapshot.source == "runtime_daily_brief"
    assert snapshot.observed_at_utc == "2026-11-11T07:55:03Z"
    assert result.payload["price_source"] == "runtime_scan"
    assert result.payload["price_observed_at_utc"] is None
    assert result.payload["summary"]["price_available"] == 0
    assert "| 0700.HK | — |" in result.detail_markdown
    assert any("成功扫描" in gap for gap in result.payload["data_gaps"])


def test_prices_file_rejects_missing_and_invalid_entries(tmp_path: Path) -> None:
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.reports.prices import load_prices_file

    missing = tmp_path / "missing.json"
    with pytest.raises(AgentToolError) as missing_exc:
        load_prices_file(missing)
    assert missing_exc.value.code == "REPORT_PRICES_INVALID"

    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps({"prices": {"NVDA": 0}}), encoding="utf-8")
    with pytest.raises(AgentToolError) as invalid_exc:
        load_prices_file(invalid)
    assert invalid_exc.value.code == "REPORT_PRICES_INVALID"
    assert "NVDA" in invalid_exc.value.details["errors"][0]


@pytest.mark.parametrize("side,field", [
    ("sell_put", "min_strike"), ("sell_put", "max_strike"),
    ("sell_call", "min_strike"), ("sell_call", "max_strike"),
])
@pytest.mark.parametrize("mode", ["omitted", "number", "null", "zero"])
def test_strike_override_matches_builder_and_report_cli(tmp_path, side, field, mode):
    import contextlib
    import io
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.config_defaults import default_config
    from src.application.layered_config import build_layered_runtime_config_from_user_config
    from src.application.reports.config_review import build_config_review
    from src.interfaces.cli.main import main

    system = default_config()
    for name in ("sell_put", "sell_call"):
        system["markets"]["us"]["symbol_defaults"][name] = {
            "enabled": True, "strategy": "insurance_underwriting", "min_dte": 7,
            "max_dte": 30, "min_strike": 100, "max_strike": 200,
        }
    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "system.json").write_text(json.dumps(system))
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"prices": {"NVDA": 150}}))
    values = {"number": 175, "null": None, "zero": 0}
    section = {} if mode == "omitted" else {field: values[mode]}
    user = {"accounts": ["demo"],
            "account_settings": {"demo": {"type": "futu", "futu": {"account_id": "REAL_00000000"}}},
            "symbols": [{"symbol": "NVDA", side: section}]}
    (configs / "user.us.json").write_text(json.dumps(user))
    builder_args = dict(repo_root=tmp_path, market="us", user_config=user, system_config=system)
    if mode == "zero":
        # Existing difference: canonical config rejects zero; this report preserves it.
        with pytest.raises(AgentToolError) as caught:
            build_layered_runtime_config_from_user_config(**builder_args)
        assert caught.value.code == "CONFIG_ERROR"
        expected = 0
    else:
        canonical, _ = build_layered_runtime_config_from_user_config(**builder_args)
        expected = canonical["symbols"][0][side][field]
    report = build_config_review(configs_root=configs, runtime_root=tmp_path, prices_file=prices)
    row = report.payload["markets"][0]["symbols"][0]
    assert row["strategies"][side][field] == expected
    if mode in {"null", "zero"}:
        path = f"{side}.{field}"
        assert all(entry["path"] != path for entry in row["distances"])
        assert all(entry["path"] != path for entry in report.payload["boundary_assessments"])
    if mode == "null":
        assert expected is None
        label = "上限" if field == "max_strike" else "下限"
        side_label = "卖Put" if side == "sell_put" else "卖Call"
        detail = next(line for line in report.detail_markdown.splitlines() if line.startswith("- NVDA："))
        section = detail.split(side_label + "（", 1)[1].split("；卖", 1)[0]
        assert f"{label}未设置" in section
        if (side, field) == ("sell_put", "max_strike"):
            assert report.summary["put_cap_configured"] == 0
        elif (side, field) == ("sell_call", "min_strike"):
            assert report.summary["call_floor_configured"] == 0
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        rc = main(["report", "run", "config_review", "--dry-run", "--json",
                   "--runtime-root", str(tmp_path), "--configs-root", str(configs),
                   "--prices-file", str(prices)])
    assert rc == 0
    envelope = json.loads(captured.getvalue())
    payload = json.loads(next(a["content"] for a in envelope["artifacts"] if a["name"] == "report.json"))
    assert payload["markets"][0]["symbols"][0]["strategies"][side][field] == expected
    assert not (tmp_path / "reports").exists()


@pytest.mark.parametrize("invalid", [False, "invalid", float("inf")])
def test_null_support_does_not_turn_invalid_strike_into_default(tmp_path, invalid):
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.reports.config_review import build_config_review

    (tmp_path / "system.json").write_text(json.dumps({"markets": {"us": {"symbol_defaults": {
        "sell_put": {"max_strike": 200}}}}}))
    (tmp_path / "user.us.json").write_text(json.dumps({"symbols": [
        {"symbol": "NVDA", "sell_put": {"max_strike": invalid}}]}))
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"prices": {"NVDA": 150}}))
    with pytest.raises(AgentToolError) as caught:
        build_config_review(configs_root=tmp_path, runtime_root=tmp_path, prices_file=prices)
    assert caught.value.code == "REPORT_CONFIG_INVALID"


def _sanitized_weekly_sample(tmp_path, monkeypatch):
    """Small synthetic projection of the reviewed 2026-12-06 sample shapes."""
    from datetime import datetime, timezone
    from src.application.reports import config_review
    from src.application.reports.prices import PriceObservation, PriceSnapshot
    from src.application.reports.strike_metrics import EVIDENCE_SCHEMA, review_window

    now = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
    hk = ["0883.HK", "9992.HK", "0700.HK", "3690.HK"]
    us = ["TOST", "FUTU", "SPCX", "GOOGL", "NFLX", "SPY", "NVDA", "PDD", "AAPL", "AMD", "MSFT"]
    calls = {"9992.HK", "FUTU", "0700.HK", "3690.HK", "NVDA", "PDD", "AAPL", "AMD", "MSFT"}
    configs = tmp_path / "configs"
    configs.mkdir()
    observations, snapshots = {}, []
    for market, symbols in [("HK", hk), ("US", us)]:
        settings, decisions, scopes = [], [], []
        for symbol in symbols:
            cap = {"TOST": 15, "0883.HK": 18, "SPCX": 110, "GOOGL": 240}.get(symbol, 100)
            floor = 160 if symbol == "9992.HK" else 100
            put = {"max_strike": cap, "enabled": symbol != "NFLX", "min_dte": 7, "max_dte": 60}
            setting = {"symbol": symbol, "sell_put": put}
            if symbol in calls:
                setting["sell_call"] = {"enabled": True, "min_strike": floor}
            settings.append(setting)
            if symbol != "SPY":
                spot = {"TOST": 35.56, "0883.HK": 21.26, "9992.HK": 130, "FUTU": 70}.get(symbol, cap * 1.201)
                observations[symbol] = PriceObservation(symbol, spot, "fixture", "2026-12-04T08:00:00Z")
            for mode in ["put"] + (["call"] if symbol in calls else []):
                scopes.append([symbol, mode])
                for index in range(30 if symbol == "0883.HK" else 3):
                    if symbol == "SPY":
                        continue
                    value = cap if mode == "put" else floor
                    reason = None
                    if symbol == "TOST":
                        value, reason = None, "contract_ineligible"
                    elif symbol == "0883.HK" and index < 20:
                        reason = "put_strike_above_max"
                    elif mode == "call" and symbol in {"9992.HK", "FUTU"}:
                        value = (186.46 + index) if symbol == "9992.HK" else (103.55 + index)
                        reason = "call_strike_below_min"
                    elif symbol == "GOOGL":
                        reason = "hard_capacity_put"
                    rejects = [{"reason": reason, "threshold": value}] if reason else []
                    if symbol == "0883.HK" and 4 <= index < 20:
                        rejects.append({"reason": "return_annualized", "threshold": 0.1})
                    decisions.append({"candidate_id": f"{symbol}-{mode}-{index}", "symbol": symbol,
                                      "strategy_mode": mode, "contract_symbol": f"{symbol}-OPT-{index % 6}",
                                      "normalized_input": {"policy_max_strike" if mode == "put" else "policy_min_strike": value},
                                      "opening_decision": {"accepted": not rejects, "rejects": rejects}})
        (configs / f"user.{market.lower()}.json").write_text(json.dumps({"symbols": settings}))
        snapshots.append({"run_id": f"sample-{market}", "account": "fixture", "market": market,
                          "scan_mode": "standard", "sealed_at_utc": "2026-12-03T04:00:00Z", "content_sha256": "a" * 64,
                          "strike_boundary_reason_codes_version": 1,
                          "universe": {"status": "partial", "affected_scopes": [{"symbol": symbols[0], "strategy_mode": "put", "reason": "implied_volatility_non_positive"}]},
                          "scope_keys": scopes, "candidate_decisions": decisions})
    evidence = {"schema_version": EVIDENCE_SCHEMA, "period": review_window(now), "exported_at_utc": now.isoformat(),
                "snapshots": snapshots, "errors": [], "source": {}, "excluded_runs": 0}
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps(evidence))
    snapshot = PriceSnapshot(observations, "runtime_scan", diagnostics=("US fallback from failed run sample-failed-US",))
    monkeypatch.setattr(config_review, "resolve_price_snapshot", lambda **kwargs: snapshot)
    return config_review.build_config_review(runtime_root=tmp_path, configs_root=configs, candidate_evidence_file=path, now=now)


def test_sanitized_sample_mobile_body_and_full_detail(tmp_path, monkeypatch):
    import re
    result = _sanitized_weekly_sample(tmp_path, monkeypatch)
    text = result.markdown
    assert visible_chars(text) <= 500
    assert len(text) <= 750
    assert len(text.splitlines()) <= 20
    assert len(re.findall(r"^\d+\. ", text, re.M)) == 2
    assert "|" not in text and "…" not in text
    for phrase in ["无需改单", "其余无需调整", "调上限即可解决", "受 avg_cost×1.02 主导"]:
        assert phrase not in text
    assert_short_language(text)
    for phrase in ["20/30", "186.46", "候选评估通过观测次数 10（含重复扫描，非独立交易机会/订单）"]:
        assert phrase in result.detail_markdown
    assert "NFLX" not in text.split("**数据提示**")[0]
    assert result.summary["disabled_boundaries"] == ["US NFLX sell_put"]
    assert result.summary["put_cap_configured"] == 14
    assert "NFLX" not in result.summary["put_config_bound"]
    nflx = next(row for market in result.payload["markets"] for row in market["symbols"] if row["symbol"] == "NFLX")
    assert all(item["binding"] is None for item in nflx["distances"])
    assert len(result.payload["boundary_assessments"]) == 24
    assert "sample-failed-US" in result.detail_markdown and "sample-failed-US" not in text
    assert "判定门槛" in result.detail_markdown and "2026-12-04T08:00:00Z" in result.detail_markdown
    assert "| NFLX | 120.10 | 停用 | — |" in result.detail_markdown
    # Outputs stay inside pytest's disposable task directory; no runtime IO.
    (tmp_path / "report.md").write_text(text)
    (tmp_path / "detail.md").write_text(result.detail_markdown)


def _short_scenario(tmp_path, monkeypatch, *, case="normal", stamps=None):
    from datetime import datetime, timezone
    from src.application.reports import config_review
    from src.application.reports.prices import PriceObservation, PriceSnapshot
    from src.application.reports.strike_metrics import EVIDENCE_SCHEMA, review_window

    now = datetime(2026, 12, 6, 16 if case == "complete_week" else 12, tzinfo=timezone.utc)
    configs = tmp_path / "configs"
    configs.mkdir()
    if case != "missing_config":
        (configs / "user.hk.json").write_text('{"symbols":[]}')
    if case != "missing_system":
        (configs / "system.json").write_text('{}')
    (configs / "user.us.json").write_text(json.dumps({"symbols": [
        {"symbol": symbol, "sell_put": {"max_strike": 100, "enabled": True}} for symbol in ["NVDA", "PDD"]]}))
    stamps = stamps or ["2026-12-04T08:00:00Z"] * 2
    observations = {symbol: PriceObservation(symbol, 120 if case == "recommend" else 100, "fixture", stamp)
                    for symbol, stamp in zip(["NVDA", "PDD"], stamps)}
    if case == "missing_price":
        observations.pop("PDD")
    snapshot = PriceSnapshot(observations, "fixture", data_gaps=("US 扫描行情不可用",) if case == "price_gap" else ())
    monkeypatch.setattr(config_review, "resolve_price_snapshot", lambda **kwargs: snapshot)
    snapshots = []
    for day in range(3):
        decisions = []
        for symbol in ["NVDA", "PDD"]:
            for index in range(10):
                rejects = [{"reason": "put_strike_above_max", "threshold": 100}] if case == "recommend" else []
                decisions.append({"candidate_id": f"{symbol}-{index}", "symbol": symbol, "strategy_mode": "put",
                                  "contract_symbol": f"{symbol}-OPT-{index}", "normalized_input": {"policy_max_strike": 100},
                                  "opening_decision": {"accepted": not rejects, "rejects": rejects}})
        snapshots.append({"run_id": f"fixture-{day}", "account": "fixture", "market": "US", "scan_mode": "standard",
                          "sealed_at_utc": f"2026-12-{day + 1:02d}T04:00:00Z", "content_sha256": "a" * 64,
                          "strike_boundary_reason_codes_version": 1,
                          "scope_keys": [["NVDA", "put"], ["PDD", "put"]],
                          "universe": {"status": "complete", "affected_scopes": []}, "candidate_decisions": decisions})
    path = tmp_path / "evidence.json"
    path.write_text(json.dumps({"schema_version": EVIDENCE_SCHEMA, "period": review_window(now),
                                "exported_at_utc": now.isoformat(), "snapshots": [] if case == "unavailable" else snapshots,
                                "errors": [], "source": {}, "excluded_runs": 0}))
    return config_review.build_config_review(runtime_root=tmp_path, configs_root=configs, candidate_evidence_file=path, now=now)


@pytest.mark.parametrize("case,state,present,absent", [
    ("normal", "无需调整", [], ["数据提示", "行情不完整", "历史记录缺失", "配置缺失"]),
    ("missing_price", "观察", ["PDD 缺现价"], ["行情不完整", "历史记录缺失", "配置缺失"]),
    ("missing_config", "观察", ["部分配置缺失"], ["行情不完整", "历史记录缺失", "历史记录不完整"]),
    ("missing_system", "观察", ["部分配置缺失"], ["行情不完整", "历史记录缺失", "历史记录不完整"]),
    ("price_gap", "观察", ["部分行情不完整"], ["配置缺失", "历史记录缺失"]),
    ("recommend", "建议调整", ["已达到复核条件", "请确认该边界是否仍符合策略意图"], ["数据提示"]),
    ("unavailable", "观察", ["历史记录缺失"], ["行情不完整", "历史记录不完整"]),
    ("complete_week", "无需调整", ["完整自然周，右端不含"], ["截断", "未完整周"]),
])
def test_short_body_scenarios_have_precise_notes(tmp_path, monkeypatch, case, state, present, absent):
    result = _short_scenario(tmp_path, monkeypatch, case=case)
    assert f"**结论：{state}**" in result.markdown
    for phrase in present:
        assert phrase in result.markdown
    for phrase in absent:
        assert phrase not in result.markdown
    assert "\n\n\n" not in result.markdown
    assert "| --- |" not in result.markdown
    assert_short_language(result.markdown)
    if case in {"normal", "missing_price", "missing_config", "missing_system", "unavailable"}:
        assert "1. " not in result.markdown


@pytest.mark.parametrize("stamp", ["bad", "2026-12-04T08:00:00", "", None])
def test_bad_price_timestamp_degrades_without_crashing(tmp_path, monkeypatch, stamp):
    result = _short_scenario(tmp_path, monkeypatch, stamps=[stamp, stamp])
    assert result.payload["conclusion"]["state"] == "观察"
    assert "时间未知" in result.markdown
    assert "\n\n\n" not in result.markdown


@pytest.mark.parametrize("stamps,expected", [
    (["2026-12-04T15:51:00+08:00", "2026-12-04T08:00:00Z"], "US 12/04 15:51～12/04 16:00"),
    (["2026-12-04T08:00:01Z", "2026-12-04T08:00:49Z"], "US 12/04 16:00\n"),
    (["bad", "2026-12-04T08:00:00Z"], "US 12/04 16:00（部分时间未知）"),
])
def test_price_times_sorted_by_instant_and_deduplicated_by_minute(tmp_path, monkeypatch, stamps, expected):
    result = _short_scenario(tmp_path, monkeypatch, stamps=stamps)
    assert expected in result.markdown
    assert "16:00～12/04 16:00" not in result.markdown


def test_detail_keeps_all_bounds_and_human_readable_facts(tmp_path, monkeypatch):
    result = _sanitized_weekly_sample(tmp_path, monkeypatch)
    text = result.detail_markdown
    assert "卖Call：未配置" in text
    assert "卖Call（未声明）" not in text
    assert "生效值：186.46、187.46、188.46" in text
    assert "同值拒绝共现：return_annualized（16次）" in text
    assert "无同值样本原因：候选均在策略前淘汰" in text
    assert "None" not in text and "[{'reason':" not in text and "=[]" not in text
    assert "\n\n\n" not in text
    assert "\n\n## 美股" in text
    assert "部分历史记录不完整" in result.markdown
    assert "现价 35.56，+137.1%" in result.markdown
    assert "现价 21.26，+18.1%" in result.markdown


def test_merged_policy_item_limits_symbols_and_single_value(tmp_path, monkeypatch):
    from copy import deepcopy
    from src.application.reports.config_review import _render_short
    result = _sanitized_weekly_sample(tmp_path, monkeypatch)
    payload = deepcopy(result.payload)
    call = next(row for row in payload["boundary_assessments"] if row["symbol"] == "9992.HK" and row["path"] == "sell_call.min_strike")
    call["observed_policy_values"] = [186.46]
    payload["boundary_assessments"] = [{**call, "symbol": f"CALL{i}"} for i in range(10)]
    text = _render_short(payload)
    assert "186.46" not in text
    assert "等 10 标的" in text
    assert "**暂不据此调整**" in text
    assert "1. " not in text
    assert "CALL2" not in text
    assert len(text) <= 750 and len(text.splitlines()) <= 20


@pytest.mark.parametrize("stamp", ["bad", "2026-12-04T08:00:00", "", None])
def test_prices_file_invalid_time_is_safe_end_to_end(tmp_path, monkeypatch, stamp):
    from datetime import datetime, timezone
    from src.application.reports.config_review import build_config_review
    _short_scenario(tmp_path, monkeypatch)
    monkeypatch.undo()  # Exercise the real price-file loader as well as rendering.
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"generated_at_utc": stamp, "prices": {"NVDA": 100, "PDD": 100}}))
    result = build_config_review(runtime_root=tmp_path, configs_root=tmp_path / "configs", prices_file=prices,
                                 candidate_evidence_file=tmp_path / "evidence.json",
                                 now=datetime(2026, 12, 6, 12, tzinfo=timezone.utc))
    assert result.payload["conclusion"]["state"] == "观察"
    assert "时间未知" in result.markdown
    assert "\n\n\n" not in result.markdown


def test_detail_exposes_secondary_strike_bounds(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from src.application.reports.config_review import build_config_review
    _short_scenario(tmp_path, monkeypatch)
    path = tmp_path / "configs/user.us.json"
    path.write_text(json.dumps({"symbols": [{"symbol": "NVDA", "sell_put": {"min_strike": 80, "max_strike": 100},
                                             "sell_call": {"min_strike": 110, "max_strike": 150}}]}))
    result = build_config_review(runtime_root=tmp_path, configs_root=path.parent,
                                 candidate_evidence_file=tmp_path / "evidence.json",
                                 now=datetime(2026, 12, 6, 12, tzinfo=timezone.utc))
    line = next(line for line in result.detail_markdown.splitlines() if line.startswith("- NVDA："))
    assert "卖Put（未声明）：下限 80；上限 100" in line
    assert "卖Call（未声明）：下限 110；上限 150" in line


def visible_chars(markdown: str) -> int:
    """Display characters: remove Markdown styling/list markers and whitespace.

    Chinese, Latin letters, digits and punctuation each count as one character.
    """
    import re
    plain = re.sub(r"(?m)^\s*(?:#{1,6}\s+|\d+\.\s+)", "", markdown)
    plain = plain.replace("**", "").replace("`", "")
    return len(re.sub(r"\s", "", plain))


def assert_short_language(text: str) -> None:
    assert visible_chars(text) <= 500
    for phrase in ["N=", "R/N", "指标A", "指标B", "policy_min_strike", "policy_max_strike", "sell_put", "sell_call",
                   "20/30", "4/30", "4合约/1天", "186.46", "维护侧", "正在处理", "观测次数", "重复扫描"]:
        assert phrase not in text
    assert "\n\n\n" not in text


def test_visible_character_count_removes_only_format_and_whitespace():
    assert visible_chars("# 测试 A1！\n\n1. **确认** `18`\n") == len("测试A1！确认18")


def test_sample_lists_only_actionable_confirmations(tmp_path, monkeypatch):
    result = _sanitized_weekly_sample(tmp_path, monkeypatch)
    assert_short_language(result.markdown)
    assert "请确认是否仍保留卖Put意图" in result.markdown
    assert "请确认是否仍愿以 18 作为买入/卖Put上限" in result.markdown
    assert "现有数据不足以直接给新数值" in result.markdown
    assert "**暂不据此调整**：9992.HK、FUTU 卖Call" in result.markdown
    assert "3. " not in result.markdown
    assert "停用项（NFLX 卖Put）未计入" in result.markdown
    for phrase in ["20/30", "4合约/1天", "186.46", "候选评估通过观测次数 10", "含重复扫描，非独立交易机会/订单"]:
        assert phrase in result.detail_markdown
