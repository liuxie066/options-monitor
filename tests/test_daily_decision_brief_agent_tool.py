from __future__ import annotations

import pytest

from datetime import datetime, timezone
from pathlib import Path


_AFTER_PLANNING_WINDOW = datetime(2026, 7, 19, 21, 0, tzinfo=timezone.utc)


def _brief(*, valid_until: str = "2026-07-19T20:00:00+00:00", run_id: str = "run-tool") -> dict:
    return {
        "schema_version": "daily_decision_brief.v1",
        "market": "US",
        "market_trading_date": "2026-07-19",
        "account": "lx",
        "revision": 999,
        "run_id": run_id,
        "generated_at_utc": "2026-07-19T13:40:00+00:00",
        "data_as_of_utc": "2026-07-19T13:39:00+00:00",
        "valid_until_utc": valid_until,
        "status": "ready",
        "actionability": "live_actionable",
        "strategy_summary": "test",
        "actions": [],
        "positions": [],
        "capacity": {},
        "candidates": {"sell_put": [], "covered_call": [], "combo_yield": []},
        "rejections": {},
        "events": [],
        "data_gaps": [],
        "source_artifacts": [],
    }


def test_read_view_supports_latest_day_revision_and_effective_planning_only(tmp_path: Path) -> None:
    from src.application.agent_tools.daily_brief import read_daily_brief_view
    from src.application.daily_decision_brief_repository import persist_daily_decision_brief_success

    lifecycle = persist_daily_decision_brief_success(base=tmp_path, brief=_brief())
    latest = read_daily_brief_view(
        base=tmp_path, account="LX", market="us", now_utc=_AFTER_PLANNING_WINDOW,
    )
    by_day = read_daily_brief_view(
        base=tmp_path, account="lx", market="US", market_trading_date="2026-07-19",
        now_utc=_AFTER_PLANNING_WINDOW,
    )
    exact = read_daily_brief_view(
        base=tmp_path, account="lx", market="US", market_trading_date="2026-07-19",
        revision=lifecycle["brief"]["revision"], now_utc=_AFTER_PLANNING_WINDOW,
    )

    assert latest["available"] is True
    assert latest["effective_actionability"] == "planning_only"
    assert "当前已不在可执行时段，仅供规划参考。" in latest["rendered_markdown"]
    assert by_day["brief"]["revision"] == exact["brief"]["revision"] == 0
    assert latest["brief"]["actionability"] == "live_actionable"


def test_read_view_strips_retired_ai_overlay_from_historical_brief(tmp_path: Path) -> None:
    import json

    from src.application.agent_tools.daily_brief import read_daily_brief_view
    from src.application.daily_decision_brief_repository import (
        persist_daily_decision_brief_success,
    )

    lifecycle = persist_daily_decision_brief_success(base=tmp_path, brief=_brief())
    for path in (lifecycle["paths"]["revision"], lifecycle["paths"]["current"]):
        historical = json.loads(path.read_text(encoding="utf-8"))
        historical["ai_decision_advice"] = {
            "status": "completed", "summary": "AI建议-RETIRED-MUST-NOT-LEAK",
        }
        historical["ai_decision_advice_evidence_index"] = {"source": "RETIRED-EVIDENCE-MUST-NOT-LEAK"}
        path.write_text(json.dumps(historical), encoding="utf-8")

    view = read_daily_brief_view(base=tmp_path, account="lx", market="us", now_utc=_AFTER_PLANNING_WINDOW)

    assert view["available"] is True
    assert "ai_decision_advice" not in view["brief"]
    assert "ai_decision_advice_evidence_index" not in view["brief"]
    assert "AI建议-RETIRED-MUST-NOT-LEAK" not in view["rendered_markdown"]
    assert "RETIRED-EVIDENCE-MUST-NOT-LEAK" not in str(view)


def test_read_view_reports_unavailable_and_revision_requires_date(tmp_path: Path) -> None:
    from src.application.agent_tools.daily_brief import read_daily_brief_view

    unavailable = read_daily_brief_view(base=tmp_path, account="lx", market="US")
    assert unavailable["available"] is False
    assert unavailable["reason"] == "state_invalid"
    assert unavailable["coverage"]["status"] == "unavailable"
    assert unavailable["freshness"]["effective_actionability"] == "unavailable"
    assert unavailable["source"]["state_path"] == ".../daily_decision_brief.US.current.json"
    assert str(tmp_path) not in str(unavailable)
    assert "不可用" in unavailable["rendered_markdown"]

    with pytest.raises(ValueError) as _caught:
        read_daily_brief_view(base=tmp_path, account="lx", market="US", revision=0)
    exc = _caught.value
    assert "market_trading_date is required" in str(exc)


def test_agent_tool_is_pure_read_and_returns_structured_contract(monkeypatch, tmp_path: Path) -> None:
    import src.application.agent_tools.daily_brief as mod
    from src.application.daily_decision_brief_repository import persist_daily_decision_brief_success

    persist_daily_decision_brief_success(base=tmp_path, brief=_brief(valid_until="2026-07-20T20:00:00+00:00"))
    monkeypatch.setattr(mod, "repo_base", lambda: tmp_path)
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("OM_ENV_FILE", raising=False)

    data, warnings, meta = mod.DAILY_DECISION_BRIEF_READ_TOOL.call({"account": "lx", "market": "US"})

    assert mod.DAILY_DECISION_BRIEF_READ_TOOL.is_pure_read() is True
    assert data["schema_version"] == "daily_decision_brief_read.output.v1"
    assert data["available"] is True
    assert data["brief"]["revision"] == 0
    assert data["coverage"] == {
        "status": "ready", "reason": "ok", "action_count": 0,
        "position_count": 0, "data_gap_count": 0, "source_artifact_count": 0,
    }
    assert data["source"]["state_path"] == ".../daily_decision_brief.US.current.json"
    assert data["freshness"]["effective_actionability"] == "planning_only"
    assert str(tmp_path) not in str(data)
    assert warnings == []
    assert meta == {"read_only": True, "state_path": ".../daily_decision_brief.US.current.json"}


def test_agent_tool_rejects_invalid_revision_contract() -> None:
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.agent_tools.daily_brief import DAILY_DECISION_BRIEF_READ_TOOL

    invalid_payloads = (
        {"account": "lx", "market": "US", "revision": 0},
        {"account": "lx", "market": "US", "date": "2026-07-19", "revision": -1},
        {"account": "lx", "market": "US", "date": "2026-07-19", "revision": 1.5},
        {"account": "lx", "market": "US", "date": "2026-07-19", "revision": True},
        {"account": "lx", "market": "US", "date": "2026-07-19", "revision": "1"},
    )
    for payload in invalid_payloads:
        with pytest.raises(AgentToolError) as _caught:
            DAILY_DECISION_BRIEF_READ_TOOL.call(payload)
        exc = _caught.value
        assert exc.code == "INPUT_ERROR"


def test_agent_tool_manifest_declares_side_effect_free_read() -> None:
    from src.application.agent_tools.daily_brief import DAILY_DECISION_BRIEF_READ_TOOL

    manifest = DAILY_DECISION_BRIEF_READ_TOOL.to_manifest()

    assert manifest["read_only"] is True
    assert manifest["side_effects"] == []
    assert manifest["risk_level"] == "read_only"
    assert manifest["requires_confirm"] is False
    assert manifest["annotations"]["idempotent"] is True


def test_agent_tool_masks_state_invalid_source_path(monkeypatch, tmp_path: Path) -> None:
    import src.application.agent_tools.daily_brief as mod

    raw_path = tmp_path / "private" / "daily_decision_brief.US.current.json"
    monkeypatch.setattr(
        mod, "read_latest_daily_decision_brief",
        lambda **_kwargs: {
            "available": False, "reason": "state_invalid",
            "error": f"invalid state at {raw_path}", "brief": None, "path": raw_path,
            "latest_attempt": {"available": False, "reason": "state_invalid", "account": "lx", "market": "US"},
        },
    )

    data = mod.read_daily_brief_view(base=tmp_path, account="lx", market="US")

    assert data["available"] is False
    assert data["reason"] == "state_invalid"
    assert data["source"]["state_path"] == ".../daily_decision_brief.US.current.json"
    assert str(tmp_path) not in str(data)
    assert "error" not in data


def test_agent_tool_reads_env_runtime_root_then_repo_fallback(monkeypatch, tmp_path: Path) -> None:
    import src.application.agent_tools.daily_brief as mod
    from src.application.daily_decision_brief_repository import persist_daily_decision_brief_success

    repo_root = tmp_path / "repo"
    runtime_root = tmp_path / "runtime"
    persist_daily_decision_brief_success(base=repo_root, brief=_brief(run_id="repo-r0"))
    persist_daily_decision_brief_success(base=runtime_root, brief=_brief(run_id="runtime-r0"))
    runtime_r1 = persist_daily_decision_brief_success(base=runtime_root, brief=_brief(run_id="runtime-r1"))
    monkeypatch.setattr(mod, "repo_base", lambda: repo_root)
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(runtime_root))
    monkeypatch.delenv("OM_ENV_FILE", raising=False)

    payload = {
        "account": "lx", "market": "US", "date": "2026-07-19",
        "revision": runtime_r1["brief"]["revision"],
    }
    runtime_data, runtime_warnings, _runtime_meta = mod.DAILY_DECISION_BRIEF_READ_TOOL.call(payload)
    assert runtime_data["brief"]["revision"] == 1
    assert runtime_data["brief"]["run_id"] == "runtime-r1"
    assert runtime_warnings == []

    monkeypatch.delenv("OM_RUNTIME_ROOT")
    payload["revision"] = 0
    repo_data, repo_warnings, _repo_meta = mod.DAILY_DECISION_BRIEF_READ_TOOL.call(payload)
    assert repo_data["brief"]["revision"] == 0
    assert repo_data["brief"]["run_id"] == "repo-r0"
    assert repo_warnings == []


def test_latest_query_aggregates_enabled_scopes_and_never_writes_delivery_state(monkeypatch, tmp_path: Path) -> None:
    from copy import deepcopy

    import src.application.agent_tools.daily_brief as mod
    from src.application.daily_decision_brief_repository import persist_daily_decision_brief_success

    for account, market in (("lx", "HK"), ("lx", "US")):
        brief = deepcopy(_brief(run_id=f"run-{account}-{market.lower()}"))
        brief["account"] = account
        brief["market"] = market
        brief["funds"] = {
            "cash_total_by_currency": {"HKD" if market == "HK" else "USD": 100_000.0},
            "option_opening_available_by_currency": {"HKD" if market == "HK" else "USD": 60_000.0},
            "available": True, "reason": "ok",
        }
        persist_daily_decision_brief_success(base=tmp_path, brief=brief)

    delivery_path = tmp_path / "output_accounts" / "lx" / "state" / "daily_decision_brief.US.delivery.json"
    delivery_path.write_bytes(b'{"sentinel":true}\n')
    before = delivery_path.read_bytes()
    monkeypatch.setattr(
        mod, "_enabled_daily_brief_scopes",
        lambda **_kwargs: [("lx", "HK"), ("lx", "US"), ("sy", "US")],
    )

    data = mod.read_daily_brief_view(
        base=tmp_path, now_utc=datetime(2026, 7, 19, 14, 0, tzinfo=timezone.utc),
    )

    assert data["available"] is True
    assert data["reason"] == "partial"
    assert [(item["query"]["account"], item["query"]["market"]) for item in data["sections"]] == [
        ("lx", "HK"), ("lx", "US"), ("sy", "US"),
    ]
    assert data["coverage"] == {
        "status": "partial", "reason": "partial", "section_count": 3,
        "available_section_count": 2, "unavailable_section_count": 1,
    }
    assert data["rendered_markdown"].count("## OM · 决策简报 · lx") == 2
    assert "## OM · 决策简报 · sy" in data["rendered_markdown"]
    assert "部分账户或市场的成功扫描快照暂不可用" in data["rendered_markdown"]
    assert "revision" not in data["rendered_markdown"]
    assert delivery_path.read_bytes() == before


def test_agent_tool_default_query_has_no_required_scope() -> None:
    from src.application.agent_tools.daily_brief import DAILY_DECISION_BRIEF_READ_TOOL

    manifest = DAILY_DECISION_BRIEF_READ_TOOL.to_manifest()

    assert manifest["input_json_schema"].get("required") in (None, [])
    assert manifest["safe_default_input"] == {}
    assert manifest["examples"][0] == {"input": {}}
    assert "期权监控" in manifest["description"]


def test_agent_tool_day_query_requires_explicit_market() -> None:
    import src.application.agent_tools.daily_brief as mod

    from src.application.agent_tool_contracts import AgentToolError
    with pytest.raises(AgentToolError, match="market is required"):
        mod.validate_daily_brief_query_input({"account": "lx", "date": "2026-07-19"})


@pytest.mark.parametrize("extra", [{}, {"revision": 0}])
def test_historical_agent_query_requires_explicit_market(extra, monkeypatch) -> None:
    import src.application.agent_tools.daily_brief as mod
    from src.application.agent_tool_contracts import AgentToolError
    monkeypatch.setattr(mod, "read_daily_brief_view", lambda **kwargs: pytest.fail("invalid scope must not read"))
    with pytest.raises(AgentToolError, match="market is required"):
        mod.DAILY_DECISION_BRIEF_READ_TOOL.call({"account": "lx", "date": "2026-07-19", **extra})


@pytest.mark.parametrize("market", ["US", "HK"])
def test_historical_agent_query_passes_explicit_market(market, monkeypatch, tmp_path) -> None:
    import src.application.agent_tools.daily_brief as mod
    calls = []
    monkeypatch.setattr(mod, "repo_base", lambda: tmp_path)
    def read(**kwargs):
        calls.append(kwargs)
        return {"reason": "ok", "source": {"state_path": "synthetic-state"}}
    monkeypatch.setattr(mod, "read_daily_brief_view", read)
    mod.DAILY_DECISION_BRIEF_READ_TOOL.call({"account": "lx", "market": market, "date": "2026-07-19"})
    assert calls[0]["market"] == market


def test_shared_notification_preview_history_contract_and_examples():
    from src.application.agent_tools.notifications import PREVIEW_NOTIFICATION_TOOL
    from src.application.agent_tools.daily_brief import validate_daily_brief_query_input
    from src.application.agent_tool_contracts import AgentToolError
    for example in PREVIEW_NOTIFICATION_TOOL.examples:
        validate_daily_brief_query_input(example["input"])
    with pytest.raises(AgentToolError, match="market is required"):
        PREVIEW_NOTIFICATION_TOOL.call({"account": "lx", "date": "2026-07-19", "revision": 0})


@pytest.mark.parametrize("markets", [["us"], ["hk"], ["us", "hk"]])
def test_default_brief_scope_uses_authoring_markets_without_writes(tmp_path, markets):
    from src.application.config_yaml_init import init_yaml_config
    from src.application.agent_tools.daily_brief import read_daily_brief_view
    from src.application.daily_decision_brief_repository import persist_daily_decision_brief_success

    init_yaml_config(account_label="mine", futu_acc_id="123456", repo_root=Path(__file__).resolve().parents[1],
                     output_config_yaml_path=tmp_path / "config.yaml", runtime_output_dir=tmp_path,
                     bot_output_config_path=tmp_path / "resolved/config.bot.json", markets=markets,
                     us_symbols=["AAPL"], hk_symbols=["0700.HK"])
    for market in markets:
        brief = {**_brief(), "account": "mine", "market": market.upper()}
        persist_daily_decision_brief_success(base=tmp_path, brief=brief)
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    data = read_daily_brief_view(base=tmp_path)
    assert data["reason"] == "ok"
    assert {(item["query"]["account"], item["query"]["market"]) for item in data["sections"]} == {
        ("mine", market.upper()) for market in markets
    }
    assert {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("failure", ["missing", "corrupt", "stale", "identity", "source_corrupt", "market_invalid"])
def test_default_brief_scope_does_not_skip_configured_errors(tmp_path, failure):
    import json
    import yaml
    from src.application.config_yaml_init import init_yaml_config
    from src.application.agent_tool_contracts import AgentToolError
    from src.application.agent_tools.daily_brief import read_daily_brief_view

    source = tmp_path / "config.yaml"
    init_yaml_config(account_label="mine", futu_acc_id="123456", repo_root=Path(__file__).resolve().parents[1],
                     output_config_yaml_path=source, runtime_output_dir=tmp_path,
                     bot_output_config_path=tmp_path / "resolved/config.bot.json", markets=["us", "hk"],
                     us_symbols=["AAPL"], hk_symbols=["0700.HK"])
    snapshot = tmp_path / "config.hk.json"
    if failure == "missing":
        snapshot.unlink()
    elif failure == "corrupt":
        snapshot.write_text("{")
    elif failure in {"stale", "market_invalid"}:
        document = yaml.safe_load(source.read_text())
        document["markets"]["hk"] = None if failure == "market_invalid" else {
            **document["markets"]["hk"], "symbols": ["0005.HK"],
        }
        source.write_text(yaml.safe_dump(document))
    elif failure == "source_corrupt":
        source.write_text("markets: [")
    else:
        document = json.loads(snapshot.read_text())
        document["_generated"]["market"] = "us"
        snapshot.write_text(json.dumps(document))
    with pytest.raises(AgentToolError) as error:
        read_daily_brief_view(base=tmp_path)
    assert error.value.code == "CONFIG_ERROR"


def test_default_brief_scope_keeps_existing_runtime_only_layout(tmp_path):
    from src.application.config_yaml_init import init_yaml_config
    from src.application.agent_tools.daily_brief import read_daily_brief_view
    runtime = tmp_path / "runtime"
    init_yaml_config(account_label="mine", futu_acc_id="123456", repo_root=Path(__file__).resolve().parents[1],
                     output_config_yaml_path=tmp_path / "authoring/config.yaml", runtime_output_dir=runtime,
                     bot_output_config_path=runtime / "resolved/config.bot.json", markets=["hk"], hk_symbols=["0700.HK"])
    data = read_daily_brief_view(base=runtime)
    assert len(data["sections"]) == 1
    assert data["sections"][0]["query"]["market"] == "HK"
    assert data["reason"] == "not_found"


def test_read_view_and_paged_query_render_wheel_annualized_return(monkeypatch, tmp_path: Path) -> None:
    import src.application.agent_tools.daily_brief as mod
    from src.application.daily_decision_brief_repository import persist_daily_decision_brief_success

    hk_brief = {
        **_brief(valid_until="2026-07-20T20:00:00+00:00"),
        "market": "HK",
        "wheel_batches": [
            {
                "account": "lx",
                "wheel_branch_id": "hk-call-1",
                "position_lot_id": "lot-hk-1",
                "direction": "call",
                "symbol": "0700.HK",
                "shares_remaining": 1000,
                "currency": "HKD",
                "status": "ready",
                "recommended_contracts": 10,
                "sell_limit": 5.3,
                "quote_observed_at_utc": "2026-07-19T06:00:00+00:00",
                "expiration": "2026-08-21",
                "strike": 420,
                "candidate_call_net_premium": 5301.0,
                "annualized_net_premium_return": 0.184,
                "projected_lifecycle_net_pnl_if_called": 12000.0,
                "projected_lifecycle_pnl_scope": "final_total_if_called",
            },
            {
                "account": "lx",
                "wheel_branch_id": "hk-put-missing",
                "direction": "put",
                "symbol": "3690.HK",
                "remaining_contracts": 2,
                "principal_anchor": 80_000.0,
                "currency": "HKD",
                "status": "ready",
                "recommended_contracts": 2,
                "sell_limit": 2.5,
                "quote_observed_at_utc": "2026-07-19T06:00:00+00:00",
                "expiration": "2026-08-21",
                "strike": 80,
                "candidate_put_net_premium": 2450.0,
                "annualized_net_return_on_cash_basis": None,
            },
        ],
    }
    persist_daily_decision_brief_success(base=tmp_path, brief=hk_brief)
    monkeypatch.setattr(mod, "repo_base", lambda: tmp_path)
    monkeypatch.delenv("OM_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("OM_ENV_FILE", raising=False)

    view = mod.read_daily_brief_view(
        base=tmp_path, account="lx", market="HK", now_utc=_AFTER_PLANNING_WINDOW,
    )
    assert view["available"] is True
    assert view["brief"]["wheel_batches"][0]["annualized_net_premium_return"] == 0.184
    assert view["brief"]["wheel_batches"][1]["annualized_net_return_on_cash_basis"] is None
    assert "本轮预计净权利金｜HK$5,301.00（折算年化 18.4%）" in view["rendered_markdown"]
    assert "最终全部叫走后预计总收益｜HK$12,000.00" in view["rendered_markdown"]
    assert "最终全部叫走后预计总收益｜HK$12,000.00（" not in view["rendered_markdown"]
    assert "本轮预计净权利金｜HK$2,450.00" in view["rendered_markdown"]
    assert "本轮预计净权利金｜HK$2,450.00（" not in view["rendered_markdown"]

    paged_md, _warnings, _meta = mod.query_daily_brief_tool_view(
        {"account": "lx", "market": "HK", "section": "rendered_markdown"}
    )
    assert "本轮预计净权利金｜HK$5,301.00（折算年化 18.4%）" in paged_md["text"]
    assert "本轮预计净权利金｜HK$2,450.00（" not in paged_md["text"]
