from __future__ import annotations

import json
import pytest
import sys
from pathlib import Path
from types import ModuleType

from src.application.multiplier_cache import (
    RefreshResult,
    cmd_refresh,
    get_cached_multiplier,
    load_cache,
    merge_cache_updates,
    normalize_symbol,
    refresh_via_opend,
    resolve_cache_path,
    resolve_multiplier,
    resolve_multiplier_with_source_and_diagnostics,
    resolve_multiplier_with_source,
    save_cache,
    seed_multiplier_cache,
)


def _entry(symbol: str, multiplier: int, source: str) -> dict:
    return {symbol: {"multiplier": multiplier, "source": source}}


def test_normalize_hk_symbol_to_four_digit_suffix() -> None:
    assert normalize_symbol("00700.HK") == "0700.HK"
    assert normalize_symbol("700.HK") == "0700.HK"
    assert normalize_symbol("NVDA") == "NVDA"
    assert normalize_symbol("POP") == "9992.HK"


def test_resolve_multiplier_returns_none_when_cache_missing_and_refresh_disabled(tmp_path: Path) -> None:
    assert resolve_multiplier(
        repo_base=tmp_path,
        symbol="0700.HK",
        allow_opend_refresh=False,
    ) is None


def test_resolve_multiplier_uses_cached_value(tmp_path: Path) -> None:
    cache = _entry("0700.HK", 500, "test")
    cache_path = tmp_path / "output_shared" / "state" / "multiplier_cache.json"
    save_cache(cache_path, cache)

    assert get_cached_multiplier(cache, "00700.HK") == 500
    assert resolve_multiplier(
        repo_base=tmp_path,
        symbol="00700.HK",
        allow_opend_refresh=False,
    ) == 500
    assert resolve_multiplier_with_source(
        repo_base=tmp_path,
        symbol="00700.HK",
        allow_opend_refresh=False,
    ) == (500, "test")


def test_resolve_multiplier_uses_runtime_cache_from_config_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    runtime = tmp_path / "runtime"
    repo.mkdir()
    runtime.mkdir()
    cache_path = runtime / "output_shared" / "state" / "multiplier_cache.json"
    save_cache(cache_path, {"0883.HK": {"multiplier": 1000, "source": "runtime_seed"}})

    value, source, diagnostics = resolve_multiplier_with_source_and_diagnostics(
        repo_base=repo,
        config_path=runtime / "config.hk.json",
        symbol="中海油",
        allow_opend_refresh=False,
    )

    assert value == 1000
    assert source == "runtime_seed"
    assert diagnostics["cache_path"] == str(cache_path.resolve())
    assert resolve_cache_path(repo_base=repo, config_path=runtime / "config.hk.json") == cache_path.resolve()


def test_resolve_multiplier_ignores_retired_config_fallback(tmp_path: Path) -> None:
    (tmp_path / "config.hk.json").write_text(
        json.dumps(
            {
                "intake": {
                    "default_multiplier_hk": 1000,
                }
            }
        ),
        encoding="utf-8",
    )

    value, source, diagnostics = resolve_multiplier_with_source_and_diagnostics(
        repo_base=tmp_path,
        symbol="9992.HK",
        config={"intake": {"multiplier_by_symbol": {"9992.HK": 1000}}},
        allow_opend_refresh=False,
    )

    assert value is None
    assert source is None
    assert diagnostics["selected_source"] is None
    assert diagnostics["cache_path"] == str(tmp_path / "output_shared" / "state" / "multiplier_cache.json")
    assert diagnostics["message"] == "recognized 9992.HK but multiplier could not be resolved"
    assert [item["source"] for item in diagnostics["attempted_sources"]] == ["payload", "cache", "opend"]
    assert not any(str(item["source"]).startswith("config") for item in diagnostics["attempted_sources"])


def test_resolve_multiplier_refreshes_opend_and_writes_cache(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "src.application.multiplier_cache.refresh_via_opend",
        lambda **_kwargs: type(
            "Result",
            (),
            {
                "ok": True,
                "multiplier": 1000,
                "error": None,
                "source_receipt_sha256": "a" * 64,
            },
        )(),
    )

    value, source, diagnostics = resolve_multiplier_with_source_and_diagnostics(
        repo_base=tmp_path,
        symbol="9992.HK",
        allow_opend_refresh=True,
    )

    assert value == 1000
    assert source == "opend"
    assert diagnostics["selected_source"] == "opend"
    cache = load_cache(tmp_path / "output_shared" / "state" / "multiplier_cache.json")
    assert cache["9992.HK"]["multiplier"] == 1000
    assert cache["9992.HK"]["source"] == "opend"
    assert diagnostics["multiplier_evidence_hash"]
    assert cache["9992.HK"]["multiplier_evidence"]["source_receipt_sha256"] == "a" * 64


def test_cmd_refresh_persists_opend_receipt(monkeypatch, tmp_path: Path) -> None:
    cache_path = tmp_path / "multiplier_cache.json"
    monkeypatch.setattr(
        "src.application.multiplier_cache.refresh_via_opend",
        lambda **_kwargs: RefreshResult(
            symbol="0700.HK",
            ok=True,
            multiplier=500,
            source_receipt_sha256="b" * 64,
        ),
    )

    cmd_refresh(
        cache_path,
        ["0700.HK"],
        host="127.0.0.1",
        port=11111,
        limit_expirations=1,
        force=True,
    )

    assert load_cache(cache_path)["0700.HK"]["multiplier_evidence"][
        "source_receipt_sha256"
    ] == "b" * 64


def _refresh_cli(monkeypatch, capsys, cache_path, symbols, *, force=False):
    from src.application.multiplier_cache import main

    argv = ["multiplier-cache", "--cache", str(cache_path), "refresh", "--symbols", *symbols,
            "--host", "isolated.invalid", "--port", "12346", "--limit-expirations", "2"]
    if force:
        argv.append("--force")
    monkeypatch.setattr(sys, "argv", argv)
    main()
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("writer", ["opend", "seed"])
@pytest.mark.parametrize("cached_first", [True, False], ids=["cached-first", "missing-first"])
@pytest.mark.parametrize("refresh_ok", [True, False], ids=["refresh-success", "refresh-failure"])
def test_refresh_cli_skipped_cache_never_overwrites_independent_writer(
    monkeypatch, tmp_path, capsys, writer, cached_first, refresh_ok,
):
    from copy import deepcopy
    import subprocess
    from domain.domain.decision_state_fingerprint import canonical_sha256
    from src.adapters.futu import symbol_fetching as opend_symbol_fetching
    from src.application import multiplier_cache as cache_owner

    cache_path = resolve_cache_path(repo_base=tmp_path)
    initial = cache_owner.store_multiplier({}, "0700.HK", 100, source_receipt_sha256="a" * 64)
    initial["0700.HK"]["as_of_utc"] = "2026-01-01T00:00:00+00:00"
    cache_owner.store_multiplier(initial, "0005.HK", 400, source_receipt_sha256="d" * 64)
    save_cache(cache_path, initial)
    calls, writes, concurrent_rows = [], [], []
    payload = {"rows": [{"multiplier": 100}], "source": "synthetic-opend"}
    merge = cache_owner.merge_cache_updates

    def record_merge(path, updates):
        writes.append(deepcopy(updates))
        return merge(path, updates)

    def fetch(request):
        calls.append(request)
        process = subprocess.run(
            [sys.executable, "-c", """
import json, sys
from pathlib import Path
from src.application.multiplier_cache import (
    load_cache, merge_cache_updates, seed_multiplier_cache, store_multiplier,
)
path = Path(sys.argv[1])
if sys.argv[2] == "opend":
    merge_cache_updates(path, store_multiplier({}, "0700.HK", 500, source_receipt_sha256="b" * 64))
else:
    result = seed_multiplier_cache(repo_base=path.parent, cache_path=path,
        symbol="0700.HK", multiplier=500, source="operator_seed_new", confirm=True)
    assert result["ok"] and result["changed"]
print(json.dumps(load_cache(path)["0700.HK"]))
""", str(cache_path), writer],
            check=True, capture_output=True, text=True, timeout=15,
        )
        concurrent_rows.append(json.loads(process.stdout))
        if not refresh_ok:
            raise RuntimeError("synthetic quote unavailable")
        return payload

    monkeypatch.setattr(cache_owner, "merge_cache_updates", record_merge)
    monkeypatch.setattr(opend_symbol_fetching, "fetch_symbol_request", fetch)
    symbols = ["00700.HK", "3690.HK"] if cached_first else ["3690.HK", "00700.HK"]
    output = _refresh_cli(monkeypatch, capsys, cache_path, symbols)
    persisted = load_cache(cache_path)
    assert len(concurrent_rows) == 1
    assert persisted["0700.HK"] == concurrent_rows[0]
    assert persisted["0005.HK"] == initial["0005.HK"]
    assert len(calls) == 1
    assert (calls[0].symbol, calls[0].host, calls[0].port, calls[0].limit_expirations) == (
        "3690.HK", "isolated.invalid", 12346, 2,
    )
    assert output["updated"] == int(refresh_ok)
    assert [row["symbol"] for row in output["results"]] == [normalize_symbol(symbol) for symbol in symbols]
    cached = next(row for row in output["results"] if row["symbol"] == "0700.HK")
    assert (cached["ok"], cached["multiplier"], cached["error"]) == (True, 100, "cached")
    if refresh_ok:
        assert writes == [{"3690.HK": persisted["3690.HK"]}]
        assert persisted["3690.HK"]["multiplier_evidence"]["source_receipt_sha256"] == canonical_sha256(payload)
    else:
        assert writes == []
        assert "3690.HK" not in persisted
        failed = next(row for row in output["results"] if row["symbol"] == "3690.HK")
        assert not failed["ok"] and "synthetic quote unavailable" in failed["error"]
    value, source, diagnostics = resolve_multiplier_with_source_and_diagnostics(
        repo_base=tmp_path, symbol="00700.HK", allow_opend_refresh=False,
    )
    assert (value, source) == (500, "opend" if writer == "opend" else "operator_seed_new")
    assert diagnostics.get("multiplier_evidence") == concurrent_rows[0].get("multiplier_evidence")
    assert diagnostics.get("multiplier_evidence_hash") == concurrent_rows[0].get("multiplier_evidence_hash")


@pytest.mark.parametrize("repeat_cached_alias", [False, True], ids=["distinct", "repeated-alias"])
def test_refresh_cli_force_fetches_every_requested_item(monkeypatch, tmp_path, capsys, repeat_cached_alias):
    from domain.domain.decision_state_fingerprint import canonical_sha256
    from src.adapters.futu import symbol_fetching as opend_symbol_fetching
    from src.application import multiplier_cache as cache_owner

    cache_path = resolve_cache_path(repo_base=tmp_path)
    save_cache(cache_path, cache_owner.store_multiplier({}, "0700.HK", 100, source_receipt_sha256="a" * 64))
    calls, payloads = [], {}

    def fetch(request):
        calls.append(request.symbol)
        payload = {"rows": [{"multiplier": 500 if request.symbol == "0700.HK" else 100}], "sample": len(calls)}
        payloads[request.symbol] = payload
        return payload

    monkeypatch.setattr(opend_symbol_fetching, "fetch_symbol_request", fetch)
    symbols = ["00700.HK", "0700.HK", "3690.HK"] if repeat_cached_alias else ["00700.HK", "3690.HK"]
    output = _refresh_cli(monkeypatch, capsys, cache_path, symbols, force=True)
    assert calls == [normalize_symbol(symbol) for symbol in symbols]
    assert output["updated"] == len(symbols)
    assert all(row["ok"] and row["error"] != "cached" for row in output["results"])
    persisted = load_cache(cache_path)
    assert set(persisted) == {"0700.HK", "3690.HK"}
    for symbol, payload in payloads.items():
        assert persisted[symbol]["multiplier"] == payload["rows"][0]["multiplier"]
        assert persisted[symbol]["multiplier_evidence"]["source_receipt_sha256"] == canonical_sha256(payload)


def test_refresh_cli_only_cached_items_preserve_file_bytes(monkeypatch, tmp_path, capsys):
    from src.adapters.futu import symbol_fetching as opend_symbol_fetching
    from src.application import multiplier_cache as cache_owner

    cache_path = resolve_cache_path(repo_base=tmp_path)
    save_cache(cache_path, cache_owner.store_multiplier({}, "0700.HK", 100, source_receipt_sha256="a" * 64))
    before = cache_path.read_bytes()
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("cached-only refresh must not fetch or write")

    monkeypatch.setattr(opend_symbol_fetching, "fetch_symbol_request", forbidden)
    monkeypatch.setattr(cache_owner, "merge_cache_updates", forbidden)
    output = _refresh_cli(monkeypatch, capsys, cache_path, ["0700.HK", "00700.HK"])
    assert calls == []
    assert output["updated"] == 0
    assert all(row["ok"] and row["error"] == "cached" for row in output["results"])
    assert cache_path.read_bytes() == before


def test_merge_cache_updates_preserves_existing_entries(tmp_path: Path) -> None:
    cache_path = tmp_path / "output_shared" / "state" / "multiplier_cache.json"
    save_cache(cache_path, _entry("0700.HK", 500, "existing"))

    merge_cache_updates(cache_path, _entry("3690.HK", 500, "opend"))

    cache = load_cache(cache_path)
    assert cache["0700.HK"]["source"] == "existing"
    assert cache["3690.HK"]["source"] == "opend"
    assert cache_path.with_suffix(".json.lock").exists()


def test_seed_multiplier_cache_is_dry_run_until_confirmed(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    repo = tmp_path / "repo"
    repo.mkdir()

    dry = seed_multiplier_cache(repo_base=repo, runtime_root=runtime, symbol="0883.HK", multiplier=1000)
    cache_path = runtime / "output_shared" / "state" / "multiplier_cache.json"
    assert dry["status"] == "dry_run"
    assert dry["cache_path"] == str(cache_path.resolve())
    assert not cache_path.exists()

    out = seed_multiplier_cache(repo_base=repo, runtime_root=runtime, symbol="0883.HK", multiplier=1000, confirm=True)

    assert out["status"] == "seeded"
    assert load_cache(cache_path)["0883.HK"]["multiplier"] == 1000


def test_refresh_via_opend_forwards_opend_fetch_config(monkeypatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}
    fake_module = ModuleType("src.adapters.futu.symbol_fetching")

    class _FetchSymbolRequest:
        def __init__(self, **kwargs):  # type: ignore[no-untyped-def]
            self.__dict__.update(kwargs)

    def _fake_fetch_symbol_request(request):  # type: ignore[no-untyped-def]
        captured["symbol"] = request.symbol
        captured.update(request.__dict__)
        return {"rows": [{"multiplier": 500}]}

    fake_module.FetchSymbolRequest = _FetchSymbolRequest  # type: ignore[attr-defined]
    fake_module.fetch_symbol_request = _fake_fetch_symbol_request  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "src.adapters.futu.symbol_fetching", fake_module)

    result = refresh_via_opend(
        repo_base=tmp_path,
        symbol="00700.HK",
        host="127.0.0.1",
        port=11111,
        limit_expirations=1,
        opend_fetch_config={
            "max_wait_sec": 11,
            "option_chain_window_sec": 12,
            "option_chain_max_calls": 13,
            "snapshot_max_wait_sec": 21,
            "snapshot_window_sec": 22,
            "snapshot_max_calls": 23,
            "expiration_max_wait_sec": 31,
            "expiration_window_sec": 32,
            "expiration_max_calls": 33,
        },
    )

    assert result.ok is True
    assert len(str(result.source_receipt_sha256)) == 64
    assert captured["symbol"] == "0700.HK"
    assert captured["base_dir"] == tmp_path
    assert captured["max_wait_sec"] == 11
    assert captured["option_chain_window_sec"] == 12
    assert captured["option_chain_max_calls"] == 13
    assert captured["snapshot_max_wait_sec"] == 21
    assert captured["snapshot_window_sec"] == 22
    assert captured["snapshot_max_calls"] == 23
    assert captured["expiration_max_wait_sec"] == 31
    assert captured["expiration_window_sec"] == 32
    assert captured["expiration_max_calls"] == 33


def test_unproven_cache_refreshes_real_evidence_then_reuses_it(tmp_path, monkeypatch):
    cache_path = resolve_cache_path(repo_base=tmp_path)
    save_cache(cache_path, {"0700.HK": {"multiplier": 100, "source": "operator_seed_post_upgrade"}})
    calls = []
    def refresh(**kwargs):
        calls.append(kwargs["symbol"])
        return RefreshResult(symbol="0700.HK", ok=True, multiplier=100, source_receipt_sha256="a" * 64)
    monkeypatch.setattr("src.application.multiplier_cache.refresh_via_opend", refresh)
    result = resolve_multiplier_with_source_and_diagnostics(repo_base=tmp_path, symbol="0700.HK", allow_opend_refresh=True)
    assert result[:2] == (100, "opend")
    assert result[2]["multiplier_evidence"] == load_cache(cache_path)["0700.HK"]["multiplier_evidence"]
    assert result[2]["attempted_sources"][1]["status"] == "unproven"
    again = resolve_multiplier_with_source_and_diagnostics(repo_base=tmp_path, symbol="0700.HK", allow_opend_refresh=True)
    assert again[:2] == (100, "opend")
    assert calls == ["0700.HK"]


def test_failed_or_receiptless_refresh_preserves_unproven_cache(tmp_path, monkeypatch):
    cache_path = resolve_cache_path(repo_base=tmp_path)
    save_cache(cache_path, {"0700.HK": {"multiplier": 100, "source": "manual_seed"}})
    before = cache_path.read_bytes()
    for refreshed in (
        RefreshResult(symbol="0700.HK", ok=False, error="provider unavailable"),
        RefreshResult(symbol="0700.HK", ok=True, multiplier=100),
    ):
        monkeypatch.setattr("src.application.multiplier_cache.refresh_via_opend", lambda **kwargs: refreshed)
        value, source, diagnostics = resolve_multiplier_with_source_and_diagnostics(repo_base=tmp_path, symbol="0700.HK", allow_opend_refresh=True)
        assert (value, source) == (100, "manual_seed")
        assert diagnostics["selected_source"] == "manual_seed"
        assert not diagnostics.get("multiplier_evidence")
        assert diagnostics["attempted_sources"][-1]["error"]
        assert cache_path.read_bytes() == before


def test_explicit_payload_or_disabled_refresh_never_fetches_for_seed(tmp_path, monkeypatch):
    cache_path = resolve_cache_path(repo_base=tmp_path)
    save_cache(cache_path, {"0700.HK": {"multiplier": 100, "source": "manual_seed"}})
    def no_fetch(**kwargs):
        raise AssertionError("unexpected OpenD fetch")
    monkeypatch.setattr("src.application.multiplier_cache.refresh_via_opend", no_fetch)
    assert resolve_multiplier_with_source(repo_base=tmp_path, symbol="0700.HK", allow_opend_refresh=False) == (100, "manual_seed")
    assert resolve_multiplier_with_source(repo_base=tmp_path, symbol="0700.HK", multiplier=500, allow_opend_refresh=True) == (500, "payload")


def test_opend_label_without_receipt_does_not_suppress_refresh(tmp_path, monkeypatch):
    cache_path = resolve_cache_path(repo_base=tmp_path)
    save_cache(cache_path, {"0700.HK": {"multiplier": 100, "source": "opend"}})
    calls = []
    def refresh(**kwargs):
        calls.append(kwargs["symbol"])
        return RefreshResult(symbol="0700.HK", ok=True, multiplier=100, source_receipt_sha256="b" * 64)
    monkeypatch.setattr("src.application.multiplier_cache.refresh_via_opend", refresh)
    _, _, diagnostics = resolve_multiplier_with_source_and_diagnostics(repo_base=tmp_path, symbol="0700.HK", allow_opend_refresh=True)
    assert calls == ["0700.HK"]
    assert diagnostics["multiplier_evidence"]["source_receipt_sha256"] == "b" * 64


@pytest.mark.parametrize("raw", [None, "", True, False, 0, -1, 100.5, "100.00000000000000001", float("nan"), float("inf")])
def test_cache_and_refresh_never_round_invalid_multiplier(tmp_path, monkeypatch, raw):
    from src.application.multiplier_cache import get_cached_multiplier_source, store_multiplier

    cache = _entry("NVDA", raw, "opend")
    assert get_cached_multiplier(cache, "NVDA") is None
    assert get_cached_multiplier_source(cache, "NVDA") is None
    with pytest.raises(ValueError, match="multiplier"):
        store_multiplier({}, "NVDA", raw)
    monkeypatch.setattr("src.application.multiplier_cache.refresh_via_opend",
                        lambda **_: RefreshResult(symbol="NVDA", ok=True, multiplier=raw))
    value, source, diagnostics = resolve_multiplier_with_source_and_diagnostics(
        repo_base=tmp_path, symbol="NVDA", allow_opend_refresh=True,
    )
    assert value is None and source is None
    assert diagnostics["attempted_sources"][-1]["status"] == "invalid"
    assert not (tmp_path / "output_shared/state/multiplier_cache.json").exists()


@pytest.mark.parametrize("raw", ["", True, 0, -1, 100.5, "100.00000000000000001"])
def test_explicit_invalid_multiplier_never_uses_valid_cache(tmp_path, monkeypatch, raw):
    save_cache(tmp_path / "output_shared/state/multiplier_cache.json", _entry("NVDA", 500, "opend"))
    monkeypatch.setattr("src.application.multiplier_cache.refresh_via_opend",
                        lambda **_: pytest.fail("invalid source must not query OpenD"))
    value, source, diagnostics = resolve_multiplier_with_source_and_diagnostics(
        repo_base=tmp_path, symbol="NVDA", multiplier=raw, allow_opend_refresh=True,
    )
    assert value is None and source is None
    assert diagnostics["attempted_sources"] == [{"source": "payload", "status": "invalid"}]


@pytest.mark.parametrize("raw", [True, 100.5, "100.00000000000000001"])
def test_opend_rows_validate_original_value(tmp_path, monkeypatch, raw):
    from types import SimpleNamespace

    fake = ModuleType("src.adapters.futu.symbol_fetching")
    fake.FetchSymbolRequest = SimpleNamespace
    fake.fetch_symbol_request = lambda _: {"rows": [{"multiplier": raw}]}
    monkeypatch.setitem(sys.modules, "src.adapters.futu.symbol_fetching", fake)
    assert not refresh_via_opend(repo_base=tmp_path, symbol="NVDA").ok


def test_invalid_cache_can_use_existing_opend_refresh(tmp_path, monkeypatch):
    save_cache(tmp_path / "output_shared/state/multiplier_cache.json", _entry("NVDA", 100.5, "opend"))
    monkeypatch.setattr("src.application.multiplier_cache.refresh_via_opend",
                        lambda **_: RefreshResult(symbol="NVDA", ok=True, multiplier=500, source_receipt_sha256="a" * 64))
    value, source, _ = resolve_multiplier_with_source_and_diagnostics(
        repo_base=tmp_path, symbol="NVDA", allow_opend_refresh=True,
    )
    assert (value, source) == (500, "opend")
