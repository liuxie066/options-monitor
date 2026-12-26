from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import gc
import hashlib
from io import BytesIO
from itertools import zip_longest
import json
import math
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

from domain.domain.decision_state_fingerprint import canonical_sha256, opening_decision_hashes, snapshot_content_sha256
from domain.domain.engine import (
    evaluate_opening_candidate_policy,
    validate_candidate_decision_payload,
)
from domain.domain.engine.candidate_engine import (
    EARNINGS_NEAR_EXPIRY_POLICY_VERSION,
    EARNINGS_NEAR_EXPIRY_WINDOW_DAYS,
    REJECT_EVIDENCE_UNAVAILABLE,
    REJECT_INPUT_INVALID,
    REJECT_INPUT_MISSING,
    REJECT_RISK_EARNINGS_UNAVAILABLE,
    REJECT_RISK_DELTA_UNAVAILABLE,
)
from domain.domain.strategy_core import evaluate_candidates, validate_strategy_identity, rank_candidates, explain_ranked_candidates, decision_time_from_input
from domain.domain.strategy_identity import candidate_ranking_profile, ranking_profile_from_identities, validate_strategy_identity as validate_stored_identity
from domain.domain.symbol_identity import symbol_market
from domain.domain.risk_capacity import broker_capacity_binding
from src.application.config_primitives import file_sha256
from src.application.candidate_snapshot_contract import (
    CANDIDATE_RUN_MODE_FIELDS,
    _VALIDATED_OPENING_FILES,
    BENIGN_OPENING_NOT_APPLICABLE_REASONS as _BENIGN_ACCOUNT_NOT_APPLICABLE_REASONS,
    CandidateSnapshotContractError,
    OPENING_BROKER_SNAPSHOT_SCHEMA,
    OPENING_SINGLE_INPUT_SNAPSHOT_SCHEMA,
    assert_current_candidate_artifact_boundary,
    required_data_coverage_fields,
    validate_candidate_run_mode,
)
from src.application.tick_run_workspace import (
    AccountRunConfigError,
    AccountRunStateMismatch,
    PackedStateBytes,
    account_run_state_sha256_safely,
    read_account_run_state_bytes_safely,
    write_account_run_state_bytes_once_safely,
)
from src.application.payload_helpers import required_text
from src.application.current_fx_run import exchange_rate_scalars_from_option_context
from src.infrastructure.exchange_rates import exchange_rate_observation_status, project_exchange_rate_snapshot
from functools import lru_cache, partial
from src.application.payload_helpers import canonical_json_bytes


_required_text = partial(required_text, error=lambda m: OpeningCandidateSnapshotError(m))


OPENING_CANDIDATE_SNAPSHOT_SCHEMA = "opening_candidate_snapshot.v3"
OPENING_CANDIDATE_SNAPSHOT_FILE = "opening_candidate_snapshot.json"
_CAPACITY_FX_NOT_PROVIDED = object()
OPENING_STATUSES = frozenset(
    {
        "candidates_found",
        "no_candidate",
        "data_unavailable",
        "partial_data",
        "market_closed",
    }
)
STRATEGY_STATUSES = frozenset(
    {
        "candidates_found",
        "no_candidate",
        "data_unavailable",
        "partial_data",
        "not_applicable",
    }
)
_CLEAN_NO_CANDIDATE_REASONS = frozenset(
    {
        "no_candidate",
        "market_closed",
        "no_expirations",
        "no_contract_rows",
        "no_feasible_strikes",
        "covered_call_underlying_not_held",
        "",
    }
)

class OpeningCandidateSnapshotError(RuntimeError):
    """Raised when an opening-candidate snapshot cannot be trusted."""


def strategy_policy_hash(config: Mapping[str, Any]) -> str:
    """Hash only the authored inputs that can change opening policy."""

    cfg = dict(config or {})
    return canonical_sha256(
        {
            "schema": "opening_candidate_strategy_policy.v3",
            "earnings_policy": {
                "version": EARNINGS_NEAR_EXPIRY_POLICY_VERSION,
                "near_expiry_window_days": EARNINGS_NEAR_EXPIRY_WINDOW_DAYS,
            },
            "templates": cfg.get("templates"),
            "profiles": cfg.get("profiles"),
            "symbols": cfg.get("symbols"),
            "watchlist": cfg.get("watchlist"),
            "outputs": cfg.get("outputs"),
            "wheel": cfg.get("wheel"),
        }
    )


def _snapshot_decoder(*, read_only: bool = False) -> json.JSONDecoder:
    # JSON only shares field names within one decode call. Keep them across
    # batches, separate from the higher churn of contract IDs and hashes.
    keys: dict[str, str] = {}
    strings: dict[str, str] = {}
    # These identifiers recur much later in ranking and scope rows.
    references: dict[str, str] = {}
    reference_fields = {"candidate_id", "contract_symbol", "decision_hash", "normalized_input_hash"}
    bindings: dict[str, dict[bytes, Any]] = {}
    shared_fields = (
        "strategy_core",
        "same_symbol_ranking_context",
        "net_delivery_tier",
        "primary_driver_labels",
        "primary_drivers",
    )
    empty: list[Any] = []

    def share_strings(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        if len(keys) >= 1024:
            keys.clear()
        if len(strings) >= 2048:
            strings.clear()
        row = {}
        for key, value in pairs:
            if isinstance(value, str):
                if read_only and key in reference_fields and len(references) < 16384:
                    value = references.setdefault(value, value)
                else:
                    value = strings.setdefault(value, value)
            elif read_only and type(value) is list and not value:
                value = empty
            row[keys.setdefault(key, key)] = value
        if read_only:
            # Decisions are sorted by hashed candidate_id, so symbols interleave.
            # Bound per-field exact JSON caches (distinguishing true, 1, 1.0, -0.0).
            for field in shared_fields:
                value = row.get(field)
                if type(value) is dict or (type(value) is list and value):
                    cache = bindings.setdefault(field, {})
                    encoded = canonical_json_bytes(value)
                    cached = cache.get(encoded)
                    if cached is not None:
                        row[field] = cached
                    else:
                        if len(cache) >= 256:
                            cache.clear()
                        cache[encoded] = value
        return row

    # Cache by the JSON token so signed zero survives and integers stay integers.
    return json.JSONDecoder(object_pairs_hook=share_strings, parse_float=lru_cache(maxsize=512)(float))


def _decode_snapshot_json(text: str) -> Any:
    return _snapshot_decoder().decode(text)


def _encode_and_adopt_snapshot(
    payload: dict[str, Any], *, update_digest: Callable[[memoryview], None] | None = None,
    read_only: bool = False,
) -> bytes | PackedStateBytes:
    """Replace private snapshot rows with verified JSON values as we encode them."""
    decoder = _snapshot_decoder(read_only=read_only)

    def checked_bytes(value: Any) -> tuple[bytes, Any]:
        encoded = canonical_json_bytes(value)
        decoded = decoder.decode(encoded.decode("utf-8"))
        if decoded != value:
            raise OpeningCandidateSnapshotError("opening candidate snapshot adoption mismatch")
        return encoded, decoded

    output = BytesIO()
    blocks = []

    def flush_block() -> None:
        with output.getbuffer() as block:
            if update_digest is not None:
                update_digest(block)
            blocks.append(zlib.compress(block, level=4))
        output.seek(0)
        output.truncate()

    output.write(b"{")
    batch_size = 16
    for index, key in enumerate(sorted(payload)):
        if index:
            output.write(b",")
        output.write(canonical_json_bytes(key))
        output.write(b":")
        value = payload[key]
        if isinstance(value, list) and len(value) > batch_size:
            # Top-level lists are built by the sealer. Release each batch's
            # source objects before decoding the next one.
            output.write(b"[")
            for start in range(0, len(value), batch_size):
                if start:
                    output.write(b",")
                chunk = slice(start, start + batch_size)
                batch, value[chunk] = checked_bytes(value[chunk])
                output.write(memoryview(batch)[1:-1])
                if output.tell() >= 128 * 1024:
                    flush_block()
            output.write(b"]")
        else:
            encoded, payload[key] = checked_bytes(value)
            output.write(encoded)
    output.write(b"}\n")
    if blocks:
        flush_block()
        return PackedStateBytes(tuple(blocks))
    if update_digest is not None:
        with output.getbuffer() as block:
            update_digest(block)
    return output.getvalue()


def seal_opening_candidate_snapshot(
    *,
    base: Path,
    run_id: str,
    account: str,
    market: str,
    physical_account: Mapping[str, Any],
    account_config_sha256: str,
    strategy_policy_sha256: str,
    dependencies: Iterable[Mapping[str, Any]],
    scan_statuses: Iterable[Mapping[str, Any]],
    final_candidates: Mapping[str, Iterable[Mapping[str, Any]]],
    candidate_evaluations: (
        Mapping[str, Iterable[Mapping[str, Any]]] | None
    ) = None,
    run_mode: Mapping[str, Any],
    sealed_at: datetime | str | None = None,
    capacity_fx_evidence: Mapping[str, Any] | None | object = _CAPACITY_FX_NOT_PROVIDED,
    read_only: bool = False,
) -> dict[str, Any]:
    """Publish one snapshot. Read-only callers may receive shared strategy bindings."""

    run_id_norm = _required_text(run_id, "run_id")
    account_norm = _required_text(account, "account").lower()
    market_norm = _market(market)
    account_config_hash = _sha256(account_config_sha256, "account_config_sha256")
    policy_hash = _sha256(strategy_policy_sha256, "strategy_policy_hash")
    try:
        mode_fields = validate_candidate_run_mode(run_mode)
    except CandidateSnapshotContractError as exc:
        raise OpeningCandidateSnapshotError(str(exc)) from exc
    status_rows = [dict(item) for item in scan_statuses]
    if mode_fields["scan_mode"] == "experience":
        if dict(physical_account or {}):
            raise OpeningCandidateSnapshotError(
                "experience candidate snapshot cannot accept physical account authority"
            )
        from src.application.experience_candidate_snapshot import (
            ExperienceCandidateSnapshotError,
            seal_experience_candidate_owner,
        )

        selected = [
            {**dict(row), "strategy_mode": mode, "rank": rank}
            for mode, rows in final_candidates.items()
            for rank, row in enumerate(rows, start=1)
        ]
        decisions = [
            {**dict(row), "strategy_mode": mode}
            for mode, rows in (candidate_evaluations or {}).items()
            for row in rows
        ]
        try:
            return seal_experience_candidate_owner(
                base=Path(base),
                run_id=run_id_norm,
                account=account_norm,
                market=market_norm,
                owner="opening",
                account_config_sha256=account_config_hash,
                strategy_policy_sha256=policy_hash,
                dependencies=dependencies,
                scan_statuses=status_rows,
                selected_candidates=selected,
                evidence={"candidate_decisions": decisions},
                run_mode=mode_fields,
                sealed_at=sealed_at,
            )
        except ExperienceCandidateSnapshotError as exc:
            raise OpeningCandidateSnapshotError(str(exc)) from exc
    authority = _physical_account(physical_account, account=account_norm, market=market_norm)
    dependency_rows = _dependencies(dependencies)
    statuses = _scan_statuses(status_rows)
    modes = sorted({str(item["strategy_mode"]) for item in statuses})
    if not modes:
        raise OpeningCandidateSnapshotError("opening candidate strategy modes are missing")

    decisions, decision_index = _snapshot_decisions(
        final_candidates,
        statuses=statuses,
        account=account_norm,
        authority=authority,
        market=market_norm,
        risk_policy_hash=policy_hash,
        candidate_evaluations=candidate_evaluations,
    )
    del candidate_evaluations
    ranked, ranking_inputs = _ranked_candidates(
        final_candidates,
        modes=modes,
        decision_index=decision_index,
        account=account_norm,
        authority=authority,
        market=market_norm,
    )
    del final_candidates
    accepted_decision_ids = {
        str(item["candidate_id"])
        for item in decisions
        if bool((item.get("opening_decision") or {}).get("accepted"))
    }
    ranked_candidate_ids = {str(item["candidate_id"]) for item in ranked}
    if accepted_decision_ids != ranked_candidate_ids:
        raise OpeningCandidateSnapshotError(
            "accepted opening decisions and final candidates do not match"
        )
    if authority.get("broker_id") == "longbridge" and authority["status"] != "available" and ranked:
        raise OpeningCandidateSnapshotError("unavailable broker authority cannot admit candidates")
    strategy_results = _strategy_results(
        modes=modes,
        statuses=statuses,
        ranked=ranked,
        decisions=decisions,
        authority=authority,
    )
    opening_status = _opening_status(
        strategy_results,
        scan_statuses=statuses,
    )
    scope_results = list(_scope_results(statuses=statuses, decisions=decisions))
    seal_time = _timestamp(sealed_at or datetime.now(timezone.utc))

    scan_evidence_stats = build_scan_evidence_stats(
        decisions=decisions,
        run_id=run_id_norm,
        account=account_norm,
        market=market_norm,
        account_config_sha256=account_config_hash,
    )
    payload: dict[str, Any] = {
        "schema_version": OPENING_SINGLE_INPUT_SNAPSHOT_SCHEMA,
        "run_id": run_id_norm,
        "account": account_norm,
        **({"broker_id": authority["broker_id"], "broker_account_id": authority["broker_account_id"],
            "capacity_authority_status": authority["status"],
            **{key: authority.get(key) for key in ("credential_binding_sha256", "binding_method", "broker_echoed")}}
           if authority.get("broker_id") == "longbridge"
           else {"futu_account_id": authority["futu_account_id"]}),
        "trade_env": authority["trd_env"],
        "market": market_norm,
        "strategy_modes": modes,
        "account_config_sha256": account_config_hash,
        "strategy_policy_sha256": policy_hash,
        "required_data_manifest_sha256": _dependency_hash(
            dependency_rows,
            "required_data",
        ),
        "dependencies": dependency_rows,
        "sealed_at_utc": seal_time,
        "strike_boundary_reason_codes_version": 1,
        "opening_status": opening_status,
        "strategy_results": strategy_results,
        "scope_results": scope_results,
        "scan_evidence_stats": scan_evidence_stats,
        "candidate_decisions": decisions,
        "ranked_candidates": ranked,
        "ranking_inputs": ranking_inputs,
        **mode_fields,
    }
    if capacity_fx_evidence is not _CAPACITY_FX_NOT_PROVIDED:
        payload["capacity_fx_evidence"] = (
            dict(capacity_fx_evidence) if isinstance(capacity_fx_evidence, Mapping) else capacity_fx_evidence
        )
    payload["content_sha256"] = snapshot_content_sha256(payload)
    del decision_index, decisions, ranked, ranking_inputs, scope_results, accepted_decision_ids, ranked_candidate_ids
    gc.collect()
    observed = _VALIDATED_OPENING_FILES.get()
    digest = hashlib.sha256() if observed is not None else None
    encoded = _encode_and_adopt_snapshot(
        payload, update_digest=digest.update if digest is not None else None, read_only=read_only,
    )
    validate_opening_candidate_snapshot(
        payload,
        expected_run_id=run_id_norm,
        expected_account=account_norm,
        verify_dependency_root=Path(base).resolve(),
        require_current_contract=True,
    )
    try:
        account_dir = (
            Path(base).resolve()
            / "output_runs"
            / run_id_norm
            / "accounts"
            / account_norm
        )
        assert_current_candidate_artifact_boundary(
            account_dir=account_dir,
            target=account_dir / "state" / OPENING_CANDIDATE_SNAPSHOT_FILE,
        )
        write_account_run_state_bytes_once_safely(
            base=Path(base),
            run_id=run_id_norm,
            account=account_norm,
            name=OPENING_CANDIDATE_SNAPSHOT_FILE,
            payload=encoded,
        )
    except (AccountRunConfigError, CandidateSnapshotContractError) as exc:
        raise OpeningCandidateSnapshotError(
            "terminal opening candidate snapshot conflicts or cannot be published"
        ) from exc
    try:
        stored = read_account_run_state_bytes_safely(
            base=Path(base), run_id=run_id_norm, account=account_norm,
            name=OPENING_CANDIDATE_SNAPSHOT_FILE,
            expected_bytes=encoded,
        )
    except AccountRunStateMismatch as exc:
        raise OpeningCandidateSnapshotError("opening candidate snapshot adoption mismatch") from exc
    except Exception as exc:
        raise OpeningCandidateSnapshotError("opening candidate snapshot is unavailable") from exc
    if stored != encoded:
        raise OpeningCandidateSnapshotError("opening candidate snapshot adoption mismatch")
    # Readback binds the validated JSON to disk. Its external sources may have changed.
    _verify_snapshot_sources(
        payload, payload["dependencies"], base=Path(base).resolve(), run_id=run_id_norm, account=account_norm,
    )
    # Exact readback above binds the pre-compression digest to the stored file.
    if observed is not None and digest is not None:
        key = (account_dir / "state" / OPENING_CANDIDATE_SNAPSHOT_FILE, True)
        observed[key] = (digest.digest(), canonical_json_bytes(_manifest_inputs(payload)))
    # Match the key order a fresh reader sees on disk.
    return dict(sorted(payload.items()))


def _manifest_inputs(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only the metadata and selection scopes needed to publish the manifest."""
    fields = CANDIDATE_RUN_MODE_FIELDS | {
        "schema_version", "market", "account_config_sha256", "strategy_policy_sha256",
        "content_sha256", "opening_status", "dependencies", "capacity_fx_evidence",
    }
    return {
        **{key: payload[key] for key in fields if key in payload},
        "scope_results": [row for row in payload["scope_results"] if row.get("scope") == "strategy"],
        "selected_scopes": [
            {"symbol": (row.get("facts") or {}).get("symbol") or row.get("symbol"),
             "strategy_mode": row.get("strategy_mode")}
            for row in ranked_opening_candidates(payload, copy_facts=False)
        ],
    }


@contextmanager
def opening_snapshot_read_scope() -> Iterator[None]:
    """Share structural checks within one publication or one notification operation."""
    token = _VALIDATED_OPENING_FILES.set({})
    try:
        yield
    finally:
        _VALIDATED_OPENING_FILES.reset(token)


def load_opening_candidate_snapshot(
    *,
    base: Path,
    run_id: str,
    account: str,
    require_current_contract: bool = False,
) -> dict[str, Any]:
    payload, _ = load_opening_candidate_snapshot_with_digest(
        base=base, run_id=run_id, account=account, require_current_contract=require_current_contract,
    )
    return payload


def load_opening_candidate_snapshot_with_digest(
    *,
    base: Path,
    run_id: str,
    account: str,
    require_current_contract: bool = False,
    for_manifest: bool = False,
) -> tuple[dict[str, Any], str]:
    """Return a fresh snapshot or publication inputs bound to the exact file digest."""
    run_id_norm = _required_text(run_id, "run_id")
    account_norm = _required_text(account, "account").lower()
    root = Path(base).resolve()
    observed = _VALIDATED_OPENING_FILES.get()
    account_dir = root / "output_runs" / run_id_norm / "accounts" / account_norm
    key = (account_dir / "state" / OPENING_CANDIDATE_SNAPSHOT_FILE, require_current_contract)
    cached = observed.get(key) if observed is not None else None
    file_args = dict(base=root, run_id=run_id_norm, account=account_norm,
                     name=OPENING_CANDIDATE_SNAPSHOT_FILE)
    projection = cached[1] if cached is not None and for_manifest else None
    try:
        if cached is not None and projection is not None and account_run_state_sha256_safely(**file_args) == cached[0]:
            digest = cached[0]
            payload = json.loads(projection)
        else:
            projection = None
            encoded = read_account_run_state_bytes_safely(**file_args)
            digest = hashlib.sha256(encoded).digest()
            payload = _decode_snapshot_json(encoded.decode("utf-8"))
            del encoded
    except Exception as exc:
        raise OpeningCandidateSnapshotError(
            "opening candidate snapshot is unavailable"
        ) from exc
    if not isinstance(payload, dict):
        raise OpeningCandidateSnapshotError("opening candidate snapshot must be an object")
    reuse = observed is not None and payload.get("schema_version") == OPENING_SINGLE_INPUT_SNAPSHOT_SCHEMA
    if reuse and cached is not None and cached[0] == digest:
        # Dependencies and FX are external to the unchanged snapshot bytes.
        _verify_snapshot_sources(payload, _dependencies(payload["dependencies"]),
                                 base=root, run_id=run_id_norm, account=account_norm)
    else:
        validate_opening_candidate_snapshot(
            payload,
            expected_run_id=run_id_norm,
            expected_account=account_norm,
            verify_dependency_root=root,
            require_current_contract=require_current_contract,
        )
        if reuse:
            observed[key] = (digest, None)
    if for_manifest and projection is None:
        payload = _manifest_inputs(payload)
    return payload, digest.hex()


def opening_candidate_input(decision: Mapping[str, Any]) -> dict[str, Any]:
    """Read the input from its declared record owner without repairing missing facts."""
    if decision.get("schema_version") == "opening_candidate_decision.v2":
        opening = decision.get("opening_decision")
        if not isinstance(opening, Mapping):
            raise OpeningCandidateSnapshotError("opening candidate decision payload is invalid")
        value = opening.get("normalized_input")
    elif decision.get("schema_version") == "opening_candidate_decision.v1":
        value = decision.get("normalized_input")
    else:
        value = decision.get("normalized_input", {})
    if not isinstance(value, dict):
        raise OpeningCandidateSnapshotError("opening candidate normalized input is invalid")
    return value


def _decision_view(decision: Mapping[str, Any]) -> dict[str, Any]:
    if decision.get("schema_version") == "opening_candidate_decision.v2":
        return {
            **decision,
            "schema_version": "opening_candidate_decision.v1",
            "normalized_input": deepcopy(opening_candidate_input(decision)),
        }
    return dict(decision)


def ranked_opening_candidates(
    snapshot: Mapping[str, Any],
    *,
    mode: str | None = None,
    copy_facts: bool = True,
) -> list[dict[str, Any]]:
    """Project sealed order. Read-only consumers may borrow the single-input facts."""

    mode_norm = _mode(mode) if mode is not None else None
    single_input = snapshot.get("schema_version") == OPENING_SINGLE_INPUT_SNAPSHOT_SCHEMA
    decisions = {row["candidate_id"]: row for row in snapshot.get("candidate_decisions") or []} if single_input else {}
    out = []
    for item in snapshot.get("ranked_candidates") or []:
        if not isinstance(item, Mapping) or (mode_norm is not None and item.get("strategy_mode") != mode_norm):
            continue
        row = dict(item)
        if single_input:
            decision = decisions.get(row.get("candidate_id"))
            if decision is None:
                raise OpeningCandidateSnapshotError("ranked opening candidate decision is unavailable")
            facts = opening_candidate_input(decision)
            row["facts"] = deepcopy(facts) if copy_facts else facts
        row["strategy_core_status"] = "source" if (row.get("facts") or {}).get("strategy_core") else "legacy"
        out.append(row)
    return out


def ranked_opening_candidate_decisions(
    snapshot: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Project accepted decision facts in exactly the sealed candidate order."""

    decision_by_id = {
        str(item.get("candidate_id") or ""): dict(item)
        for item in snapshot.get("candidate_decisions") or []
        if isinstance(item, Mapping)
    }
    out: list[dict[str, Any]] = []
    for ranked in snapshot.get("ranked_candidates") or []:
        candidate_id = str(ranked.get("candidate_id") or "")
        decision = decision_by_id.get(candidate_id)
        if decision is None:
            raise OpeningCandidateSnapshotError(
                "ranked opening candidate decision is unavailable"
            )
        facts = (
            opening_candidate_input(decision)
            if snapshot.get("schema_version") == OPENING_SINGLE_INPUT_SNAPSHOT_SCHEMA
            else ranked.get("facts") or {}
        )
        out.append(
            {
                **_decision_view(decision),
                "opening_snapshot_rank": ranked.get("rank"),
                "strategy_core_status": "source" if facts.get("strategy_core") else "legacy",
            }
        )
    return out


def rejected_opening_candidate_decisions(
    snapshot: Mapping[str, Any],
    *,
    mode: str | None = None,
) -> list[dict[str, Any]]:
    """Project rejected evaluations in the immutable snapshot order."""

    mode_norm = _mode(mode) if mode is not None else None
    return [
        {**_decision_view(item), "strategy_core_status": "source" if opening_candidate_input(item).get("strategy_core") else "legacy"}
        for item in snapshot.get("candidate_decisions") or []
        if isinstance(item, Mapping)
        and (mode_norm is None or item.get("strategy_mode") == mode_norm)
        and (item.get("opening_decision") or {}).get("accepted") is False
    ]


def validate_opening_candidate_snapshot(
    payload: Mapping[str, Any],
    *,
    expected_run_id: str,
    expected_account: str,
    verify_dependency_root: Path | None = None,
    require_current_contract: bool = False,
) -> None:
    item = dict(payload or {})
    if item.get("schema_version") not in {
        OPENING_CANDIDATE_SNAPSHOT_SCHEMA, OPENING_BROKER_SNAPSHOT_SCHEMA, OPENING_SINGLE_INPUT_SNAPSHOT_SCHEMA,
    }:
        raise OpeningCandidateSnapshotError("opening candidate snapshot schema mismatch")
    single_input = item["schema_version"] == OPENING_SINGLE_INPUT_SNAPSHOT_SCHEMA
    if "strike_boundary_reason_codes_version" in item:
        version = item["strike_boundary_reason_codes_version"]
        if type(version) is not int or version != 1:
            raise OpeningCandidateSnapshotError("opening candidate strike reason capability is unsupported")
    if item.get("run_id") != expected_run_id:
        raise OpeningCandidateSnapshotError("opening candidate snapshot run mismatch")
    if item.get("account") != expected_account:
        raise OpeningCandidateSnapshotError("opening candidate snapshot account mismatch")
    try:
        mode_fields = validate_candidate_run_mode(item)
    except CandidateSnapshotContractError as exc:
        raise OpeningCandidateSnapshotError(str(exc)) from exc
    if mode_fields["scan_mode"] == "experience":
        if item.get("schema_version") != OPENING_CANDIDATE_SNAPSHOT_SCHEMA:
            raise OpeningCandidateSnapshotError("broker or single-input snapshot requires standard mode")
        from src.application.experience_candidate_snapshot import (
            ExperienceCandidateSnapshotError,
            validate_experience_candidate_owner,
        )

        try:
            validate_experience_candidate_owner(
                item,
                owner="opening",
                schema=OPENING_CANDIDATE_SNAPSHOT_SCHEMA,
            )
        except ExperienceCandidateSnapshotError as exc:
            raise OpeningCandidateSnapshotError(str(exc)) from exc
        return
    for field in (
        "account_config_sha256",
        "strategy_policy_sha256",
        "required_data_manifest_sha256",
        "content_sha256",
    ):
        _sha256(item.get(field), field)
    content_hash = str(item["content_sha256"])
    content = {key: value for key, value in item.items() if key != "content_sha256"}
    if snapshot_content_sha256(content) != content_hash:
        raise OpeningCandidateSnapshotError("opening candidate snapshot content hash mismatch")
    _timestamp(item.get("sealed_at_utc"))
    if item.get("opening_status") not in OPENING_STATUSES:
        raise OpeningCandidateSnapshotError("opening candidate snapshot status is invalid")
    broker_snapshot = item["schema_version"] == OPENING_BROKER_SNAPSHOT_SCHEMA or (
        single_input and item.get("broker_id") == "longbridge"
    )
    if broker_snapshot:
        if item.get("broker_id") != "longbridge" or "futu_account_id" in item:
            raise OpeningCandidateSnapshotError("broker snapshot identity is invalid")
        identity = {"status": item.get("capacity_authority_status"),
                    "schema_version": "physical_account_capacity_authority.v2",
                    "broker_id": item.get("broker_id"), "broker_account_id": item.get("broker_account_id"),
                    "source": "longbridge",
                    **{key: item.get(key) for key in ("credential_binding_sha256", "binding_method", "broker_echoed")}}
    else:
        if item.get("broker_id", "futu") != "futu" or "broker_account_id" in item:
            raise OpeningCandidateSnapshotError("legacy snapshot identity is invalid")
        identity = {"futu_account_id": item.get("futu_account_id"), "source": "opend"}
    authority = _physical_account(
        {"status": "available", **identity, "logical_account": item.get("account"),
         "trd_env": item.get("trade_env"), "market": item.get("market")},
        account=expected_account, market=_market(item.get("market")),
    )
    dependencies = _dependencies(item.get("dependencies") or [])
    if _dependency_hash(dependencies, "required_data") != item.get(
        "required_data_manifest_sha256"
    ):
        raise OpeningCandidateSnapshotError("required-data dependency hash mismatch")
    modes = item.get("strategy_modes")
    if not isinstance(modes, list) or not modes or any(
        mode not in {"put", "call"} for mode in modes
    ):
        raise OpeningCandidateSnapshotError("opening candidate strategy modes are invalid")
    results = item.get("strategy_results")
    if (
        not isinstance(results, list)
        or any(not isinstance(row, Mapping) for row in results)
        or {row.get("strategy_mode") for row in results} != set(modes)
    ):
        raise OpeningCandidateSnapshotError(
            "opening candidate strategy results are invalid"
        )
    for row in results:
        if row.get("strategy_status") not in STRATEGY_STATUSES:
            raise OpeningCandidateSnapshotError("opening candidate strategy status is invalid")
    ranked = item.get("ranked_candidates")
    decisions = item.get("candidate_decisions")
    scopes = item.get("scope_results")
    if (
        not isinstance(ranked, list)
        or not isinstance(decisions, list)
        or not isinstance(scopes, list)
        or any(not isinstance(row, Mapping) for row in ranked)
        or any(not isinstance(row, Mapping) for row in decisions)
        or any(not isinstance(row, Mapping) for row in scopes)
    ):
        raise OpeningCandidateSnapshotError("opening candidate snapshot collections are invalid")
    if single_input:
        if any(row.get("schema_version") != "opening_candidate_decision.v2" or "normalized_input" in row for row in decisions):
            raise OpeningCandidateSnapshotError("single-input candidate decision contract is invalid")
        if any("facts" in row for row in ranked):
            raise OpeningCandidateSnapshotError("single-input ranking cannot duplicate candidate facts")
        if len({row.get("candidate_id") for row in ranked}) != len(ranked):
            raise OpeningCandidateSnapshotError("ranked candidate identity is duplicated")
    elif any(row.get("schema_version") == "opening_candidate_decision.v2" for row in decisions):
        raise OpeningCandidateSnapshotError("single-input decision requires its snapshot schema")
    for strategy_mode in {row.get("strategy_mode") for row in decisions if row.get("strategy_mode")}:
        _validate_core_scope(
            (opening_candidate_input(row) for row in decisions if row.get("strategy_mode") == strategy_mode),
            mode=_mode(strategy_mode), account=expected_account, market=_market(item.get("market")),
        )
    if broker_snapshot and authority["status"] != "available" and ranked:
        raise OpeningCandidateSnapshotError("unavailable broker authority cannot admit candidates")
    decision_ids = {str(row.get("candidate_id") or "") for row in decisions}
    if "" in decision_ids or len(decision_ids) != len(decisions):
        raise OpeningCandidateSnapshotError("opening candidate identities are invalid")
    decision_by_id: dict[str, dict[str, Any]] = {}
    validated_decision_ids: set[str] = set()
    accepted_decision_ids: set[str] = set()
    for raw_decision in decisions:
        decision = raw_decision if type(raw_decision) is dict else dict(raw_decision)
        candidate_id = str(decision.get("candidate_id") or "")
        decision_by_id[candidate_id] = decision
        # opening_candidate_snapshot.v1 historically allowed a minimal
        # candidate-id record for read-only ranked projections. New seals use
        # complete records with a single declared input owner.
        if decision.get("schema_version") != ("opening_candidate_decision.v2" if single_input else "opening_candidate_decision.v1"):
            if broker_snapshot:
                raise OpeningCandidateSnapshotError("broker snapshot requires complete candidate decisions")
            continue
        mode = _mode(decision.get("strategy_mode"))
        normalized = opening_candidate_input(decision)
        if not isinstance(normalized, dict):
            raise OpeningCandidateSnapshotError(
                "opening candidate normalized input is invalid"
            )
        try:
            opening = validate_candidate_decision_payload(
                dict(decision.get("opening_decision") or {})
            )
        except (TypeError, ValueError) as exc:
            raise OpeningCandidateSnapshotError(
                "opening candidate decision payload is invalid"
            ) from exc
        if opening.get("mode") != mode:
            raise OpeningCandidateSnapshotError(
                "opening candidate decision mode mismatch"
            )
        if normalized is opening.get("normalized_input"):
            decision_hash, input_hash = opening_decision_hashes(opening)
        else:
            input_hash = canonical_sha256(normalized)
            decision_hash = canonical_sha256(opening)
        if input_hash != decision.get("normalized_input_hash"):
            raise OpeningCandidateSnapshotError(
                "opening candidate normalized input hash mismatch"
            )
        if decision_hash != decision.get("decision_hash"):
            raise OpeningCandidateSnapshotError(
                "opening candidate decision hash mismatch"
            )
        if decision.get("risk_policy_hash") != item.get("strategy_policy_sha256"):
            raise OpeningCandidateSnapshotError(
                "opening candidate policy binding mismatch"
            )
        if candidate_id != _bound_candidate_id(
            account=expected_account,
            authority=authority,
            market=_market(item.get("market")),
            mode=mode,
            normalized=normalized,
        ):
            raise OpeningCandidateSnapshotError(
                "opening candidate account identity mismatch"
            )
        validated_decision_ids.add(candidate_id)
        if opening.get("accepted") is True:
            accepted_decision_ids.add(candidate_id)

    mode_positions: dict[str, int] = {}
    validated_ranked_ids: set[str] = set()
    for row in ranked:
        mode = str(row.get("strategy_mode") or "")
        mode_positions[mode] = mode_positions.get(mode, 0) + 1
        if row.get("rank") != mode_positions[mode]:
            raise OpeningCandidateSnapshotError("opening candidate rank order is invalid")
        if row.get("candidate_id") not in decision_ids:
            raise OpeningCandidateSnapshotError("ranked candidate is not bound to a decision")
        candidate_id = str(row.get("candidate_id") or "")
        decision = decision_by_id[candidate_id]
        if candidate_id not in validated_decision_ids:
            continue
        if not bool((decision.get("opening_decision") or {}).get("accepted")):
            raise OpeningCandidateSnapshotError(
                "ranked candidate decision is not accepted"
            )
        if row.get("decision_hash") != decision.get("decision_hash"):
            raise OpeningCandidateSnapshotError(
                "ranked candidate decision hash mismatch"
            )
        validated_ranked_ids.add(candidate_id)
    if validated_decision_ids and validated_decision_ids != decision_ids:
        raise OpeningCandidateSnapshotError(
            "opening candidate decision contracts may not be mixed"
        )
    if validated_ranked_ids != accepted_decision_ids:
        raise OpeningCandidateSnapshotError(
            "accepted opening decisions and ranked candidates do not match"
        )
    if "ranking_inputs" in item:
        _validate_ranking_inputs(item["ranking_inputs"], modes=modes, decisions=decision_by_id)
    if "capacity_fx_evidence" in item:
        validate_capacity_fx_evidence(
            item["capacity_fx_evidence"], expected_run_fx_snapshot_sha256=_dependency_hash(dependencies, "fx"),
        )
    if verify_dependency_root is not None:
        _verify_snapshot_sources(
            item, dependencies, base=Path(verify_dependency_root).resolve(),
            run_id=expected_run_id, account=expected_account,
        )
    contract_scope_ids = {
        str(row.get("candidate_id") or "")
        for row in scopes
        if isinstance(row, Mapping) and row.get("scope") == "contract"
    }
    if validated_decision_ids and contract_scope_ids != decision_ids:
        raise OpeningCandidateSnapshotError(
            "opening candidate contract scopes do not match decisions"
        )
    has_strategy_scopes = any(
        isinstance(row, Mapping) and row.get("scope") == "strategy"
        for row in scopes
    )
    full_current_contract = has_strategy_scopes and all(
        isinstance(row, Mapping)
        and {
            "strategy_mode",
            "strategy_status",
            "capacity_status",
            "candidate_count",
            "scope_count",
        }
        <= set(row)
        for row in results
    ) and (not decision_ids or validated_decision_ids == decision_ids)
    if (require_current_contract or single_input) and not full_current_contract:
        raise OpeningCandidateSnapshotError(
            "opening candidate current contract is incomplete"
        )
    if full_current_contract:
        strategy_scopes = [
            row
            for row in scopes
            if isinstance(row, Mapping) and row.get("scope") == "strategy"
        ]
        try:
            reconstructed_statuses = _scan_statuses(
                {
                    "symbol": row.get("symbol"),
                    "strategy_mode": row.get("strategy_mode"),
                    "status": row.get("status"),
                    "reason": row.get("reason_code"),
                    **({"detail": row["reason_detail"]} if "reason_detail" in row else {}),
                    "quote_snapshot_id": row.get("quote_snapshot_id"),
                    "quote_receipt_relpath": row.get("quote_receipt_relpath"),
                    **required_data_coverage_fields(row),
                }
                for row in strategy_scopes
            )
        except (TypeError, ValueError) as exc:
            raise OpeningCandidateSnapshotError(
                "opening candidate strategy scopes are invalid"
            ) from exc
        allowed_scopes = {
            (str(row["symbol"]).upper(), str(row["strategy_mode"]))
            for row in reconstructed_statuses
        }
        for raw_decision in decisions:
            decision = dict(raw_decision)
            normalized = opening_candidate_input(decision)
            decision_scope = (
                _required_text(
                    normalized.get("symbol"),
                    "candidate symbol",
                ).upper(),
                _mode(decision.get("strategy_mode")),
            )
            if decision_scope not in allowed_scopes:
                raise OpeningCandidateSnapshotError(
                    "opening candidate decision escapes scan scope"
                )
        expected_scopes = _scope_results(
            statuses=reconstructed_statuses,
            decisions=decisions,
        )
        if any(actual != expected for actual, expected in zip_longest(scopes, expected_scopes)):
            raise OpeningCandidateSnapshotError(
                "opening candidate scope results are inconsistent"
            )
        expected_results = _strategy_results(
            modes=[str(mode) for mode in modes],
            statuses=reconstructed_statuses,
            ranked=ranked,
            decisions=decisions,
            authority=authority,
        )
        if results != expected_results:
            raise OpeningCandidateSnapshotError(
                "opening candidate strategy results are inconsistent"
            )
        if item.get("opening_status") != _opening_status(
            expected_results,
            scan_statuses=reconstructed_statuses,
        ):
            raise OpeningCandidateSnapshotError(
                "opening candidate aggregate status is inconsistent"
            )


def _validate_ranking_inputs(
    value: Any, *, modes: list[str], decisions: Mapping[str, Mapping[str, Any]],
) -> None:
    if not isinstance(value, dict) or set(value) != set(modes):
        raise OpeningCandidateSnapshotError("opening candidate ranking input modes mismatch")
    for mode, record in value.items():
        if not isinstance(record, dict) or set(record) != {"candidate_ids", "profile"}:
            raise OpeningCandidateSnapshotError("opening candidate ranking inputs are invalid")
        ids = record["candidate_ids"]
        accepted = {
            cid for cid, decision in decisions.items()
            if decision.get("strategy_mode") == mode
            and (decision.get("opening_decision") or {}).get("accepted") is True
        }
        if (
            not isinstance(ids, list) or any(not isinstance(cid, str) for cid in ids)
            or len(ids) != len(set(ids)) or set(ids) != accepted
        ):
            raise OpeningCandidateSnapshotError("opening candidate ranking inputs accepted set mismatch")
        rows = [opening_candidate_input(decisions[cid]) for cid in ids]
        try:
            profile = candidate_ranking_profile(rows, mode=mode)
        except (ValueError, TypeError, KeyError) as exc:
            raise OpeningCandidateSnapshotError("opening candidate ranking profile is invalid") from exc
        if record["profile"] != profile:
            raise OpeningCandidateSnapshotError("opening candidate ranking profile mismatch")


def validate_capacity_fx_evidence(value: Any, *, expected_run_fx_snapshot_sha256: str) -> None:
    """Validate sealed scan-time FX evidence without a live clock or provider read."""
    fields = {
        "schema_version", "evaluated_at_utc", "observation_status", "observation", "observation_sha256",
        "usd_per_cny", "cny_per_hkd", "run_fx_snapshot_sha256", "marker_present",
    }
    if not isinstance(value, dict) or type(value.get("marker_present")) is not bool:
        raise OpeningCandidateSnapshotError("capacity FX evidence shape is invalid")
    expected_fields = fields | ({"marker_value"} if value["marker_present"] else set())
    if (
        set(value) != expected_fields or type(value.get("schema_version")) is not int
        or value["schema_version"] != 1
        or (value["marker_present"] and value["marker_value"] is not None
            and not isinstance(value["marker_value"], str))
    ):
        raise OpeningCandidateSnapshotError("capacity FX evidence shape is invalid")
    if not isinstance(value["evaluated_at_utc"], str):
        raise OpeningCandidateSnapshotError("capacity FX evaluation time is invalid")
    evaluated_at = datetime.fromisoformat(_timestamp(value["evaluated_at_utc"]).replace("Z", "+00:00"))
    digest = value["run_fx_snapshot_sha256"]
    if _sha256(digest, "capacity FX run hash") != digest or digest != expected_run_fx_snapshot_sha256:
        raise OpeningCandidateSnapshotError("capacity FX run dependency mismatch")
    observation = value["observation"]
    if observation is not None and not isinstance(observation, dict):
        raise OpeningCandidateSnapshotError("capacity FX observation is invalid")
    if (
        _sha256(value["observation_sha256"], "capacity FX observation hash") != value["observation_sha256"]
        or canonical_sha256(observation) != value["observation_sha256"]
    ):
        raise OpeningCandidateSnapshotError("capacity FX observation hash mismatch")
    if observation is not None:
        if observation.get("evaluated_at_utc") != value["evaluated_at_utc"]:
            raise OpeningCandidateSnapshotError("capacity FX observation evaluation time mismatch")
        projected = project_exchange_rate_snapshot(observation, purpose="capacity", now=evaluated_at)
        if observation.get("rates") != projected["rates"]:
            raise OpeningCandidateSnapshotError("capacity FX observation rates mismatch")
    if value["observation_status"] != exchange_rate_observation_status(observation, now=evaluated_at):
        raise OpeningCandidateSnapshotError("capacity FX observation status mismatch")
    scalars = exchange_rate_scalars_from_option_context({"exchange_rates": observation})
    for field, scalar in zip(("usd_per_cny", "cny_per_hkd"), scalars):
        actual = value[field]
        if actual is not None and (
            isinstance(actual, bool) or not isinstance(actual, (int, float)) or not math.isfinite(actual) or actual <= 0
        ):
            raise OpeningCandidateSnapshotError("capacity FX scalar is invalid")
        if actual != scalar:
            raise OpeningCandidateSnapshotError("capacity FX scalar mismatch")


_GENERIC_STRATEGY_GAP_REASONS = frozenset(
    {"partial_data", "data_unavailable", "failed", "incomplete", "unavailable"}
)


def _contract_scope_reason_code(scope: Mapping[str, Any]) -> str | None:
    plural_codes: set[str] = set()
    singular_codes: set[str] = set()
    top_level_reasons: set[str] = set()
    rejects = scope.get("rejects")
    if isinstance(rejects, list):
        for reject in rejects:
            if not isinstance(reject, Mapping):
                continue
            value = reject.get("metric_value")
            if isinstance(value, Mapping):
                raw_codes = value.get("reason_codes")
                if isinstance(raw_codes, (list, tuple)) and raw_codes:
                    first_code = next(
                        (str(item).strip() for item in raw_codes if str(item).strip()),
                        "",
                    )
                    if first_code:
                        plural_codes.add(first_code)
                reason_code = str(value.get("reason_code") or "").strip()
                if reason_code:
                    singular_codes.add(reason_code)
            top_level_reason = str(reject.get("reason") or "").strip()
            if top_level_reason:
                top_level_reasons.add(top_level_reason)
    for candidates in (plural_codes, singular_codes, top_level_reasons):
        if candidates:
            return sorted(candidates)[0]
    return None


def _contract_scope_rv_reason(scope: Mapping[str, Any]) -> str | None:
    for reject in scope.get("rejects") or []:
        if not isinstance(reject, Mapping):
            continue
        value = reject.get("metric_value")
        if not isinstance(value, Mapping) or value.get("reason_code") != "term_matched_rv_unavailable":
            continue
        details = value.get("metric_value")
        raw = details.get("reason") if isinstance(details, Mapping) else None
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def build_scan_evidence_stats(
    *,
    decisions: Iterable[Mapping[str, Any]],
    run_id: str,
    account: str,
    market: str,
    account_config_sha256: str,
) -> dict[str, Any]:
    """Summarize contract-level evidence counts using single-contract denominator."""
    unavailable_reasons = frozenset(
        {
            REJECT_EVIDENCE_UNAVAILABLE,
            REJECT_INPUT_INVALID,
            REJECT_INPUT_MISSING,
            REJECT_RISK_EARNINGS_UNAVAILABLE,
            REJECT_RISK_DELTA_UNAVAILABLE,
        }
    )
    evaluated = 0
    evidence_unavailable = 0
    diagnostic_gap = 0
    unavailable_by_reason: dict[str, int] = {}
    for record in decisions:
        if not isinstance(record, Mapping):
            continue
        evaluated += 1
        opening = (
            record.get("opening_decision")
            if isinstance(record.get("opening_decision"), Mapping)
            else record
        )
        if bool(opening.get("accepted")):
            continue
        rejects = opening.get("rejects") or []
        reasons = [str(item.get("reason") or "") for item in rejects if isinstance(item, Mapping)]
        matched = unavailable_reasons.intersection(reasons)
        definitive = set(reasons) - unavailable_reasons
        gap_codes: list[str] = []
        if matched:
            diagnostic_gap += 1
            for item in rejects:
                if not isinstance(item, Mapping) or str(item.get("reason") or "") not in matched:
                    continue
                val = item.get("metric_value")
                code = None
                if isinstance(val, Mapping):
                    raw_codes = val.get("reason_codes")
                    if isinstance(raw_codes, (list, tuple)) and raw_codes:
                        code = str(raw_codes[0])
                    elif val.get("reason_code"):
                        code = str(val.get("reason_code"))
                gap_codes.append(code or "evidence_unavailable")
        if matched and not definitive:
            evidence_unavailable += 1
            for code in sorted(set(gap_codes or ["evidence_unavailable"])):
                unavailable_by_reason[code] = unavailable_by_reason.get(code, 0) + 1
    return {
        "schema_version": "opening_scan_evidence_stats.v1",
        "run_id": run_id,
        "account": account,
        "market": market,
        "account_config_sha256": account_config_sha256,
        "evaluated_contract_count": evaluated,
        "evidence_unavailable_count": evidence_unavailable,
        "diagnostic_evidence_gap_count": diagnostic_gap,
        "eligibility_unresolved_ratio": (
            round(evidence_unavailable / evaluated, 6) if evaluated > 0 else None
        ),
        "diagnostic_gap_ratio": (
            round(diagnostic_gap / evaluated, 6) if evaluated > 0 else None
        ),
        "unavailable_by_reason": dict(sorted(unavailable_by_reason.items())),
    }


def candidate_universe_summary(
    snapshot: Mapping[str, Any],
) -> dict[str, Any]:
    """Derive model/report completeness from frozen strategy scope facts."""

    scopes = snapshot.get("scope_results")
    if scopes is None:
        # Read-only compatibility for legacy/minimal callers. Canonical current
        # snapshots are validated before this projection and always carry the
        # complete scope collection.
        scopes = []
    if not isinstance(scopes, list):
        raise OpeningCandidateSnapshotError(
            "opening candidate scope results are invalid"
        )
    affected_by_scope: dict[tuple[str, str], dict[str, Any]] = {}
    seen: set[tuple[str, str]] = set()
    for raw in scopes:
        if not isinstance(raw, Mapping) or raw.get("scope") != "strategy":
            continue
        symbol = _required_text(raw.get("symbol"), "scope symbol").upper()
        mode = _mode(raw.get("strategy_mode"))
        key = (symbol, mode)
        if key in seen:
            raise OpeningCandidateSnapshotError(
                "opening candidate strategy scope is duplicated"
            )
        seen.add(key)
        status = _required_text(raw.get("status"), "scope status")
        if status not in {
            "completed",
            "not_applicable",
            "failed",
            "incomplete",
            "unavailable",
        }:
            raise OpeningCandidateSnapshotError(
                "opening candidate strategy scope status is invalid"
            )
        reason = str(raw.get("reason_code") or "").strip() or None
        incomplete = status in {"failed", "incomplete", "unavailable"}
        if status == "completed":
            incomplete = (reason or "") not in _CLEAN_NO_CANDIDATE_REASONS
        elif status == "not_applicable":
            incomplete = bool(
                reason
                and reason not in _BENIGN_ACCOUNT_NOT_APPLICABLE_REASONS
            )
        if incomplete:
            coverage_fields = required_data_coverage_fields(raw)
            affected_by_scope[key] = {
                "symbol": symbol,
                "strategy_mode": mode,
                "reason_code": (
                    coverage_fields["required_data_coverage"]["reason_code"]
                    if coverage_fields else reason or status
                ),
                **coverage_fields,
            }
    unavailable_reasons = {
        REJECT_EVIDENCE_UNAVAILABLE,
        REJECT_INPUT_INVALID,
        REJECT_INPUT_MISSING,
        REJECT_RISK_EARNINGS_UNAVAILABLE,
        REJECT_RISK_DELTA_UNAVAILABLE,
    }
    contract_gaps: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for raw in scopes:
        if not isinstance(raw, Mapping) or raw.get("scope") != "contract":
            continue
        raw_reason_codes = raw.get("reason_codes")
        if not isinstance(raw_reason_codes, (list, tuple)):
            raise OpeningCandidateSnapshotError(
                "opening candidate contract scope reasons are invalid"
            )
        reasons = {
            str(item)
            for item in raw_reason_codes
            if str(item)
        }
        unresolved_reasons = reasons & unavailable_reasons
        if not unresolved_reasons or reasons - unavailable_reasons:
            continue
        symbol = _required_text(raw.get("symbol"), "scope symbol").upper()
        mode = _mode(raw.get("strategy_mode"))
        key = (symbol, mode)
        reason_code = _contract_scope_reason_code(raw) or sorted(unresolved_reasons)[0]
        rv_reason = _contract_scope_rv_reason(raw) if reason_code == "term_matched_rv_unavailable" else None
        contract_gaps.setdefault(key, []).append({
            "symbol": symbol, "strategy_mode": mode, "reason_code": reason_code,
            **({"rv_reason": rv_reason} if rv_reason else {}),
            **({"scope": "contract", "contract_symbol": raw["contract_symbol"],
                "expiration": raw.get("expiration")} if raw.get("contract_symbol") else {}),
        })
    affected = []
    for key in sorted(set(affected_by_scope) | set(contract_gaps)):
        strategy_gap = affected_by_scope.get(key)
        detailed_by_contract = {}
        for gap in sorted(contract_gaps.get(key, []), key=lambda item: item["reason_code"]):
            detailed_by_contract.setdefault((gap.get("contract_symbol"), gap.get("expiration"), gap.get("rv_reason")), gap)
        detailed = list(detailed_by_contract.values())
        if strategy_gap and (not detailed or strategy_gap["reason_code"] not in _GENERIC_STRATEGY_GAP_REASONS):
            affected.append(strategy_gap)
        else:
            affected.extend(detailed)
    affected.sort(
        key=lambda row: (
            str(row["strategy_mode"]),
            str(row["symbol"]),
            str(row["reason_code"]),
            str(row.get("contract_symbol") or ""),
        )
    )
    return {
        "status": "partial" if affected else "complete",
        "affected_scopes": affected,
    }


def dependency_from_file(
    *,
    kind: str,
    path: Path,
    base: Path,
    required: bool = True,
) -> dict[str, Any]:
    target = Path(path).resolve()
    root = Path(base).resolve()
    if not target.is_file() or target.is_symlink():
        if required:
            raise OpeningCandidateSnapshotError(f"{kind} dependency is unavailable")
        return {}
    try:
        relpath = target.relative_to(root).as_posix()
    except ValueError as exc:
        raise OpeningCandidateSnapshotError(f"{kind} dependency is outside runtime root") from exc
    return {
        "kind": _required_text(kind, "dependency kind"),
        "relpath": relpath,
        "sha256": file_sha256(target),
    }


def dependency_from_hash(*, kind: str, sha256: str) -> dict[str, Any]:
    return {
        "kind": _required_text(kind, "dependency kind"),
        "relpath": None,
        "sha256": _sha256(sha256, f"{kind} dependency hash"),
    }


def _validate_core_scope(rows: Iterable[dict[str, Any]], *, mode: str, account: str, market: str) -> str:
    identities = []
    try:
        for row in rows:
            if "decision_now_utc" in row:
                decision_time_from_input(row)
            strategy = validate_stored_identity(row, mode=mode, account=account, market=market.lower())
            if strategy is not None and not row["strategy_core"].get("runtime"):
                raise ValueError("strategy runtime identity is missing")
            identities.append(strategy)
        return ranking_profile_from_identities(identities)
    except ValueError as exc:
        raise OpeningCandidateSnapshotError(str(exc)) from exc


def _same_input_items(left: Any, right: Any) -> bool:
    # Equality alone can conflate distinct fingerprints, e.g. True and 1.
    if type(left) is not dict or type(right) is not dict:
        return False
    if left is right:
        return True
    return len(left) == len(right) and all(
        key is other_key and value is other_value
        for (key, value), (other_key, other_value) in zip(left.items(), right.items())
    )


def capture_opening_decision(record: Mapping[str, Any]) -> dict[str, Any]:
    """Keep one private input per standard scan decision when both copies agree."""
    captured = dict(record)
    opening = captured.get("opening_decision")
    supplied = captured.get("normalized_input")
    if type(opening) is dict and _same_input_items(supplied, opening.get("normalized_input")):
        # Detach from both adapter dictionaries before retaining the shared copy.
        facts = dict(supplied)
        captured["normalized_input"] = facts
        captured["opening_decision"] = {**opening, "normalized_input": facts}
    return captured


def capture_opening_decisions(records: Iterable[Mapping[str, Any]]) -> Iterator[dict[str, Any]]:
    """Compact a symbol's private, read-only inputs until standard sealing."""
    bindings: dict[str, tuple[bytes, dict[str, Any]]] = {}
    empty: list[Any] = []
    numbers: dict[str, float] = {}
    strings: dict[str, str] = {}
    for record in records:
        captured = capture_opening_decision(record)
        facts = captured.get("normalized_input")
        if facts is record.get("normalized_input"):
            # Leave mismatched adapter inputs untouched for the sealer to reject.
            yield captured
            continue
        for field in ("strategy_core", "same_symbol_ranking_context"):
            identity = facts.get(field)
            if type(identity) is dict:
                try:
                    encoded = canonical_json_bytes(identity)
                except (TypeError, ValueError):
                    facts[field] = deepcopy(identity)
                    continue
                previous = bindings.get(field)
                if previous is None or previous[0] != encoded or identity != previous[1]:
                    shared = deepcopy(identity)
                    bindings[field] = (encoded, shared)
                    facts[field] = shared
                else:
                    facts[field] = previous[1]
        for key, value in facts.items():
            if type(value) is list and not value:
                facts[key] = empty
            elif type(value) is str:
                if len(strings) >= 1024:
                    strings.clear()
                facts[key] = strings.setdefault(value, value)
            elif type(value) is float and math.isfinite(value):
                if len(numbers) >= 512:
                    numbers.clear()
                facts[key] = numbers.setdefault(value.hex(), value)
        opening = captured.get("opening_decision")
        if type(opening) is dict and type(opening.get("rejects")) is list and not opening["rejects"]:
            opening["rejects"] = empty
        yield captured


def _evaluation_input(record: Mapping[str, Any]) -> dict[str, Any]:
    facts = record.get("normalized_input")
    return facts if type(facts) is dict else dict(facts or {})


def _snapshot_decisions(
    rows_by_mode: Mapping[str, Iterable[Mapping[str, Any]]],
    *,
    statuses: Iterable[Mapping[str, Any]],
    account: str,
    authority: Mapping[str, Any],
    market: str,
    risk_policy_hash: str,
    candidate_evaluations: (
        Mapping[str, Iterable[Mapping[str, Any]]] | None
    ),
) -> tuple[list[dict[str, Any]], dict[tuple[str, str, str, str], dict[str, Any]]]:
    status_rows = list(statuses)
    expected_modes = {str(item["strategy_mode"]) for item in status_rows}
    allowed_scopes = {
        (
            str(item.get("symbol") or "").strip().upper(),
            _mode(item.get("strategy_mode")),
        )
        for item in status_rows
    }
    quote_bindings = {
        (
            str(item.get("symbol") or "").strip().upper(),
            _mode(item.get("strategy_mode")),
        ): str(item.get("quote_snapshot_id") or "").strip() or None
        for item in status_rows
    }
    evaluation_rows: dict[str, list[dict[str, Any]]] = {}
    if candidate_evaluations is None:
        for raw_mode, rows in rows_by_mode.items():
            mode = _mode(raw_mode)
            for raw in rows:
                normalized = dict(raw or {})
                _validate_core_scope([normalized], mode=mode, account=account, market=market)
                strategy = validate_strategy_identity(normalized, mode=mode, account=account, market=market.lower())
                opening = (
                    evaluate_candidates([normalized], strategy=strategy)["decisions"][0]["opening_decision"]
                    if strategy is not None else evaluate_opening_candidate_policy(normalized, mode=mode)
                )
                if opening.get("accepted") is not True:
                    raise OpeningCandidateSnapshotError(
                        "final candidate is not accepted by opening policy"
                    )
                normalized = dict(opening.get("normalized_input") or normalized)
                evaluation_rows.setdefault(mode, []).append(
                    {
                        "normalized_input": normalized,
                        "opening_decision": opening,
                    }
                )
    else:
        for raw_mode, rows in candidate_evaluations.items():
            mode = _mode(raw_mode)
            target = evaluation_rows.setdefault(mode, []) if mode in expected_modes else None
            for item in rows:
                if target is None:
                    raise OpeningCandidateSnapshotError(
                        "candidate decision strategy scope was not scanned"
                    )
                target.append(dict(item or {}))

    out: list[dict[str, Any]] = []
    index: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for mode, rows in evaluation_rows.items():
        _validate_core_scope(
            (_evaluation_input(record) for record in rows),
            mode=mode, account=account, market=market,
        )
        for record in rows:
            normalized = _evaluation_input(record)
            validate_strategy_identity(normalized, mode=mode, account=account, market=market.lower())
            decision_scope = (
                _required_text(normalized.get("symbol"), "candidate symbol").upper(),
                mode,
            )
            if decision_scope not in allowed_scopes:
                raise OpeningCandidateSnapshotError(
                    "opening candidate decision escapes scan scope"
                )
            key = _contract_key(mode, normalized)
            if key in index:
                raise OpeningCandidateSnapshotError(
                    "opening candidate contract identity is duplicated"
                )
            try:
                opening = validate_candidate_decision_payload(
                    dict(record.get("opening_decision") or {})
                )
            except (TypeError, ValueError) as exc:
                raise OpeningCandidateSnapshotError(
                    "opening candidate decision payload is invalid"
                ) from exc
            if opening.get("mode") != mode:
                raise OpeningCandidateSnapshotError(
                    "opening candidate decision mode mismatch"
                )
            decision_input = opening.get("normalized_input")
            if not isinstance(decision_input, dict):
                raise OpeningCandidateSnapshotError(
                    "opening candidate normalized input mismatch"
                )
            decision_hash, normalized_input_hash = opening_decision_hashes(opening)
            if not _same_input_items(normalized, decision_input) and canonical_sha256(normalized) != normalized_input_hash:
                raise OpeningCandidateSnapshotError(
                    "opening candidate normalized input mismatch"
                )
            if (
                str(opening.get("symbol") or "").strip().upper()
                != str(normalized.get("symbol") or "").strip().upper()
                or str(opening.get("contract_symbol") or "").strip()
                != str(normalized.get("contract_symbol") or "").strip()
            ):
                raise OpeningCandidateSnapshotError(
                    "opening candidate decision identity mismatch"
                )
            candidate_id = _bound_candidate_id(
                account=account,
                authority=authority,
                market=market,
                mode=mode,
                normalized=normalized,
            )
            decision = {
                "schema_version": "opening_candidate_decision.v2",
                "candidate_id": candidate_id,
                "strategy_mode": mode,
                "normalized_input_hash": normalized_input_hash,
                "decision_hash": decision_hash,
                "risk_policy_hash": risk_policy_hash,
                "quote_snapshot_id": quote_bindings.get(
                    (str(normalized.get("symbol") or "").strip().upper(), mode)
                ),
                "opening_decision": opening,
            }
            out.append(decision)
            index[key] = decision
        # The snapshot now owns the validated decisions for this mode.
        rows.clear()
    out.sort(key=lambda row: (str(row.get("strategy_mode")), str(row.get("candidate_id"))))
    return out, index


def _ranked_candidates(
    rows_by_mode: Mapping[str, Iterable[Mapping[str, Any]]],
    *,
    modes: list[str],
    decision_index: Mapping[tuple[str, str, str, str], Mapping[str, Any]],
    account: str,
    authority: Mapping[str, Any],
    market: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    combined: list[dict[str, Any]] = []
    ranking_inputs: dict[str, Any] = {}
    for mode in modes:
        source_rows: list[dict[str, Any]] = []
        for item in rows_by_mode.get(mode, []):
            final_row = dict(item)
            decision = decision_index.get(_contract_key(mode, final_row))
            if decision is None:
                raise OpeningCandidateSnapshotError(
                    "final candidate is not represented in candidate decisions"
                )
            opening = dict(decision.get("opening_decision") or {})
            if opening.get("accepted") is not True:
                raise OpeningCandidateSnapshotError(
                    "final candidate is not accepted by opening policy"
                )
            # Ranking and explanation isolate template inputs before invoking them.
            normalized = opening_candidate_input(decision)
            if final_row.get("strategy_core") != normalized.get("strategy_core"):
                raise OpeningCandidateSnapshotError("final candidate strategy identity mismatch")
            if final_row.get("decision_now_utc") != normalized.get("decision_now_utc"):
                raise OpeningCandidateSnapshotError("final candidate decision time mismatch")
            if final_row.get("same_symbol_ranking_context") != normalized.get("same_symbol_ranking_context"):
                raise OpeningCandidateSnapshotError("final candidate net delivery context mismatch")
            source_rows.append(normalized)
        profile = _validate_core_scope(source_rows, mode=mode, account=account, market=market)
        ranking_inputs[mode] = {
            "candidate_ids": [
                str(decision_index[_contract_key(mode, row)]["candidate_id"]) for row in source_rows
            ],
            "profile": profile,
        }
        explanations = explain_ranked_candidates(source_rows, mode=mode, read_only=True)
        for mode_rank, ranked_row in enumerate(
            rank_candidates(source_rows, mode=mode, read_only=True),
            start=1,
        ):
            key = _contract_key(mode, ranked_row)
            decision = decision_index.get(key)
            if decision is None:
                raise OpeningCandidateSnapshotError(
                    "final candidate is not represented in candidate decisions"
                )
            opening = dict(decision.get("opening_decision") or {})
            if opening.get("accepted") is not True:
                raise OpeningCandidateSnapshotError(
                    "final candidate is not accepted by opening policy"
                )
            candidate_id = _bound_candidate_id(
                account=account,
                authority=authority,
                market=market,
                mode=mode,
                normalized=ranked_row,
            )
            if candidate_id != decision.get("candidate_id"):
                raise OpeningCandidateSnapshotError("final candidate identity mismatch")
            combined.append(
                {
                    "candidate_id": candidate_id,
                    "strategy_mode": mode,
                    "rank": mode_rank,
                    "ranking": explanations[str(ranked_row.get("contract_symbol") or ranked_row.get("option_symbol") or "")],
                    "decision_hash": decision.get("decision_hash"),
                    "risk_policy_hash": decision.get("risk_policy_hash"),
                    "quote_snapshot_id": decision.get("quote_snapshot_id"),
                }
            )
    # A strategy rank is authoritative; cross-strategy interleaving is stable only.
    # Consumers expect each strategy's contiguous order, not a cross-strategy rank.
    return sorted(combined, key=lambda row: (modes.index(str(row["strategy_mode"])), int(row["rank"]))), ranking_inputs


def _strategy_results(
    *,
    modes: list[str],
    statuses: list[dict[str, Any]],
    ranked: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
    authority: Mapping[str, Any],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for mode in modes:
        scoped = [item for item in statuses if item["strategy_mode"] == mode]
        counts = sum(1 for item in ranked if item["strategy_mode"] == mode)
        values = {str(item["status"]) for item in scoped}
        reasons = {
            str(item.get("reason") or "")
            for item in scoped
            if str(item.get("reason") or "")
        }
        unavailable_input_status = _unavailable_input_strategy_status(
            decisions,
            mode=mode,
        )
        partial_reasons = _CLEAN_NO_CANDIDATE_REASONS | {"partial_data"}
        if authority.get("broker_id") == "longbridge" and authority.get("status") != "available":
            status = "data_unavailable"
        elif counts:
            # Fully evaluated candidates remain usable when another symbol is
            # blocked. Scope completeness is reported separately.
            status = "candidates_found"
        elif values == {"not_applicable"}:
            status = (
                "no_candidate"
                if reasons
                and reasons <= _BENIGN_ACCOUNT_NOT_APPLICABLE_REASONS
                else "not_applicable"
            )
        elif (
            values <= {"completed", "not_applicable"}
            and "partial_data" in reasons
            and reasons <= partial_reasons
        ):
            status = "partial_data"
        elif unavailable_input_status is not None:
            # A contract that could not pass input normalization is missing
            # decision evidence. It cannot support a clean zero-candidate seal,
            # even if an upstream scope accidentally reported ``no_candidate``.
            # Preserve mixed usable/unavailable evidence as ``partial_data``.
            status = unavailable_input_status
        elif (
            values <= {"completed", "not_applicable"}
            and reasons <= _CLEAN_NO_CANDIDATE_REASONS
        ):
            status = "no_candidate"
        elif values <= {"completed", "not_applicable"}:
            # Completed scopes that carry an evidence-availability reason other
            # than a clean no-candidate must not collapse into a silent empty.
            status = "data_unavailable"
        elif values & {"failed", "incomplete", "unavailable"} and any(
            (
                item["status"] == "completed"
                and str(item.get("reason") or "") in partial_reasons
            )
            or (
                item["status"] == "not_applicable"
                and str(item.get("reason") or "") in _BENIGN_ACCOUNT_NOT_APPLICABLE_REASONS
            )
            for item in scoped
        ):
            # One blocked symbol leaves a partial universe, not an unavailable
            # strategy, when another symbol has a usable result or a benign account skip.
            status = "partial_data"
        else:
            status = "data_unavailable"
        out.append(
            {
                "strategy_mode": mode,
                "strategy_status": status,
                "capacity_status": (
                    "not_applicable"
                    if status == "not_applicable"
                    else str(authority.get("status") or "unavailable")
                ),
                "candidate_count": counts,
                "scope_count": len(scoped),
            }
        )
    return out


def _unavailable_input_strategy_status(
    decisions: Iterable[Mapping[str, Any]],
    *,
    mode: str,
) -> str | None:
    unavailable_reasons = {REJECT_INPUT_INVALID, REJECT_INPUT_MISSING, REJECT_RISK_DELTA_UNAVAILABLE}
    evaluated_count = 0
    unavailable_count = 0
    for decision in decisions:
        if str(decision.get("strategy_mode") or "") != mode:
            continue
        opening = decision.get("opening_decision")
        if not isinstance(opening, Mapping):
            continue
        evaluated_count += 1
        reasons = {
            str(reject.get("reason") or "")
            for reject in opening.get("rejects") or []
            if isinstance(reject, Mapping)
        }
        if reasons & unavailable_reasons:
            unavailable_count += 1
    if unavailable_count == 0:
        return None
    if unavailable_count < evaluated_count:
        return "partial_data"
    return "data_unavailable"


def _opening_status(
    results: list[dict[str, Any]],
    *,
    scan_statuses: list[dict[str, Any]],
) -> str:
    observed_scopes = [
        item
        for item in scan_statuses
        if str(item.get("status") or "") != "not_applicable"
    ]
    if observed_scopes and all(
        str(item.get("reason") or "") == "market_closed"
        for item in observed_scopes
    ):
        return "market_closed"
    if any(int(item.get("candidate_count") or 0) > 0 for item in results):
        # Accepted rows are fully evaluated Candidate Engine outcomes. A
        # failed sibling scope makes the universe partial, but must not erase
        # those candidates or turn the account-wide opening result into an
        # unavailable input. Completeness is projected separately from the
        # content-hashed strategy scope rows.
        return "candidates_found"
    scope_states = {str(item.get("status") or "") for item in scan_statuses}
    if scope_states & {"completed", "not_applicable"} and scope_states & {
        "failed",
        "incomplete",
        "unavailable",
    }:
        return "partial_data"
    statuses = {str(item["strategy_status"]) for item in results}
    if "partial_data" in statuses:
        return "partial_data"
    if statuses & {"candidates_found", "no_candidate"} and "data_unavailable" in statuses:
        return "partial_data"
    if statuses <= {"data_unavailable", "not_applicable"}:
        return "data_unavailable"
    return "no_candidate"


def _scope_results(
    *,
    statuses: list[dict[str, Any]],
    decisions: list[Mapping[str, Any]],
) -> Iterator[dict[str, Any]]:
    # Preserve the snapshot order (contract before strategy). Sort references
    # so validation can compare one projected row at a time.
    def contract_order(decision):
        facts = opening_candidate_input(decision)
        return (
            str(decision.get("strategy_mode")), str(facts.get("symbol")),
            str(facts.get("expiration")), str(facts.get("contract_symbol")),
        )

    for decision in sorted(decisions, key=contract_order):
        normalized = opening_candidate_input(decision)
        opening = decision.get("opening_decision") or {}
        rejects = [dict(item) for item in opening.get("rejects") or []]
        yield {
            "scope": "contract",
            "candidate_id": decision.get("candidate_id"),
            "symbol": normalized.get("symbol"),
            "strategy_mode": decision.get("strategy_mode"),
            "expiration": normalized.get("expiration"),
            "option_type": normalized.get("option_type"),
            "strike": normalized.get("strike"),
            "contract_symbol": normalized.get("contract_symbol"),
            **required_data_coverage_fields(normalized),
            "status": "accepted" if opening.get("accepted") is True else "rejected",
            "reason_codes": sorted(
                {
                    str(item.get("reason") or "")
                    for item in rejects
                    if str(item.get("reason") or "")
                }
            ),
            "rejects": rejects,
            "normalized_input_hash": decision.get("normalized_input_hash"),
            "decision_hash": decision.get("decision_hash"),
        }
    for status in sorted(statuses, key=lambda row: (str(row["strategy_mode"]), str(row["symbol"]))):
        yield {
            "scope": "strategy",
            "symbol": status["symbol"],
            "strategy_mode": status["strategy_mode"],
            "status": status["status"],
            "reason_code": status.get("reason") or None,
            **({"reason_detail": status["detail"]} if "detail" in status else {}),
            "quote_snapshot_id": status.get("quote_snapshot_id"),
            "quote_receipt_relpath": status.get("quote_receipt_relpath"),
            **required_data_coverage_fields(status),
        }


def _dependencies(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in rows:
        item = dict(raw or {})
        kind = _required_text(item.get("kind"), "dependency kind")
        if kind in seen:
            raise OpeningCandidateSnapshotError(f"duplicate dependency kind: {kind}")
        seen.add(kind)
        relpath = item.get("relpath")
        if relpath not in (None, ""):
            relpath = str(relpath)
            path = Path(relpath)
            if path.is_absolute() or ".." in path.parts:
                raise OpeningCandidateSnapshotError(f"invalid dependency path: {kind}")
        else:
            relpath = None
        out.append(
            {
                "kind": kind,
                "relpath": relpath,
                "sha256": _sha256(item.get("sha256"), f"{kind} dependency hash"),
            }
        )
    required = {"required_data", "portfolio", "ledger", "fx", "earnings_rv"}
    missing = sorted(required - seen)
    if missing:
        raise OpeningCandidateSnapshotError(
            "opening candidate dependencies are incomplete: " + ",".join(missing)
        )
    return sorted(out, key=lambda row: str(row["kind"]))


def _verify_snapshot_sources(
    item: Mapping[str, Any], dependencies: list[dict[str, Any]], *, base: Path, run_id: str, account: str,
) -> None:
    _verify_dependency_files(dependencies, base=base, run_id=run_id, account=account)
    if "capacity_fx_evidence" not in item:
        return
    from src.application.current_fx_run import RunFXError, load_run_fx_snapshot

    evidence = item["capacity_fx_evidence"]
    try:
        run_fx, run_fx_hash = load_run_fx_snapshot(base=base, run_id=run_id)
    except RunFXError as exc:
        raise OpeningCandidateSnapshotError("capacity FX run source is unavailable or invalid") from exc
    if run_fx_hash != evidence["run_fx_snapshot_sha256"]:
        raise OpeningCandidateSnapshotError("capacity FX run source hash mismatch")
    expected_observation = project_exchange_rate_snapshot(
        run_fx, purpose="capacity",
        now=datetime.fromisoformat(evidence["evaluated_at_utc"].replace("Z", "+00:00")),
    )
    if canonical_sha256(expected_observation) != evidence["observation_sha256"]:
        raise OpeningCandidateSnapshotError("capacity FX observation run source mismatch")


def _verify_dependency_files(
    rows: list[dict[str, Any]],
    *,
    base: Path,
    run_id: str,
    account: str,
) -> None:
    account_state = base / "output_runs" / run_id / "accounts" / account / "state"
    for item in rows:
        relpath = item.get("relpath")
        if not relpath:
            continue
        target = (base / str(relpath)).resolve()
        try:
            target.relative_to(base)
        except ValueError as exc:
            raise OpeningCandidateSnapshotError("opening candidate dependency escapes runtime root") from exc
        if not target.is_file() or target.is_symlink():
            raise OpeningCandidateSnapshotError(
                f"opening candidate dependency is missing: {item['kind']}"
            )
        if file_sha256(target) != item["sha256"]:
            raise OpeningCandidateSnapshotError(
                f"opening candidate dependency hash mismatch: {item['kind']}"
            )
    if not account_state.parent.is_dir():
        raise OpeningCandidateSnapshotError("opening candidate account-run path is unavailable")


def _dependency_hash(rows: list[dict[str, Any]], kind: str) -> str:
    for item in rows:
        if item["kind"] == kind:
            return str(item["sha256"])
    raise OpeningCandidateSnapshotError(f"opening candidate dependency is missing: {kind}")


def _scan_statuses(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw in rows:
        item = dict(raw or {})
        symbol = _required_text(item.get("symbol"), "scan status symbol").upper()
        mode = _mode(item.get("strategy_mode"))
        key = (symbol, mode)
        if key in seen:
            raise OpeningCandidateSnapshotError("opening candidate scan scope is duplicated")
        seen.add(key)
        status = _required_text(item.get("status"), "scan status")
        if status not in {"completed", "not_applicable", "failed", "incomplete", "unavailable"}:
            raise OpeningCandidateSnapshotError("opening candidate scan status is invalid")
        out.append(
            {
                "symbol": symbol,
                "strategy_mode": mode,
                "status": status,
                "reason": str(item.get("reason") or "").strip() or None,
                **(
                    {"detail": item["detail"].strip()}
                    if isinstance(item.get("detail"), str) and item["detail"].strip()
                    else {}
                ),
                "quote_snapshot_id": str(item.get("quote_snapshot_id") or "").strip() or None,
                "quote_receipt_relpath": str(item.get("quote_receipt_relpath") or "").strip() or None,
                **required_data_coverage_fields(item),
            }
        )
    return sorted(out, key=lambda row: (str(row["symbol"]), str(row["strategy_mode"])))


def _physical_account(
    raw: Mapping[str, Any],
    *,
    account: str,
    market: str,
) -> dict[str, Any]:
    item = dict(raw or {})
    authority_status = str(item.get("status") or "").strip().lower()
    if authority_status not in {"available", "unavailable"}:
        raise OpeningCandidateSnapshotError("physical account authority status is invalid")
    broker = item.get("broker_id", "futu")
    if broker == "longbridge":
        binding = broker_capacity_binding({"portfolio_source_name": broker, "capacity_authority": item})
        if (
            item.get("source") != "longbridge"
            or item.get("schema_version") != "physical_account_capacity_authority.v2"
            or "futu_account_id" in item
            or (authority_status == "available" and not binding)
        ):
            raise OpeningCandidateSnapshotError("physical broker account authority is unavailable")
        # Missing proof is publishable diagnostic evidence, never usable capacity.
        account_id = item.get("broker_account_id")
        if authority_status == "available" or account_id is not None:
            account_id = _required_text(account_id, "broker_account_id")
        identity = {"broker_id": broker, "broker_account_id": account_id}
    else:
        if broker != "futu" or str(item.get("source") or "").lower() != "opend":
            raise OpeningCandidateSnapshotError("physical OpenD account authority is unavailable")
        identity = {"futu_account_id": _required_text(item.get("futu_account_id"), "futu_account_id")}

    if str(item.get("logical_account") or "").lower() != account:
        raise OpeningCandidateSnapshotError("physical account logical binding mismatch")
    authority_market = _market(item.get("market"))
    if authority_market != market:
        raise OpeningCandidateSnapshotError("physical account market binding mismatch")
    trd_env = _required_text(item.get("trd_env"), "trade_env").upper()
    if trd_env not in {"REAL", "SIMULATE"}:
        raise OpeningCandidateSnapshotError("physical account trade environment is invalid")
    return {
        **item,
        "logical_account": account,
        **identity,
        "trd_env": trd_env,
        "market": market,
    }


def _bound_candidate_id(
    *,
    account: str,
    authority: Mapping[str, Any],
    market: str,
    mode: str,
    normalized: Mapping[str, Any],
) -> str:
    return canonical_sha256(
        {
            **({"schema": "opening_candidate_identity.v2",
                "broker_id": authority["broker_id"], "broker_account_id": authority["broker_account_id"],
                "trade_env": authority["trd_env"], "capacity_authority_status": authority["status"],
                "credential_binding_sha256": authority.get("credential_binding_sha256")}
               if authority.get("broker_id") == "longbridge"
               else {"schema": "opening_candidate_identity.v1", "futu_account_id": authority["futu_account_id"]}),
            "account": account,
            "market": market,
            "strategy_mode": mode,
            "symbol": str(normalized.get("symbol") or "").upper(),
            "contract_symbol": str(normalized.get("contract_symbol") or ""),
            "expiration": str(normalized.get("expiration") or ""),
            "strike": normalized.get("strike"),
        }
    )


def _contract_key(mode: str, row: Mapping[str, Any]) -> tuple[str, str, str, str]:
    symbol = _required_text(row.get("symbol"), "candidate symbol").upper()
    contract = _required_text(row.get("contract_symbol"), "candidate contract_symbol")
    expiration = _required_text(row.get("expiration"), "candidate expiration")
    return mode, symbol, expiration, contract


def _market(value: Any) -> str:
    raw = str(value or "").strip().upper()
    if raw in {"US", "HK"}:
        return raw
    inferred = symbol_market(raw)
    if inferred in {"US", "HK"}:
        return str(inferred)
    raise OpeningCandidateSnapshotError("opening candidate market is invalid")


def _mode(value: Any) -> str:
    mode = str(value or "").strip().lower()
    if mode not in {"put", "call"}:
        raise OpeningCandidateSnapshotError("opening candidate strategy mode is invalid")
    return mode


def _sha256(value: Any, field: str) -> str:
    text = str(value or "").strip().lower()
    if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
        raise OpeningCandidateSnapshotError(f"{field} is invalid")
    return text


def _timestamp(value: datetime | str | Any) -> str:
    if isinstance(value, datetime):
        parsed = value
    else:
        text = _required_text(value, "sealed_at_utc")
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise OpeningCandidateSnapshotError("sealed_at_utc is invalid") from exc
    if parsed.tzinfo is None:
        raise OpeningCandidateSnapshotError("sealed_at_utc must be timezone-aware")
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


__all__ = [
    "validate_capacity_fx_evidence",
    "OPENING_CANDIDATE_SNAPSHOT_FILE",
    "OPENING_CANDIDATE_SNAPSHOT_SCHEMA",
    "OpeningCandidateSnapshotError",
    "candidate_universe_summary",
    "dependency_from_file",
    "dependency_from_hash",
    "load_opening_candidate_snapshot",
    "load_opening_candidate_snapshot_with_digest",
    "ranked_opening_candidate_decisions",
    "ranked_opening_candidates",
    "rejected_opening_candidate_decisions",
    "seal_opening_candidate_snapshot",
    "strategy_policy_hash",
    "validate_opening_candidate_snapshot",
]
