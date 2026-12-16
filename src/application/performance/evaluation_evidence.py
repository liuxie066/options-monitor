"""Read-only supplementary evidence; canonical transactions always stay in SQLite."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

from src.application.performance.query_contracts import PerformanceQueryError
from src.infrastructure.option_performance_client import decode_protocol_json
from domain.domain.option_position_identity import normalize_broker
from domain.domain.trade_contract_identity import canonical_contract_symbol
from domain.domain.performance.models import normalize_currency

EVIDENCE_KEYS = frozenset({
    "physical_account_bindings", "account_equity_observations", "external_cash_flows",
    "cash_flow_completeness_proofs", "security_non_trade_movements", "corporate_actions_and_income",
    "stock_inventory_baselines", "cross_broker_asset_snapshots", "supplemental_valuation_marks",
    "supplemental_fx_rates", "risk_free_rate_series", "roll_step_links", "settlement_confirmations",
    "wheel_metadata", "strategy_daily_returns", "strategy_attribution_links", "custody_observations",
    "strategy_pool_history",
})
MAX_EVIDENCE_BYTES = 16 * 1024 * 1024


class EvaluationEvidenceError(PerformanceQueryError):
    """An operator-selected source failed, distinct from an invalid query."""


def load_evaluation_evidence(path: str | Path | None) -> dict:
    if path is None:
        return {"facts": {}, "status": "uncollected", "content_hash": None}
    try:
        if not isinstance(path, (str, Path)):
            raise ValueError("evidence_file must be a filesystem path")
        # The supplied file is an operator selection, never a path from an HTTP request.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_EVIDENCE_BYTES:
                raise ValueError("evidence must be a bounded regular file")
            raw = stream.read(MAX_EVIDENCE_BYTES + 1)
        if len(raw) > MAX_EVIDENCE_BYTES:
            raise ValueError("evidence file exceeds limit")
        facts = decode_protocol_json(raw)
        if not isinstance(facts, dict) or facts.get("schema_version") != "performance_evaluation_evidence.v1":
            raise ValueError("unsupported evidence schema")
        if set(facts) - EVIDENCE_KEYS - {"schema_version"}:
            raise ValueError("evidence contains undeclared or canonical ledger keys")
        for key, rows in facts.items():
            if key != "schema_version" and (not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows)):
                raise ValueError("evidence sections must contain object rows")
            if key == "schema_version":
                continue
            for row in rows:
                identity_fields = (("account", "broker", "symbol") if key == "stock_inventory_baselines"
                                   else ("account", "broker", "currency"))
                if key in {"physical_account_bindings", "stock_inventory_baselines", "cross_broker_asset_snapshots",
                           "corporate_actions_and_income", "custody_observations", "strategy_pool_history"} and any(
                    not isinstance(row.get(field), str) or not row[field].strip()
                    for field in identity_fields
                ):
                    raise ValueError("physical account binding identity is incomplete")
                if "account" in row:
                    if not isinstance(row["account"], str) or not row["account"].strip():
                        raise ValueError("account must be a nonempty string")
                    row["account"] = row["account"].strip().lower()
                if "broker" in row:
                    if not isinstance(row["broker"], str) or not row["broker"].strip():
                        raise ValueError("broker must be a nonempty string")
                    row["broker"] = normalize_broker(row["broker"])
                if "currency" in row and (not isinstance(row["currency"], str) or not row["currency"].strip()):
                    raise ValueError("currency must be a nonempty string")
                if "currency" in row:
                    row["currency"] = normalize_currency(row["currency"])
                if "symbol" in row and isinstance(row["symbol"], str):
                    row["symbol"] = canonical_contract_symbol(row["symbol"])
                if key == "physical_account_bindings" and "daily_cutoffs_ms" in row:
                    if (not isinstance(row["daily_cutoffs_ms"], list)
                            or any(type(at) is not int for at in row["daily_cutoffs_ms"])):
                        raise ValueError("daily cutoffs must be integer milliseconds")
        return {"facts": facts, "status": "received", "content_hash": hashlib.sha256(raw).hexdigest()}
    except (OSError, ValueError, RecursionError) as exc:
        raise EvaluationEvidenceError("INPUT_ERROR", "Invalid performance evaluation evidence file.") from exc


def evaluation_input_digest(snapshot: dict, evidence: dict, *, context=None) -> str:
    return hashlib.sha256(json.dumps({"ledger": snapshot, "evidence": evidence["facts"], "context": context},
                                    sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
