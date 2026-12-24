"""Prove an ordinary fill against the exact successful decision and broker order."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from domain.domain.option_position_identity import normalize_account, normalize_broker
from domain.domain.performance.evaluation import has_evidence_refs, number
from domain.domain.strategy_vocab import canonical_strategy_id
from domain.domain.symbol_identity import symbol_market
from domain.domain.trade_contract_identity import canonical_contract_symbol
from domain.domain.trade_execution import (
    execution_identity_from_input, execution_instant_milliseconds, normalize_persisted_execution_input,
)
from src.application.futu_position_book import evidence_digest
from src.infrastructure.decision_history_sqlite import DecisionHistoryError, DecisionHistoryStore


def execution_evidence(event, *, allocated=False):
    """Keep an independently proven execution identity separate from a price or size conflict."""
    raw = event.raw_payload
    if not isinstance(raw.get("execution_input"), dict):
        return None, None
    try:
        execution = normalize_persisted_execution_input(raw["execution_input"], source_payload=raw)
        ref, instrument = execution["broker_account_ref"], execution["instrument_ref"]
        key = event.contract_key
        quantity = event.contracts
        if allocated:
            if "broker_deal_completion" in raw:
                quantity = number(raw["broker_deal_completion"]["expected_contracts"])
            elif "close_target_resolution" in raw:
                quantity = number(raw["close_target_resolution"]["contracts_to_close"])
        market = symbol_market(key.underlying_symbol)
        if (raw["execution_input"].get("errors") or execution["errors"]
                or market in ("HK", "US") and instrument["market"] != market
                or raw.get("execution_id") != execution_identity_from_input(execution)
                or normalize_broker(ref["broker_id"]) != key.broker
                or ref.get("account_label") not in (None, "", key.account)
                or instrument["asset_type"] != "option"
                or canonical_contract_symbol(instrument["symbol"]) != key.underlying_symbol
                or instrument["option_type"] != key.option_type
                or instrument["expiration_ymd"] != key.expiration_ymd
                or number(instrument["strike"]) != key.strike
                or number(instrument["multiplier"]) != event.multiplier
                or execution["currency"] != event.currency
                or execution["side"] != event.side
                or execution["position_effect"] == ("close" if event.event_type == "open" else "open")
                or execution_instant_milliseconds(execution["occurred_at_utc"]) != event.event_time_ms):
            return None, None
        if number(execution["price"]) != event.price:
            return execution, "execution_price_conflict"
        if number(execution["quantity"]) != quantity:
            return execution, "execution_quantity_conflict"
        return execution, None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None, None


def execution_for(event, *, allocated=False):
    """Only a fill with matching economics can support documentary attribution."""
    execution, conflict = execution_evidence(event, allocated=allocated)
    return None if conflict else execution


class ExecutionEnvironmentConflict(ValueError):
    """An explicit environment cannot be reconciled with a real account."""


def event_physical_ref(event, execution, *, include_receipt=True):
    """Cross-check physical identities. A logical account alone is not a REAL binding."""
    raw, key = event.raw_payload, event.contract_key
    receipt = raw.get("stock_settlement") if include_receipt and event.event_type in ("exercise", "assignment") else None
    return source_physical_ref(raw, key.account, key.broker, execution=execution, receipt=receipt)


def source_physical_ref(raw, account, venue, *, execution=None, receipt=None):
    """Resolve the same broker identity on a trade, sale allocation or booked source."""
    broker = "futu" if venue == normalize_broker("futu") else venue
    sources = [raw, raw.get("broker_account_ref"), raw.get("_trade_intake_source")]
    if isinstance(execution, dict):
        sources.append(execution.get("broker_account_ref"))
    if isinstance(receipt, dict):
        sources.extend((receipt, receipt.get("broker_account_ref"), receipt.get("_trade_intake_source")))
        stock_execution = receipt.get("execution_input")
        if isinstance(stock_execution, dict):
            sources.append(stock_execution.get("broker_account_ref"))
    refs = set()
    for row in sources:
        if not isinstance(row, dict):
            continue
        if any(row.get(k) not in (None, "", "REAL") for k in ("trd_env", "trade_env", "environment")):
            raise ExecutionEnvironmentConflict("event environment mismatch")
        if (row.get("broker_id") and normalize_broker(row["broker_id"]) != venue
                or row.get("account_label") and normalize_account(row["account_label"]) != account
                or row.get("futu_account_id") and broker != "futu"):
            raise ValueError("event account mismatch")
        if row.get("physical_account_ref") not in (None, ""):
            ref = row["physical_account_ref"]
            if not isinstance(ref, str) or not ref.strip():
                raise ValueError("physical account conflict")
            refs.add(ref.strip())
        for field in ("external_account_id", "futu_account_id", "trd_acc_id", "acc_id"):
            if row.get(field) not in (None, ""):
                refs.add(evidence_digest([broker, "REAL", str(row[field]).strip()]))
    if len(refs) > 1:
        raise ValueError("physical account conflict")
    return next(iter(refs), None)


_HISTORY_LIMIT_MS = 1767196800000  # 2026-01-01 00:00 in Beijing


def annotate_history(links, events, trade_rows, physical_refs, option_lots):
    """A scoped statement may explain an ordinary lot. It never grants strategy ownership."""
    versions = defaultdict(list)
    for link in links:
        identity = link.get("open_event_id")
        if link.get("kind") == "user_history" and isinstance(identity, str):
            versions[identity].append(link)
    if not versions:
        return
    original = {r["event_id"]: r.get("event_time_ms") for r in trade_rows if r["event_type"] == "open"}
    opens = {e.event_id: e for e in events if e.event_id in versions}
    for lot in option_lots:
        identity = lot["open_event_id"]
        if (identity not in opens or lot["attribution_reasons"] != ["strategy_ownership_unproven"]
                or lot["attribution"] != "pending" or lot["position_side"] != "short"
                or not all(lot["delivery_events"].values())):
            continue
        event = opens[identity]
        scope = (lot["account"], lot["broker"], lot["currency"])
        ref = physical_refs.get(scope)
        # A broken correction or withdrawal still supersedes the old statement.
        candidates = [r for r in versions[identity] if r.get("physical_account_ref") == ref]
        if not ref or not candidates or any(type(r.get("revision")) is not int or r["revision"] <= 0 for r in candidates):
            continue
        current = max(candidates, key=lambda r: r["revision"])
        if (any(r != current for r in candidates if r["revision"] == current["revision"])
                or current.get("account") != scope[0] or current.get("withdrawn") or current.get("revoked")
                or not has_evidence_refs(current)):
            continue
        execution = execution_for(event)
        try:
            if (not execution or execution["broker_account_ref"].get("broker_id") != "futu"
                    or execution["broker_account_ref"].get("environment") != "REAL"
                    or event_physical_ref(event, execution) != ref or current.get("environment") != "REAL"
                    or current.get("execution_key") != execution_identity_from_input(execution)
                    or current.get("broker") != scope[1] or current.get("currency") != scope[2]
                    or type(current.get("contracts")) is not int or current["contracts"] != event.contracts
                    or type(current.get("opened_before_ms")) is not int or current["opened_before_ms"] != _HISTORY_LIMIT_MS
                    or not 0 < original[identity] < _HISTORY_LIMIT_MS or not 0 < event.event_time_ms < _HISTORY_LIMIT_MS
                    or (current.get("strategy"), lot["option_type"]) not in (("csp", "put"), ("cc", "call"))):
                continue
        except (ValueError, TypeError, KeyError):
            continue
        lot["history_declaration"] = {"source": "user_history", "strategy": current["strategy"]}


def _match_link(event, execution, link):
    if not execution or event.position_side != "short" or not has_evidence_refs(link):
        return False
    return (link.get("account") == event.contract_key.account
            and link.get("broker") == event.contract_key.broker and link.get("currency") == event.currency
            and link.get("execution_key") == execution_identity_from_input(execution)
            and all(isinstance(link.get(k), str) and link[k] and link[k] == execution[k]
                    for k in ("external_order_id", "external_order_namespace"))
            and all(isinstance(link.get(k), str) and link[k] for k in ("run_id", "action_id"))
            and type(link.get("contracts")) is int and 0 < link["contracts"] <= event.contracts)


def _decision(event, execution, link, history):
    ref = execution["broker_account_ref"]
    instrument = execution["instrument_ref"]
    scope, original = history["scope"], history["input"]
    if (ref["broker_id"] != "futu" or str(scope.get("futu_account_id")) != ref["external_account_id"]
            or scope.get("trade_env") != ref["environment"] or original.get("decision_scope") != scope
            or any(original.get(k) != history[k] for k in ("run_id", "account", "market"))
            or (link.get("revision") is not None and link["revision"] != history["revision"])
            or original.get("status") != "ready" or original.get("revision") != history["revision"]
            or execution_instant_milliseconds(original["generated_at_utc"]) > event.event_time_ms
            or (original.get("valid_until_utc") and execution_instant_milliseconds(original["valid_until_utc"]) < event.event_time_ms)):
        return None
    matches = [r for r in original["actions"] if r.get("action_id") == link["action_id"]]
    if len(matches) != 1:
        return None
    action = matches[0]
    key = event.contract_key
    if (action.get("account") != key.account or action.get("state") != "active"
            or action.get("action_type") != "open_candidate" or action.get("side") != "short"
            or action.get("strategy_group_id") or action.get("leg_role")
            or canonical_contract_symbol(action.get("symbol")) != key.underlying_symbol
            or action.get("option_type") != key.option_type or number(action["strike"]) != key.strike
            or action.get("expiration") != key.expiration_ymd
            or (action.get("currency") and action["currency"] != event.currency)
            or (action.get("multiplier") and number(action["multiplier"]) != event.multiplier)
            or (instrument.get("source_code") and action.get("contract_symbol")
                and instrument["source_code"].split(".")[-1] != action["contract_symbol"].split(".")[-1])):
        return None
    family = canonical_strategy_id(action["strategy_family"])
    if family != "sell_" + key.option_type:
        return None
    return "csp" if family == "sell_put" else "cc"


def decision_claims(db_path, links, opens, executions):
    """Never infer a link from a candidate, the last brief, or a stale display row."""
    claims, versions = defaultdict(list), {}
    requests = defaultdict(list)
    for link in links:
        identity = link.get("open_event_id")
        if not isinstance(identity, str) or identity not in opens:
            continue
        event, execution = opens[identity], executions.get(identity)
        if any(link.get(field, expected) != expected for field, expected in (
                ("account", event.contract_key.account), ("broker", event.contract_key.broker),
                ("currency", event.currency))):
            continue
        if not _match_link(event, execution, link):
            claims[identity].append(None)
            continue
        market = execution["instrument_ref"]["market"]
        requests[event.contract_key.account, market, link["run_id"]].append(link)
    if not requests:
        return claims, []
    if db_path is not None:
        store = DecisionHistoryStore(Path(db_path).with_name("decision_history.sqlite3"))
        try:
            with store.connect() as conn:
                for key, rows in requests.items():
                    account, market, run = key
                    try:
                        history = store.get(account=account, market=market, run_id=run, successful=True, conn=conn)
                    except DecisionHistoryError:
                        continue
                    if not history:
                        continue
                    versions[key] = {k: history[k] for k in ("account", "market", "run_id", "revision",
                                                              "input_hash", "scope_hash", "payload_hash")}
                    for link in rows:
                        identity = link["open_event_id"]
                        try:
                            owner = _decision(opens[identity], executions[identity], link, history)
                        except (ValueError, KeyError, TypeError, AttributeError):
                            owner = None
                        claims[identity].append((owner, link["contracts"], run, link["action_id"]) if owner else None)
        except DecisionHistoryError:
            pass
    for key, rows in requests.items():
        if key not in versions:
            for row in rows:
                claims[row["open_event_id"]].append(None)
    return claims, [versions[key] for key in sorted(versions)]
