"""Receipt acceptance through public Host and real bounded source readers; no provider."""
from __future__ import annotations

import json
import sqlite3

import pytest

from src.application.agent_tools import receipts
from src.application.bot import tools
from src.application.bot.contracts import AppResult, BotRequest, BotScope, new_id
from tests.bot_test_support import run_contract
from src.application.bot.scene import build_scene_manifest
from src.application.bot.service import prepare_contract
from src.application.receipt_query import receipt_event
from tests.bot_test_support import _TEST_MODEL

DEAL_ID = "7258806397173991645"  # Sanitized historical fixture, never a live lookup.
BODY = "成交未记录：exception:OperationalError。保留的历史回执没有更具体的异常原因。"
ANSWER = "该成交的历史回执为：" + BODY


@pytest.fixture
def receipt_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    config = tmp_path / "config.hk.json"
    config.write_text(json.dumps({"accounts": ["sy"], "_generated": {"market": "hk", "source_format": "yaml"}}))
    state = tmp_path / "output_shared/state"
    state.mkdir(parents=True)
    ledger = state / "option_positions.sqlite3"
    with sqlite3.connect(ledger) as conn:
        for table, identity in (("trade_lifecycle_notification_outbox", "outbox_id"),
                                ("trade_lifecycle_notification_delivery_batches", "batch_id")):
            conn.execute(f"CREATE TABLE {table} ({identity} TEXT, payload_json TEXT, provider_receipt_json TEXT, created_at_ms INTEGER)")
    inbox = ledger.with_name(ledger.name + ".trade_intake_inbox.sqlite3")
    with sqlite3.connect(inbox) as conn:
        conn.execute("CREATE TABLE trade_inbox(inbox_id TEXT, deal_id TEXT, payload_json TEXT, result_json TEXT, receipt_json TEXT, received_at_ms INTEGER, updated_at_ms INTEGER)")
        for account, deal in (("sy", DEAL_ID), ("lx", "other-account-deal")):
            payload = {"broker_account_ref": {"account_label": account}, "instrument_ref": {"market": "HK", "symbol": "0700.HK"}}
            receipt = {"schema_version": 2, "current_result_key": "manual_required", "receipts": {
                "manual_required": {"receipt_id": "historical-" + account, "message": BODY if account == "sy" else "PRIVATE_OTHER_ACCOUNT",
                                    "business_result": {"reason": "exception:OperationalError"}, "status": "failed"}}}
            conn.execute("INSERT INTO trade_inbox VALUES (?,?,?,?,?,?,?)", (account, deal, json.dumps(payload), "{}", json.dumps(receipt), 1788934554000, 1788934555000))
    snapshots = {path: path.read_bytes() for path in (config, ledger, inbox)}
    yield config
    assert all(path.read_bytes() == original for path, original in snapshots.items())


def _contract(config, *, prior_reference="", user_message=None):
    prepared = prepare_contract(BotRequest(
        request_id=new_id("receipt_test"), source_entry="test", user_message=user_message or f"查询成交 {DEAL_ID} 的历史回执，不推断当前故障原因。{prior_reference}",
        explicit_scope=BotScope(config_key=config.name.split(".")[1], config_path=str(config)),
    ), reference_year=2026)
    assert not isinstance(prepared, AppResult)
    return prepared


def _exec_receipt_read(contract, **filters):
    """Execute receipt_read through the deterministic scoped tool builder and reader; verify legacy host is sealed."""
    manifest = build_scene_manifest(contract, new_id("receipt_scene"))
    payload, error = tools.build_tool_payload(
        "receipt_read",
        {"type": "trade", "deal_id": DEAL_ID, **filters},
        fixed_input=manifest.fixed_tool_input,
    )
    if error is not None or payload is None:
        return {"ok": False, "error": {"code": "INPUT_ERROR", "message": str(error or "invalid input")}}
    return tools.call_read_tool("receipt_read", payload, allowed_tools=frozenset({"receipt_read"}))


def _assert_legacy_host_disabled(contract):
    result = run_contract(
        contract,
        model_settings=_TEST_MODEL,
        model_request=lambda **_: pytest.fail("legacy model path must not run"),
    )
    assert not result.ok and result.status == "not_ready"
    assert result.error["code"] == "LEGACY_MODEL_PATH_DISABLED"


def _assert_historical_evidence(observation):
    assert observation["ok"] is True, observation
    assert observation["data"]["freshness"]["status"] == "historical"
    assert observation["data"]["coverage"]["status"] == "complete"
    row = observation["data"]["rows"][0]
    assert row["deal_id"] == DEAL_ID and row["receipt_body"] == BODY
    assert row["diagnostic_code"] == "exception:OperationalError"
    assert row["body_provenance"] == "frozen" and row["occurred_at"].startswith("2026-09-09")
    assert "PRIVATE_OTHER_ACCOUNT" not in json.dumps(observation)
    return observation


@pytest.mark.parametrize("repeat", range(3))
def test_receipt_reaches_model_and_answer_cites_this_run(receipt_runtime, monkeypatch, repeat):
    contract = _contract(receipt_runtime)
    observation = _exec_receipt_read(contract)
    _assert_historical_evidence(observation)
    assert "数据库锁" not in json.dumps(observation, ensure_ascii=False)
    _assert_legacy_host_disabled(contract)


def test_historical_exception_reaches_model_with_historical_freshness(receipt_runtime, monkeypatch):
    contract = _contract(receipt_runtime)
    observation = _exec_receipt_read(contract)
    _assert_historical_evidence(observation)
    assert observation["data"]["freshness"]["status"] == "historical"
    assert BODY in json.dumps(observation, ensure_ascii=False)
    assert "数据库锁" not in json.dumps(observation, ensure_ascii=False)
    _assert_legacy_host_disabled(contract)


@pytest.mark.parametrize("filter", [{"account": "lx"}, {"market": "US"}, {"config_path": "/tmp/forged.json"}])
def test_receipt_scope_denial_is_not_usable_evidence(receipt_runtime, monkeypatch, filter):
    contract = _contract(receipt_runtime)
    observation = _exec_receipt_read(contract, **filter)
    assert observation["ok"] is False
    assert "PRIVATE_OTHER_ACCOUNT" not in json.dumps(observation)
    _assert_legacy_host_disabled(contract)


def test_prior_run_id_quoted_in_new_request_requires_new_read(receipt_runtime, monkeypatch):
    first_contract = _contract(receipt_runtime)
    first_obs = _exec_receipt_read(first_contract)
    _assert_historical_evidence(first_obs)
    second_contract = _contract(receipt_runtime, prior_reference="上次答案引用 ref_old，请继续核实。")
    second_obs = _exec_receipt_read(second_contract)
    _assert_historical_evidence(second_obs)
    _assert_legacy_host_disabled(second_contract)


def _us_receipt_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("OM_RUNTIME_ROOT", str(tmp_path))
    config = tmp_path / "config.us.json"
    config.write_text(json.dumps({"accounts": ["lx"], "_generated": {"market": "us", "source_format": "yaml"}}))
    reads = []
    row = receipt_event(source="trade_inbox", event_id="us-fixture", account="lx", market="US",
                        kind="trade", occurred=1788934554000, body="US_RECEIPT_BODY", deal_id=DEAL_ID)
    def sources(**kwargs):
        reads.append(dict(kwargs["query"]))
        return [row], []
    monkeypatch.setattr(receipts, "_sources", sources)
    return config, reads


def test_wrong_model_market_retries_in_fixed_us_scope(tmp_path, monkeypatch):
    config, reads = _us_receipt_runtime(tmp_path, monkeypatch)
    contract = _contract(config)
    denied = _exec_receipt_read(contract, account="lx", market="HK")
    assert reads == []
    assert denied["ok"] is False
    assert denied["error"]["code"] == "INPUT_ERROR"
    assert "does not establish" in denied["error"]["message"]

    allowed = _exec_receipt_read(contract, account="lx")
    assert reads == [{"type": "trade", "account": "lx", "deal_id": DEAL_ID, "market": "US"}]
    assert allowed["ok"] is True
    assert allowed["data"]["rows"][0]["receipt_body"] == "US_RECEIPT_BODY"
    _assert_legacy_host_disabled(contract)


@pytest.mark.parametrize("bad_deal_id", ["..." + DEAL_ID[-4:], "…" + DEAL_ID[-4:]])
def test_masked_deal_id_is_rejected_before_read(tmp_path, monkeypatch, bad_deal_id):
    config, reads = _us_receipt_runtime(tmp_path, monkeypatch)
    contract = _contract(config, user_message=f"请查成交 {bad_deal_id}")
    denied = _exec_receipt_read(contract, account="lx", deal_id=bad_deal_id)
    assert reads == []
    assert denied["ok"] is False
    assert denied["error"]["code"] == "INPUT_ERROR"
    assert "complete deal_id" in denied["error"]["message"]
    _assert_legacy_host_disabled(contract)


def test_explicit_hk_request_does_not_retry_in_us_scope(tmp_path, monkeypatch):
    config, reads = _us_receipt_runtime(tmp_path, monkeypatch)
    contract = _contract(config, user_message=f"请查 HK 市场成交 {DEAL_ID}")
    denied = _exec_receipt_read(contract, account="lx", market="HK")
    assert reads == []
    assert denied["ok"] is False
    assert denied["error"]["code"] == "INPUT_ERROR"
    _assert_legacy_host_disabled(contract)


@pytest.mark.parametrize("market", ["US", "us"])
def test_same_scope_market_case_is_accepted(tmp_path, monkeypatch, market):
    config, reads = _us_receipt_runtime(tmp_path, monkeypatch)
    contract = _contract(config)
    allowed = _exec_receipt_read(contract, account="lx", market=market)
    assert allowed["ok"] is True
    assert len(reads) == 1 and reads[0]["market"] == "US"
    _assert_legacy_host_disabled(contract)


def test_receipt_rules_reach_model_with_fixed_scope(tmp_path, monkeypatch):
    config, _ = _us_receipt_runtime(tmp_path, monkeypatch)
    manifest = build_scene_manifest(_contract(config), new_id("receipt_scene"))
    prompt = "\n".join(message["content"] for message in manifest.messages if message["role"] == "system")
    assert manifest.fixed_tool_input["config_key"] == "us"
    assert "Hong Kong time or broker location is not evidence" in prompt
    assert "do not retry by omitting market" in prompt
    assert "Never drop deal_id" in prompt
    assert "not the receipt's actual market" in prompt
