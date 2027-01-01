from __future__ import annotations

from domain.domain.trade_contract_identity import require_option_multiplier
from src.infrastructure.io_utils import utc_now

"""Multiplier cache and resolver.

Why:
- Contract multiplier (shares per contract) is largely static for an underlier.
- HK options may have multiplier != 100.
- Fetching option chain just to discover multiplier is wasteful and triggers OpenD rate limits.

Cache file (JSON):
{
  "0700.HK": {"multiplier": 500, "as_of_utc": "2026-03-27T05:50:00+00:00", "source": "opend"}
}

This module provides:
- cache read/write helpers
- unified multiplier resolution
- optional OpenD refresh when cache is missing
"""

import argparse
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except Exception:  # pragma: no cover - non-Unix fallback
    fcntl = None  # type: ignore[assignment]

from domain.domain.symbol_identity import canonical_symbol_aliases, resolve_underlier_alias
from domain.domain.decision_state_fingerprint import canonical_sha256
from src.application.opend_fetch_config import filter_opend_fetch_kwargs
from src.application.write_contract import attach_write_contract
from src.application.runtime_paths import resolve_runtime_root
from src.application.symbol_aliases import symbol_aliases_from_config


def default_cache_path(repo_base: Path) -> Path:
    return (repo_base / "output_shared" / "state" / "multiplier_cache.json").resolve()


def resolve_cache_path(
    *,
    repo_base: Path,
    runtime_root: str | Path | None = None,
    config_path: str | Path | None = None,
) -> Path:
    if runtime_root is not None and str(runtime_root).strip():
        return default_cache_path(Path(runtime_root).expanduser())

    if config_path is not None and str(config_path).strip():
        path = Path(config_path).expanduser()
        if path.is_absolute():
            return default_cache_path(path.parent)

    runtime = resolve_runtime_root(repo_root=repo_base)
    if runtime.source != "repo_default":
        return default_cache_path(runtime.runtime_root)
    return default_cache_path(repo_base)


def load_cache(path: Path) -> dict[str, Any]:
    try:
        if path.exists() and path.stat().st_size > 0:
            obj = json.loads(path.read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) else {}
    except Exception:
        pass
    return {}


def _cache_lock_path(path: Path) -> Path:
    return Path(path).with_suffix(Path(path).suffix + ".lock")


def _write_cache_unlocked(path: Path, cache: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def save_cache(path: Path, cache: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _cache_lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_fp:
        if fcntl is not None:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        try:
            _write_cache_unlocked(path, cache)
        finally:
            if fcntl is not None:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)


def merge_cache_updates(path: Path, updates: dict[str, Any]) -> dict[str, Any]:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _cache_lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_fp:
        if fcntl is not None:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX)
        try:
            cache = load_cache(path)
            cache.update({k: v for k, v in dict(updates or {}).items() if k})
            _write_cache_unlocked(path, cache)
            return cache
        finally:
            if fcntl is not None:
                fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)


def normalize_symbol(symbol: str, *, symbol_aliases: dict[str, str] | None = None) -> str:
    return resolve_underlier_alias(str(symbol or ""), symbol_aliases=symbol_aliases)


def _symbol_aliases(symbol: str, *, symbol_aliases: dict[str, str] | None = None) -> list[str]:
    aliases = canonical_symbol_aliases(symbol, symbol_aliases=symbol_aliases)
    if aliases:
        return aliases
    sym = normalize_symbol(symbol, symbol_aliases=symbol_aliases)
    return [sym] if sym else []


def get_cached_multiplier(cache: dict[str, Any], symbol: str) -> int | None:
    for sym in _symbol_aliases(symbol):
        try:
            v = cache.get(sym)
            if not isinstance(v, dict):
                continue
            m = require_option_multiplier(v.get("multiplier"))
            if m > 0:
                return m
        except Exception:
            continue
    return None


@dataclass
class RefreshResult:
    symbol: str
    ok: bool
    multiplier: int | None = None
    error: str | None = None
    source_receipt_sha256: str | None = None


def get_cached_multiplier_source(cache: dict[str, Any], symbol: str) -> str | None:
    for sym in _symbol_aliases(symbol):
        item = cache.get(sym)
        if not isinstance(item, dict):
            continue
        try:
            if _positive_int(item.get("multiplier")) is not None:
                return str(item.get("source") or "cache")
        except Exception:
            continue
    return None


def _positive_int(value: Any) -> int | None:
    try:
        return require_option_multiplier(value)
    except ValueError:
        return None


def resolve_multiplier_with_source_and_diagnostics(
    *,
    repo_base: Path,
    symbol: str | None,
    multiplier: int | float | None = None,
    runtime_root: str | Path | None = None,
    config_path: str | Path | None = None,
    allow_opend_refresh: bool = False,
    host: str = "127.0.0.1",
    port: int = 11111,
    limit_expirations: int = 1,
    opend_fetch_config: dict[str, float | int] | None = None,
    config: dict[str, Any] | None = None,
) -> tuple[int | None, str | None, dict[str, Any]]:
    symbol_aliases = symbol_aliases_from_config(config)
    sym = normalize_symbol(str(symbol or ""), symbol_aliases=symbol_aliases)
    diagnostics: dict[str, Any] = {
        "canonical_symbol": sym,
        "selected_source": None,
        "attempted_sources": [],
    }

    explicit = _positive_int(multiplier)
    if explicit is not None:
        diagnostics["selected_source"] = "payload"
        diagnostics["attempted_sources"].append({"source": "payload", "status": "resolved", "value": explicit})
        return explicit, "payload", diagnostics
    diagnostics["attempted_sources"].append(
        {
            "source": "payload",
            "status": "missing" if multiplier is None else "invalid",
        }
    )

    if multiplier is not None:
        diagnostics["message"] = "source multiplier must be a positive integer"
        return None, None, diagnostics

    if not sym:
        diagnostics["attempted_sources"].append({"source": "contract_metadata", "status": "skipped_no_symbol"})
        diagnostics["message"] = "missing symbol; multiplier could not be resolved"
        return None, None, diagnostics

    cache_path = resolve_cache_path(repo_base=repo_base, runtime_root=runtime_root, config_path=config_path)
    diagnostics["cache_path"] = str(cache_path)
    cache = load_cache(cache_path)
    cached = get_cached_multiplier(cache, sym)
    if cached:
        source = get_cached_multiplier_source(cache, sym) or "cache"
        cache_entry = next(
            (
                cache.get(alias)
                for alias in _symbol_aliases(sym)
                if isinstance(cache.get(alias), dict)
                and _positive_int(cache.get(alias, {}).get("multiplier"))
                == int(cached)
            ),
            {},
        )
        evidence = cache_entry.get("multiplier_evidence")
        evidence_hash = cache_entry.get("multiplier_evidence_hash")
        if isinstance(evidence, dict):
            diagnostics["multiplier_evidence"] = dict(evidence)
        if evidence_hash not in (None, ""):
            diagnostics["multiplier_evidence_hash"] = str(evidence_hash)
        diagnostics["selected_source"] = source
        diagnostics["attempted_sources"].append({"source": "cache", "status": "resolved", "value": int(cached)})
        receipt_hash = str((evidence or {}).get("source_receipt_sha256") or "") if isinstance(evidence, dict) else ""
        verified = (
            source in {"cache", "opend"}
            and isinstance(evidence, dict)
            and evidence.get("schema_version") == "contract_multiplier_evidence.v1"
            and evidence.get("source") == source
            and evidence.get("canonical_symbol") == sym
            and evidence.get("multiplier") == cached
            and evidence_hash == canonical_sha256(evidence)
            and len(receipt_hash) == 64
            and all(c in "0123456789abcdef" for c in receipt_hash)
        )
        if not allow_opend_refresh or verified:
            return int(cached), source, diagnostics
        diagnostics["attempted_sources"][-1]["status"] = "unproven"
    else:
        diagnostics["attempted_sources"].append({"source": "cache", "status": "miss"})

    if allow_opend_refresh:
        refreshed = refresh_via_opend(
            repo_base=repo_base,
            symbol=sym,
            host=host,
            port=port,
            limit_expirations=limit_expirations,
            opend_fetch_config=opend_fetch_config,
        )
        receipt_hash = str(getattr(refreshed, "source_receipt_sha256", None) or "").strip().lower()
        receipt_available = len(receipt_hash) == 64 and all(c in "0123456789abcdef" for c in receipt_hash)
        refreshed_multiplier = _positive_int(refreshed.multiplier)
        if refreshed.ok and refreshed_multiplier is not None and (not cached or receipt_available):
            update = store_multiplier(
                {},
                sym,
                refreshed_multiplier,
                source="opend",
                source_receipt_sha256=getattr(
                    refreshed,
                    "source_receipt_sha256",
                    None,
                ),
            )
            merge_cache_updates(cache_path, update)
            entry = update[sym]
            if isinstance(entry.get("multiplier_evidence"), dict):
                diagnostics["multiplier_evidence"] = dict(
                    entry["multiplier_evidence"]
                )
            if entry.get("multiplier_evidence_hash"):
                diagnostics["multiplier_evidence_hash"] = str(
                    entry["multiplier_evidence_hash"]
                )
            diagnostics["selected_source"] = "opend"
            diagnostics["attempted_sources"].append({"source": "opend", "status": "resolved", "value": refreshed_multiplier})
            return refreshed_multiplier, "opend", diagnostics
        diagnostics["attempted_sources"].append(
            {
                "source": "opend",
                "status": "invalid" if refreshed.ok and refreshed_multiplier is None else ("miss" if not refreshed.error else "error"),
                "error": refreshed.error or ("multiplier_receipt_unavailable" if cached and not receipt_available else None),
            }
        )
    else:
        diagnostics["attempted_sources"].append({"source": "opend", "status": "skipped"})

    if cached:
        diagnostics["message"] = "OpenD multiplier evidence unavailable; retained unproven cache"
        return int(cached), source, diagnostics
    diagnostics["message"] = f"recognized {sym} but multiplier could not be resolved"
    return None, None, diagnostics


def refresh_via_opend(
    *,
    repo_base: Path,
    symbol: str,
    host: str = "127.0.0.1",
    port: int = 11111,
    limit_expirations: int = 1,
    opend_fetch_config: dict[str, float | int] | None = None,
) -> RefreshResult:
    """Refresh multiplier by calling OpenD once for this underlier.

    We call the request-based OpenD fetcher directly to avoid writing output files.
    """
    sym = normalize_symbol(symbol)
    try:
        # Local import to avoid futu dependency for non-refresh paths.
        # Ensure repo root is on sys.path when running this module directly.
        import sys
        if str(repo_base) not in sys.path:
            sys.path.insert(0, str(repo_base))

        from src.application.provider_admission import resolve_option_chain_port
        from src.ports.market_quote import MarketQuoteRoute
        from src.ports.option_chain import SymbolOptionChainRequest

        chain_port = resolve_option_chain_port()
        route = MarketQuoteRoute(
            provider=chain_port.provider_name,
            source=chain_port.provider_name,
            status="ok",
            opaque_binding={"host": str(host), "port": int(port)},
        )
        payload = chain_port.fetch_symbol_chain(
            SymbolOptionChainRequest(
                symbol=sym,
                market_data_provider=chain_port.provider_name,
                route=route,
                payload={
                    "limit_expirations": int(limit_expirations),
                    "spot_override": None,
                    "base_dir": Path(repo_base),
                    **filter_opend_fetch_kwargs(opend_fetch_config),
                },
            )
        )
        rows = payload.get("rows") or []
        m = None
        for r in rows:
            try:
                mv = r.get("multiplier")
                if mv is None:
                    continue
                m0 = _positive_int(mv)
                if m0 is not None:
                    m = m0
                    break
            except Exception:
                continue
        if not m:
            return RefreshResult(symbol=sym, ok=False, multiplier=None, error="multiplier_not_found")
        return RefreshResult(
            symbol=sym,
            ok=True,
            multiplier=int(m),
            source_receipt_sha256=canonical_sha256(payload),
        )
    except Exception as e:
        return RefreshResult(symbol=sym, ok=False, multiplier=None, error=f"{type(e).__name__}: {e}")


def store_multiplier(
    cache: dict[str, Any],
    symbol: str,
    multiplier: int,
    *,
    source: str = "opend",
    source_receipt_sha256: str | None = None,
) -> dict[str, Any]:
    multiplier = require_option_multiplier(multiplier)
    canonical_symbol = normalize_symbol(symbol)
    entry = {
        "multiplier": int(multiplier),
        "as_of_utc": utc_now(),
        "source": str(source),
    }
    receipt_hash = str(source_receipt_sha256 or "").strip().lower()
    if len(receipt_hash) == 64 and all(
        value in "0123456789abcdef" for value in receipt_hash
    ):
        evidence = {
            "schema_version": "contract_multiplier_evidence.v1",
            "source": str(source).strip().lower(),
            "canonical_symbol": canonical_symbol,
            "multiplier": int(multiplier),
            "source_receipt_sha256": receipt_hash,
        }
        entry["multiplier_evidence"] = evidence
        entry["multiplier_evidence_hash"] = canonical_sha256(evidence)
    cache[canonical_symbol] = entry
    return cache


def seed_multiplier_cache(
    *,
    repo_base: Path,
    symbol: str,
    multiplier: int,
    source: str = "manual_seed",
    runtime_root: str | Path | None = None,
    config_path: str | Path | None = None,
    cache_path: str | Path | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    path = Path(cache_path).expanduser().resolve() if cache_path else resolve_cache_path(
        repo_base=repo_base,
        runtime_root=runtime_root,
        config_path=config_path,
    )
    sym = normalize_symbol(symbol)
    value = _positive_int(multiplier)
    if not sym or value is None:
        return {
            "ok": False,
            "status": "invalid_input",
            "changed": False,
            "symbol": sym or symbol,
            "multiplier": multiplier,
            "cache_path": str(path),
        }
    update = store_multiplier({}, sym, value, source=source)
    if not confirm:
        return attach_write_contract(
            {
                "ok": True,
                "status": "dry_run",
                "changed": False,
                "symbol": sym,
                "multiplier": value,
                "source": source,
                "cache_path": str(path),
                "planned_update": update[sym],
            },
            dry_run=True,
            write_applied=False,
            rollback_hint=None,
        )
    cache = merge_cache_updates(path, update)
    return attach_write_contract(
        {
            "ok": True,
            "status": "seeded",
            "changed": True,
            "symbol": sym,
            "multiplier": value,
            "source": source,
            "cache_path": str(path),
            "entry": cache.get(sym),
        },
        dry_run=False,
        write_applied=True,
        rollback_hint=f"remove or edit {sym} in {path}",
    )


def resolve_multiplier_with_source(
    *,
    repo_base: Path,
    symbol: str | None,
    multiplier: int | float | None = None,
    runtime_root: str | Path | None = None,
    config_path: str | Path | None = None,
    allow_opend_refresh: bool = False,
    host: str = "127.0.0.1",
    port: int = 11111,
    limit_expirations: int = 1,
    opend_fetch_config: dict[str, float | int] | None = None,
) -> tuple[int | None, str | None]:
    value, source, _diagnostics = resolve_multiplier_with_source_and_diagnostics(
        repo_base=repo_base,
        symbol=symbol,
        multiplier=multiplier,
        runtime_root=runtime_root,
        config_path=config_path,
        allow_opend_refresh=allow_opend_refresh,
        host=host,
        port=port,
        limit_expirations=limit_expirations,
        opend_fetch_config=opend_fetch_config,
    )
    return value, source


def resolve_multiplier(
    *,
    repo_base: Path,
    symbol: str | None,
    multiplier: int | float | None = None,
    runtime_root: str | Path | None = None,
    config_path: str | Path | None = None,
    allow_opend_refresh: bool = False,
    host: str = "127.0.0.1",
    port: int = 11111,
    limit_expirations: int = 1,
    opend_fetch_config: dict[str, float | int] | None = None,
) -> int | None:
    value, _source = resolve_multiplier_with_source(
        repo_base=repo_base,
        symbol=symbol,
        multiplier=multiplier,
        runtime_root=runtime_root,
        config_path=config_path,
        allow_opend_refresh=allow_opend_refresh,
        host=host,
        port=port,
        limit_expirations=limit_expirations,
        opend_fetch_config=opend_fetch_config,
    )
    return value


def cmd_list(cache_path: Path):
    cache = load_cache(cache_path)
    keys = sorted(cache.keys())
    print(json.dumps({k: cache[k] for k in keys}, ensure_ascii=False, indent=2))


def cmd_get(cache_path: Path, symbol: str):
    cache = load_cache(cache_path)
    sym = normalize_symbol(symbol)
    v = cache.get(sym)
    print(json.dumps({sym: v}, ensure_ascii=False, indent=2))


def cmd_refresh(cache_path: Path, symbols: list[str], *, host: str, port: int, limit_expirations: int, force: bool):
    cache = load_cache(cache_path)
    updated = 0
    results: list[RefreshResult] = []
    # Cached hits are display-only; persist only rows refreshed by this call.
    updates: dict[str, Any] = {}

    for s in symbols:
        sym = normalize_symbol(s)
        if not sym:
            continue
        if (not force) and get_cached_multiplier(cache, sym):
            results.append(RefreshResult(symbol=sym, ok=True, multiplier=get_cached_multiplier(cache, sym), error="cached"))
            continue

        r = refresh_via_opend(repo_base=Path(__file__).resolve().parents[2], symbol=sym, host=host, port=port, limit_expirations=limit_expirations)
        results.append(r)
        if r.ok and r.multiplier:
            store_multiplier(
                cache,
                sym,
                r.multiplier,
                source="opend",
                source_receipt_sha256=r.source_receipt_sha256,
            )
            updates[sym] = cache[sym]
            updated += 1

    if updated:
        merge_cache_updates(cache_path, updates)

    # summary JSON (machine-friendly)
    out = {
        "cache_path": str(cache_path),
        "updated": updated,
        "results": [r.__dict__ for r in results],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


def main():
    ap = argparse.ArgumentParser(description="Multiplier cache and resolver (output_shared/state/multiplier_cache.json)")
    ap.add_argument("--cache", default=None, help="Cache file path (default: <repo>/output_shared/state/multiplier_cache.json)")

    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list")

    p_get = sub.add_parser("get")
    p_get.add_argument("symbol")

    p_ref = sub.add_parser("refresh")
    p_ref.add_argument("--symbols", nargs="+", required=True)
    p_ref.add_argument("--host", default="127.0.0.1")
    p_ref.add_argument("--port", type=int, default=11111)
    p_ref.add_argument("--limit-expirations", type=int, default=1)
    p_ref.add_argument("--force", action="store_true")

    args = ap.parse_args()

    repo_base = Path(__file__).resolve().parents[2]
    cache_path = Path(args.cache).expanduser().resolve() if args.cache else default_cache_path(repo_base)

    if args.cmd == "list":
        cmd_list(cache_path)
        return
    if args.cmd == "get":
        cmd_get(cache_path, args.symbol)
        return
    if args.cmd == "refresh":
        cmd_refresh(cache_path, args.symbols, host=args.host, port=args.port, limit_expirations=args.limit_expirations, force=bool(args.force))
        return


if __name__ == "__main__":
    main()
