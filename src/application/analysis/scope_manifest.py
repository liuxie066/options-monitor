"""Trusted read-only same-generation scope-manifest verification (Stage 1a / Q1)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
import hmac
from pathlib import Path
from typing import Any

from domain.domain.symbol_identity import resolve_symbol_identity
from src.application.analysis.contracts import (
    ALLOWED_ACCOUNT_ALIASES,
    ALLOWED_CONFIG_SOURCES,
    ALLOWED_MARKETS,
    AnalysisExportError,
    SCOPE_MANIFEST_SCHEMA_VERSION,
    canonical_json_bytes,
    canonical_json_sha256,
    format_utc_iso,
    is_sha256_hex,
    is_valid_account_label,
    is_valid_flat_run_id,
    load_strict_json_bytes,
    parse_utc_timestamp,
    read_regular_file_bytes_nofollow,
    require_exact_keys,
    sha256_bytes,
)


MAX_SCOPE_MANIFEST_BYTES = 1024 * 1024

_MANIFEST_KEYS = frozenset(
    {
        "schema_version",
        "issuer",
        "source_run_id",
        "report_sha256",
        "evidence_sha256",
        "generated_at_utc",
        "config_source",
        "config_generation",
        "market",
        "market_accounts",
        "symbol_authorizations",
        "proof",
    }
)
_GENERATION_KEYS = frozenset(
    {
        "generation_id",
        "config_sha256",
        "archive_record_id",
        "run_binding_sha256",
    }
)
_SYMBOL_AUTH_KEYS = frozenset(
    {
        "canonical_symbol",
        "source",
        "accounts",
        "accounts_key_absent_verified",
    }
)
_PROOF_KEYS = frozenset({"scheme", "key_id", "signature"})


@dataclass(frozen=True)
class GenerationChainRecord:
    """Trusted immutable archive record proving a report run used a specific config generation."""

    generation_id: str
    issuer: str
    market: str
    config_source: str
    config_sha256: str
    archive_record_id: str
    source_run_id: str
    generated_at_utc: str
    market_accounts: tuple[str, ...] | None = None
    symbol_authorizations_sha256: str | None = None


@dataclass(frozen=True)
class ScopeManifestTrustStore:
    """Trusted verifier state kept strictly inside the trusted local domain."""

    trusted_issuers: frozenset[str]
    issuer_keys: Mapping[str, Mapping[str, bytes]]
    generation_records: Mapping[str, GenerationChainRecord]


@dataclass(frozen=True)
class SymbolAuthorization:
    canonical_symbol: str
    source: str
    accounts: frozenset[str]
    accounts_key_absent_verified: bool


@dataclass(frozen=True)
class VerifiedScopeAuthorization:
    """Trusted-domain authorization output; never serialized directly to model-visible outputs."""

    manifest_sha256: str
    issuer: str
    source_run_id: str
    config_source: str
    config_generation_id: str
    config_sha256: str
    market: str
    account_alias: str
    real_account: str
    market_accounts: frozenset[str]
    known_other_accounts: frozenset[str]
    authorized_symbols: tuple[str, ...]
    symbol_authorizations: Mapping[str, SymbolAuthorization]


def compute_run_binding_sha256(
    *,
    archive_record_id: str,
    config_sha256: str,
    config_source: str,
    generation_id: str,
    generated_at_utc: str,
    market: str,
    source_run_id: str,
) -> str:
    normalized_ts = format_utc_iso(parse_utc_timestamp(generated_at_utc, field_name="generated_at_utc"))
    return canonical_json_sha256(
        {
            "archive_record_id": archive_record_id,
            "config_sha256": config_sha256,
            "config_source": config_source,
            "generated_at_utc": normalized_ts,
            "generation_id": generation_id,
            "market": market,
            "source_run_id": source_run_id,
        }
    )


def _coerce_account_iterable(
    raw: Any,
    *,
    error_code: str,
    label: str,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    if isinstance(raw, (str, bytes, bytearray, Mapping)) or not isinstance(raw, Iterable):
        raise AnalysisExportError(
            error_code,
            f"{label} must be a collection of account labels, not a scalar or mapping",
        )
    out: list[str] = []
    for item in raw:
        if not is_valid_account_label(item):
            raise AnalysisExportError(error_code, f"{label} contains invalid account label")
        out.append(item)
    if not allow_empty and not out:
        raise AnalysisExportError(error_code, f"{label} must be non-empty")
    return tuple(out)


def _normalize_symbol_auth_input(item: Any, *, index: int) -> dict[str, Any]:
    if not isinstance(item, Mapping):
        raise AnalysisExportError(
            "SCOPE_MANIFEST_INVALID",
            f"symbol_authorizations[{index}] must be a mapping",
        )
    checked = require_exact_keys(
        dict(item),
        required=_SYMBOL_AUTH_KEYS,
        label=f"symbol_authorizations[{index}]",
    )
    canonical_symbol = checked["canonical_symbol"]
    if not isinstance(canonical_symbol, str) or not canonical_symbol.strip() or canonical_symbol != canonical_symbol.strip():
        raise AnalysisExportError(
            "SCOPE_MANIFEST_INVALID",
            f"symbol_authorizations[{index}].canonical_symbol must be a trimmed non-empty string",
        )
    source = checked["source"]
    if not isinstance(source, str) or not source.strip() or source != source.strip():
        raise AnalysisExportError(
            "SCOPE_MANIFEST_INVALID",
            f"symbol_authorizations[{index}].source must be a trimmed non-empty string",
        )
    key_absent = checked["accounts_key_absent_verified"]
    if type(key_absent) is not bool:
        raise AnalysisExportError(
            "SCOPE_MANIFEST_INVALID",
            f"symbol_authorizations[{index}].accounts_key_absent_verified must be a bool",
        )
    accounts = _coerce_account_iterable(
        checked["accounts"],
        error_code="SCOPE_MANIFEST_INVALID",
        label=f"symbol_authorizations[{index}].accounts",
        allow_empty=False,
    )
    if len(set(accounts)) != len(accounts):
        raise AnalysisExportError(
            "SCOPE_MANIFEST_CONFLICT",
            f"symbol_authorizations[{index}].accounts contains duplicate account label",
        )
    return {
        "canonical_symbol": canonical_symbol,
        "source": source,
        "accounts": list(accounts),
        "accounts_key_absent_verified": key_absent,
    }


def compute_symbol_authorizations_sha256(symbol_authorizations: Iterable[Mapping[str, Any]]) -> str:
    if isinstance(symbol_authorizations, (str, bytes, bytearray, Mapping)) or not isinstance(
        symbol_authorizations, Iterable
    ):
        raise AnalysisExportError(
            "SCOPE_MANIFEST_INVALID",
            "symbol_authorizations must be an iterable of authorization mappings",
        )
    normalized_items = [
        _normalize_symbol_auth_input(item, index=index)
        for index, item in enumerate(symbol_authorizations)
    ]
    canonical_items = sorted(
        (
            {
                "accounts": sorted(item["accounts"]),
                "accounts_key_absent_verified": item["accounts_key_absent_verified"],
                "canonical_symbol": item["canonical_symbol"],
                "source": item["source"],
            }
            for item in normalized_items
        ),
        key=lambda row: row["canonical_symbol"],
    )
    return canonical_json_sha256(canonical_items)


def sign_scope_manifest_payload(payload_without_proof: Mapping[str, Any], *, key: bytes) -> str:
    if not isinstance(key, (bytes, bytearray)) or len(key) < 16:
        raise AnalysisExportError("INVALID_SIGNING_KEY", "scope manifest HMAC key must be at least 16 bytes")
    return hmac.new(bytes(key), canonical_json_bytes(dict(payload_without_proof)), hashlib.sha256).hexdigest()


def issue_scope_manifest(
    *,
    issuer: str,
    key_id: str,
    signing_key: bytes,
    source_run_id: str,
    report_sha256: str,
    evidence_sha256: str,
    generated_at_utc: str,
    config_source: str,
    generation_id: str,
    config_sha256: str,
    archive_record_id: str,
    market: str,
    market_accounts: Iterable[str],
    symbol_authorizations: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Build and sign a canonical `om.analysis.scope_manifest.v1` document (offline trusted helper)."""
    normalized_ts = format_utc_iso(parse_utc_timestamp(generated_at_utc, field_name="generated_at_utc"))
    accounts_tuple = _coerce_account_iterable(
        market_accounts,
        error_code="SCOPE_MANIFEST_INVALID",
        label="market_accounts",
        allow_empty=False,
    )
    if len(set(accounts_tuple)) != len(accounts_tuple):
        raise AnalysisExportError("SCOPE_MANIFEST_CONFLICT", "market_accounts contains duplicate account label")
    accounts_list = list(accounts_tuple)
    if isinstance(symbol_authorizations, (str, bytes, bytearray, Mapping)) or not isinstance(
        symbol_authorizations, Iterable
    ):
        raise AnalysisExportError(
            "SCOPE_MANIFEST_INVALID",
            "symbol_authorizations must be an iterable of authorization mappings",
        )
    symbols_list = [
        _normalize_symbol_auth_input(item, index=index)
        for index, item in enumerate(symbol_authorizations)
    ]
    body: dict[str, Any] = {
        "schema_version": SCOPE_MANIFEST_SCHEMA_VERSION,
        "issuer": str(issuer),
        "source_run_id": str(source_run_id),
        "report_sha256": str(report_sha256),
        "evidence_sha256": str(evidence_sha256),
        "generated_at_utc": normalized_ts,
        "config_source": str(config_source),
        "config_generation": {
            "generation_id": str(generation_id),
            "config_sha256": str(config_sha256),
            "archive_record_id": str(archive_record_id),
            "run_binding_sha256": compute_run_binding_sha256(
                archive_record_id=str(archive_record_id),
                config_sha256=str(config_sha256),
                config_source=str(config_source),
                generation_id=str(generation_id),
                generated_at_utc=normalized_ts,
                market=str(market),
                source_run_id=str(source_run_id),
            ),
        },
        "market": str(market),
        "market_accounts": accounts_list,
        "symbol_authorizations": symbols_list,
    }
    signature = sign_scope_manifest_payload(body, key=signing_key)
    return {
        **body,
        "proof": {
            "scheme": "hmac-sha256",
            "key_id": str(key_id),
            "signature": signature,
        },
    }


def _validate_account_list(raw: Any, *, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID", f"{label} must be a non-empty list")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not is_valid_account_label(item):
            raise AnalysisExportError("SCOPE_MANIFEST_INVALID", f"{label} contains invalid account label")
        if item in seen:
            raise AnalysisExportError("SCOPE_MANIFEST_CONFLICT", f"{label} contains duplicate account label")
        seen.add(item)
        out.append(item)
    return tuple(out)


def _validate_alias_map(
    account_alias_map: Mapping[str, str],
    *,
    requested_alias: str,
) -> tuple[str, dict[str, str]]:
    if requested_alias not in ALLOWED_ACCOUNT_ALIASES:
        raise AnalysisExportError("INVALID_ACCOUNT_ALIAS", "requested account_alias is unsupported")
    if not isinstance(account_alias_map, Mapping) or not account_alias_map:
        raise AnalysisExportError("INVALID_ALIAS_MAP", "account_alias_map must be a non-empty mapping")
    normalized: dict[str, str] = {}
    reverse: dict[str, str] = {}
    for alias, real in account_alias_map.items():
        if alias not in ALLOWED_ACCOUNT_ALIASES:
            raise AnalysisExportError("INVALID_ALIAS_MAP", "account_alias_map contains unsupported alias key")
        if not is_valid_account_label(real):
            raise AnalysisExportError("INVALID_ALIAS_MAP", "account_alias_map contains invalid real account label")
        if real in reverse:
            raise AnalysisExportError("ALIAS_MAP_AMBIGUOUS", "multiple aliases map to the same real account")
        normalized[alias] = real
        reverse[real] = alias
    if requested_alias not in normalized:
        raise AnalysisExportError("UNKNOWN_ACCOUNT_ALIAS", "requested account_alias is not present in trusted alias map")
    return normalized[requested_alias], normalized


def _ensure_outside_formal_reports(manifest_path: Path, *, formal_reports_dir: Path) -> None:
    if manifest_path.is_symlink():
        raise AnalysisExportError("SYMLINK_REJECTED", "scope manifest must not be a symlink")
    # Also reject any symlinked parent up to root? Resolve and compare safely.
    resolved_manifest = manifest_path.resolve(strict=True)
    resolved_formal = formal_reports_dir.resolve()
    try:
        resolved_manifest.relative_to(resolved_formal)
    except ValueError:
        return
    raise AnalysisExportError(
        "SCOPE_MANIFEST_IN_FORMAL_REPORT_DIR",
        "scope manifest must reside outside the formal report directory",
    )


def verify_scope_manifest(
    *,
    manifest_path: str | Path,
    formal_reports_dir: Path,
    trust_store: ScopeManifestTrustStore,
    expected_source_run_id: str,
    expected_report_sha256: str,
    expected_evidence_sha256: str,
    expected_generated_at_utc: str,
    expected_config_source: str,
    requested_market: str,
    expected_market_symbols: Iterable[str],
    requested_account_alias: str,
    account_alias_map: Mapping[str, str],
    operator_authorized_accounts: Iterable[str],
    extra_known_accounts: Iterable[str] = (),
) -> VerifiedScopeAuthorization:
    """Verify Q1 same-generation scope-manifest in strict fail-closed order (§3.1)."""
    if manifest_path is None or not str(manifest_path).strip():
        raise AnalysisExportError("SCOPE_MANIFEST_MISSING", "scope manifest path is required")
    if not isinstance(trust_store, ScopeManifestTrustStore):
        raise AnalysisExportError("TRUST_STORE_REQUIRED", "a trusted ScopeManifestTrustStore is required")
    if requested_market not in ALLOWED_MARKETS:
        raise AnalysisExportError("INVALID_MARKET", "requested market must be HK or US")
    if expected_config_source not in ALLOWED_CONFIG_SOURCES:
        raise AnalysisExportError("INVALID_CONFIG_SOURCE", "report config_source is unsupported")

    path = Path(manifest_path).expanduser()
    if not path.exists():
        raise AnalysisExportError("SCOPE_MANIFEST_MISSING", "scope manifest file does not exist")
    _ensure_outside_formal_reports(path, formal_reports_dir=formal_reports_dir)

    raw_bytes = read_regular_file_bytes_nofollow(
        path,
        label="scope_manifest",
        max_bytes=MAX_SCOPE_MANIFEST_BYTES,
    )
    manifest_sha256 = sha256_bytes(raw_bytes)
    payload = load_strict_json_bytes(raw_bytes, label="scope_manifest")
    manifest = require_exact_keys(payload, required=_MANIFEST_KEYS, label="scope_manifest")

    if manifest["schema_version"] != SCOPE_MANIFEST_SCHEMA_VERSION:
        raise AnalysisExportError("SCOPE_MANIFEST_UNSUPPORTED_VERSION", "unsupported scope manifest schema_version")

    # 1. Verify issuer authority and cryptographic proof FIRST (§3.1 #2).
    issuer = manifest["issuer"]
    if not isinstance(issuer, str) or not issuer.strip() or issuer != issuer.strip():
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID_ISSUER", "issuer must be a trimmed non-empty string")
    if issuer not in trust_store.trusted_issuers:
        raise AnalysisExportError("SCOPE_MANIFEST_UNTRUSTED_ISSUER", "scope manifest issuer is not trusted")

    proof = require_exact_keys(manifest["proof"], required=_PROOF_KEYS, label="scope_manifest.proof")
    if proof["scheme"] != "hmac-sha256":
        raise AnalysisExportError("SCOPE_MANIFEST_UNSUPPORTED_PROOF", "unsupported scope manifest proof scheme")
    key_id = proof["key_id"]
    signature = proof["signature"]
    if not isinstance(key_id, str) or not key_id.strip() or key_id != key_id.strip():
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID_PROOF", "proof.key_id must be non-empty")
    if not is_sha256_hex(signature):
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID_PROOF", "proof.signature must be 64 lowercase hex chars")

    issuer_key_map = trust_store.issuer_keys.get(issuer)
    if not isinstance(issuer_key_map, Mapping) or key_id not in issuer_key_map:
        raise AnalysisExportError("SCOPE_MANIFEST_UNKNOWN_KEY", "proof.key_id is not authorized for issuer")

    body_without_proof = {k: v for k, v in manifest.items() if k != "proof"}
    expected_sig = sign_scope_manifest_payload(body_without_proof, key=issuer_key_map[key_id])
    if not hmac.compare_digest(signature, expected_sig):
        raise AnalysisExportError("SCOPE_MANIFEST_BAD_SIGNATURE", "scope manifest signature verification failed")

    # 2. Verify immutable config generation chain BEFORE artifact cross-checks (§3.1 #2).
    generation = require_exact_keys(
        manifest["config_generation"],
        required=_GENERATION_KEYS,
        label="scope_manifest.config_generation",
    )
    generation_id = generation["generation_id"]
    config_sha256 = generation["config_sha256"]
    archive_record_id = generation["archive_record_id"]
    run_binding_sha256 = generation["run_binding_sha256"]
    if not isinstance(generation_id, str) or not generation_id.strip() or generation_id != generation_id.strip():
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID_GENERATION", "config_generation.generation_id is required")
    if not is_sha256_hex(config_sha256):
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID_GENERATION", "config_generation.config_sha256 is invalid")
    if not isinstance(archive_record_id, str) or not archive_record_id.strip() or archive_record_id != archive_record_id.strip():
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID_GENERATION", "config_generation.archive_record_id is required")
    if not is_sha256_hex(run_binding_sha256):
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID_GENERATION", "config_generation.run_binding_sha256 is invalid")

    manifest_source_run_id = manifest["source_run_id"]
    if not is_valid_flat_run_id(manifest_source_run_id):
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID", "source_run_id is invalid")
    manifest_config_source = manifest["config_source"]
    if manifest_config_source not in ALLOWED_CONFIG_SOURCES:
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID", "config_source is unsupported")
    manifest_market = manifest["market"]
    if manifest_market not in ALLOWED_MARKETS:
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID", "market is unsupported")
    manifest_generated_at = parse_utc_timestamp(
        manifest["generated_at_utc"],
        field_name="scope_manifest.generated_at_utc",
    )
    manifest_generated_at_iso = format_utc_iso(manifest_generated_at)

    gen_record = trust_store.generation_records.get(generation_id)
    if not isinstance(gen_record, GenerationChainRecord):
        raise AnalysisExportError(
            "SCOPE_MANIFEST_GENERATION_CHAIN_BROKEN",
            "config generation record not found in trusted archive",
        )
    gen_record_ts = parse_utc_timestamp(gen_record.generated_at_utc, field_name="generation_record.generated_at_utc")
    if (
        gen_record.generation_id != generation_id
        or gen_record.issuer != issuer
        or gen_record.market != manifest_market
        or gen_record.config_source != manifest_config_source
        or gen_record.config_sha256 != config_sha256
        or gen_record.archive_record_id != archive_record_id
        or gen_record.source_run_id != manifest_source_run_id
        or gen_record_ts != manifest_generated_at
    ):
        raise AnalysisExportError(
            "SCOPE_MANIFEST_GENERATION_DRIFT",
            "scope manifest does not match trusted immutable config generation chain",
        )

    expected_binding = compute_run_binding_sha256(
        archive_record_id=archive_record_id,
        config_sha256=config_sha256,
        config_source=manifest_config_source,
        generation_id=generation_id,
        generated_at_utc=manifest_generated_at_iso,
        market=manifest_market,
        source_run_id=manifest_source_run_id,
    )
    if not hmac.compare_digest(run_binding_sha256, expected_binding):
        raise AnalysisExportError(
            "SCOPE_MANIFEST_BINDING_MISMATCH",
            "config generation run_binding_sha256 mismatch",
        )

    # Validate market accounts & per-symbol authorization table structure + optional archive pin.
    market_accounts_tuple = _validate_account_list(manifest["market_accounts"], label="scope_manifest.market_accounts")
    market_accounts_set = frozenset(market_accounts_tuple)
    if gen_record.market_accounts is not None:
        if frozenset(gen_record.market_accounts) != market_accounts_set:
            raise AnalysisExportError(
                "SCOPE_MANIFEST_CONFIG_DRIFT",
                "scope manifest market_accounts drifted from trusted config generation",
            )

    raw_symbol_auths = manifest["symbol_authorizations"]
    if not isinstance(raw_symbol_auths, list):
        raise AnalysisExportError("SCOPE_MANIFEST_INVALID", "symbol_authorizations must be a list")

    symbol_auth_map: dict[str, SymbolAuthorization] = {}
    for index, raw_item in enumerate(raw_symbol_auths):
        item = require_exact_keys(
            raw_item,
            required=_SYMBOL_AUTH_KEYS,
            label=f"scope_manifest.symbol_authorizations[{index}]",
        )
        raw_symbol = item["canonical_symbol"]
        if not isinstance(raw_symbol, str) or not raw_symbol.strip() or raw_symbol != raw_symbol.strip():
            raise AnalysisExportError("SCOPE_MANIFEST_INVALID", f"symbol_authorizations[{index}].canonical_symbol invalid")
        identity = resolve_symbol_identity(raw_symbol)
        if identity is None or identity.canonical != raw_symbol or identity.market != manifest_market:
            raise AnalysisExportError(
                "SCOPE_MANIFEST_INVALID_SYMBOL",
                f"symbol_authorizations[{index}] is not a canonical {manifest_market} ticker",
            )
        if raw_symbol in symbol_auth_map:
            raise AnalysisExportError("SCOPE_MANIFEST_CONFLICT", f"duplicate symbol authorization for {raw_symbol}")
        source = item["source"]
        if source not in {"explicit", "inherited_market"}:
            raise AnalysisExportError("SCOPE_MANIFEST_INVALID", f"unsupported symbol authorization source for {raw_symbol}")
        key_absent = item["accounts_key_absent_verified"]
        if type(key_absent) is not bool:
            raise AnalysisExportError("SCOPE_MANIFEST_INVALID", "accounts_key_absent_verified must be a bool")
        accounts_tuple = _validate_account_list(
            item["accounts"],
            label=f"scope_manifest.symbol_authorizations[{index}].accounts",
        )
        accounts_set = frozenset(accounts_tuple)
        if not accounts_set.issubset(market_accounts_set):
            raise AnalysisExportError(
                "SCOPE_MANIFEST_NON_MEMBER_ACCOUNT",
                f"symbol {raw_symbol} authorizes account outside market_accounts",
            )
        if source == "inherited_market":
            if key_absent is not True:
                raise AnalysisExportError(
                    "SCOPE_MANIFEST_INHERITANCE_UNPROVED",
                    f"inherited_market for {raw_symbol} requires accounts_key_absent_verified=true",
                )
            if accounts_set != market_accounts_set:
                raise AnalysisExportError(
                    "SCOPE_MANIFEST_INHERITANCE_MISMATCH",
                    f"inherited_market for {raw_symbol} must equal market_accounts",
                )
        else:
            if key_absent is not False:
                raise AnalysisExportError(
                    "SCOPE_MANIFEST_EXPLICIT_CONFLICT",
                    f"explicit authorization for {raw_symbol} cannot set accounts_key_absent_verified=true",
                )
        symbol_auth_map[raw_symbol] = SymbolAuthorization(
            canonical_symbol=raw_symbol,
            source=source,
            accounts=accounts_set,
            accounts_key_absent_verified=key_absent,
        )

    if gen_record.symbol_authorizations_sha256 is not None:
        actual_sym_digest = compute_symbol_authorizations_sha256(raw_symbol_auths)
        if not hmac.compare_digest(actual_sym_digest, gen_record.symbol_authorizations_sha256):
            raise AnalysisExportError(
                "SCOPE_MANIFEST_CONFIG_DRIFT",
                "scope manifest symbol_authorizations drifted from trusted config generation",
            )

    # 3. Cross-check against selected source run, dual artifact digests, timestamp, config_source, market, symbols.
    if manifest_source_run_id != expected_source_run_id:
        raise AnalysisExportError("SCOPE_MANIFEST_RUN_MISMATCH", "scope manifest source_run_id does not match selected run")
    if not is_sha256_hex(manifest["report_sha256"]) or not hmac.compare_digest(
        manifest["report_sha256"],
        expected_report_sha256,
    ):
        raise AnalysisExportError("SCOPE_MANIFEST_REPORT_SHA_MISMATCH", "scope manifest report_sha256 mismatch")
    if not is_sha256_hex(manifest["evidence_sha256"]) or not hmac.compare_digest(
        manifest["evidence_sha256"],
        expected_evidence_sha256,
    ):
        raise AnalysisExportError("SCOPE_MANIFEST_EVIDENCE_SHA_MISMATCH", "scope manifest evidence_sha256 mismatch")
    expected_generated_dt = parse_utc_timestamp(expected_generated_at_utc, field_name="report.generated_at_utc")
    if manifest_generated_at != expected_generated_dt:
        raise AnalysisExportError("SCOPE_MANIFEST_TIMESTAMP_MISMATCH", "scope manifest generated_at_utc mismatch")
    if manifest_config_source != expected_config_source:
        raise AnalysisExportError("SCOPE_MANIFEST_CONFIG_SOURCE_MISMATCH", "scope manifest config_source mismatch")
    if manifest_market != requested_market:
        raise AnalysisExportError("SCOPE_MANIFEST_MARKET_MISMATCH", "scope manifest market mismatch")

    expected_symbol_set = frozenset(expected_market_symbols)
    manifest_symbol_set = frozenset(symbol_auth_map.keys())
    if manifest_symbol_set != expected_symbol_set:
        raise AnalysisExportError(
            "SCOPE_MANIFEST_SYMBOL_SET_MISMATCH",
            "scope manifest symbols must exactly match the full market symbol set in report.json",
            details={
                "missing_count": len(expected_symbol_set - manifest_symbol_set),
                "extra_count": len(manifest_symbol_set - expected_symbol_set),
            },
        )

    # 4. Resolve alias uniquely, check market membership, and intersect with operator permissions.
    real_account, normalized_alias_map = _validate_alias_map(
        account_alias_map,
        requested_alias=requested_account_alias,
    )
    if real_account not in market_accounts_set:
        raise AnalysisExportError(
            "ACCOUNT_NOT_IN_MARKET",
            "resolved account is not a member of market_accounts",
        )

    operator_accounts = set(
        _coerce_account_iterable(
            operator_authorized_accounts,
            error_code="INVALID_OPERATOR_ACCOUNTS",
            label="operator_authorized_accounts",
            allow_empty=True,
        )
    )
    if not operator_accounts or real_account not in operator_accounts:
        raise AnalysisExportError(
            "OPERATOR_ACCOUNT_UNAUTHORIZED",
            "operator is not authorized to export the resolved account",
        )

    extra_known = set(
        _coerce_account_iterable(
            extra_known_accounts,
            error_code="INVALID_KNOWN_ACCOUNTS",
            label="extra_known_accounts",
            allow_empty=True,
        )
    )

    authorized_symbols = tuple(
        sorted(sym for sym, auth in symbol_auth_map.items() if real_account in auth.accounts)
    )
    if not authorized_symbols:
        raise AnalysisExportError(
            "AUTHORIZED_SYMBOL_SET_EMPTY",
            "resolved account has no authorized symbols in this market",
        )

    all_known_accounts = market_accounts_set | frozenset(normalized_alias_map.values()) | frozenset(extra_known)
    known_other_accounts = frozenset(acc for acc in all_known_accounts if acc != real_account)

    return VerifiedScopeAuthorization(
        manifest_sha256=manifest_sha256,
        issuer=issuer,
        source_run_id=expected_source_run_id,
        config_source=expected_config_source,
        config_generation_id=generation_id,
        config_sha256=config_sha256,
        market=requested_market,
        account_alias=requested_account_alias,
        real_account=real_account,
        market_accounts=market_accounts_set,
        known_other_accounts=known_other_accounts,
        authorized_symbols=authorized_symbols,
        symbol_authorizations=symbol_auth_map,
    )


__all__ = [
    "GenerationChainRecord",
    "MAX_SCOPE_MANIFEST_BYTES",
    "ScopeManifestTrustStore",
    "SymbolAuthorization",
    "VerifiedScopeAuthorization",
    "compute_run_binding_sha256",
    "compute_symbol_authorizations_sha256",
    "issue_scope_manifest",
    "sign_scope_manifest_payload",
    "verify_scope_manifest",
]
