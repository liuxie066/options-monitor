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


def test_config_review_collects_boundaries_prices_and_distances(tmp_path: Path) -> None:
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
    assert "conclusion" not in payload
    assert "boundary_assessments" not in payload
    assert payload["strike_rejections"]["count"] is None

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
    if mode == "null":
        assert expected is None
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


def test_sample_retains_raw_evidence(tmp_path, monkeypatch):
    result = _sanitized_weekly_sample(tmp_path, monkeypatch)
    assert result.payload["markets"]
    assert result.payload["rules"]
    assert result.payload["strike_rejections"]["decision_count"] > 0
    assert result.evidence["snapshots"]
    assert "conclusion" not in result.payload
    assert "boundary_assessments" not in result.payload
    assert result.summary["disabled_boundaries"] == ["US NFLX sell_put"]
    assert result.summary["put_cap_configured"] == 14
    assert "NFLX" not in result.summary["put_config_bound"]
    nflx = next(row for market in result.payload["markets"] for row in market["symbols"] if row["symbol"] == "NFLX")
    assert all(item["binding"] is None for item in nflx["distances"])


def test_config_review_preserves_microsecond_precision_and_monday_boundary(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from src.application.reports import config_review
    from src.application.reports.strike_metrics import review_window

    configs = tmp_path / "configs"
    configs.mkdir()
    (configs / "user.us.json").write_text(
        json.dumps({"symbols": [{"symbol": "NVDA", "sell_put": {"enabled": True, "max_strike": 120}}]}),
        encoding="utf-8",
    )
    prices = tmp_path / "prices.json"
    prices.write_text(
        json.dumps({"generated_at_utc": "2026-11-12T03:00:00Z", "prices": {"NVDA": 115.0}}),
        encoding="utf-8",
    )

    now_midweek = datetime(2026, 11, 12, 4, 0, 0, 654321, tzinfo=timezone.utc)
    midweek = config_review.build_config_review(
        runtime_root=tmp_path,
        configs_root=configs,
        prices_file=prices,
        now=now_midweek,
    )
    assert midweek.payload["generated_at_utc"] == "2026-11-12T04:00:00.654321Z"
    gen_dt = datetime.fromisoformat(midweek.payload["generated_at_utc"].replace("Z", "+00:00"))
    end_dt = datetime.fromisoformat(midweek.payload["period"]["end_utc"].replace("Z", "+00:00"))
    exp_dt = datetime.fromisoformat(midweek.evidence["exported_at_utc"].replace("Z", "+00:00"))
    assert end_dt <= gen_dt
    assert exp_dt <= gen_dt

    now_monday_subsecond = datetime(2026, 11, 16, 0, 0, 0, 654321, tzinfo=ZoneInfo("Asia/Shanghai"))
    monday = config_review.build_config_review(
        runtime_root=tmp_path,
        configs_root=configs,
        prices_file=prices,
        now=now_monday_subsecond,
    )
    assert monday.payload["generated_at_utc"] == "2026-11-15T16:00:00.654321Z"
    assert monday.payload["period"]["end_utc"] == "2026-11-15T16:00:00.654321Z"
    assert monday.evidence["exported_at_utc"] == "2026-11-15T16:00:00.654321Z"
    monday_gen = datetime.fromisoformat(monday.payload["generated_at_utc"].replace("Z", "+00:00"))
    monday_end = datetime.fromisoformat(monday.payload["period"]["end_utc"].replace("Z", "+00:00"))
    monday_exp = datetime.fromisoformat(monday.evidence["exported_at_utc"].replace("Z", "+00:00"))
    assert monday_end <= monday_gen
    assert monday_exp <= monday_gen
    assert review_window(monday_gen) == review_window(monday_end)
    assert monday.payload["period"]["complete_week"] is False
    assert monday.payload["period"]["window_kind"] == "week_to_as_of"
