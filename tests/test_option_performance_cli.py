from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.application.agent_tool_contracts import AgentToolError
from src.interfaces.cli.main import parse_args
from src.interfaces.cli import option_performance
from test_option_performance_agent_tool import _report as _canonical_report


def _args(*argv: str):
    return parse_args(list(argv))


def test_report_cli_uses_same_request_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def _report(payload, **_kwargs):
        captured.update(payload)
        return _canonical_report(), [], {}

    monkeypatch.setattr(option_performance, "option_performance_report_tool", _report)
    args = _args(
        "option-performance", "report", "--period", "ytd", "--as-of-date",
        "2026-09-02", "--account", "LX", "--include-rows",
    )

    result = option_performance.handle_option_performance_command(args)

    assert result["daily_occupied_capital"]["by_currency"]["USD"]["amount"] == 5000
    assert result == _canonical_report()
    assert result["schema_version"] == "option_performance.report.v4"
    assert captured == {
        "config_key": "us",
        "config_path": None,
        "data_config": None,
        "account": "LX",
        "broker": None,
        "period": "ytd",
        "basis": "terminated",
        "as_of_date": "2026-09-02",
        "month": None,
        "year": None,
        "include_rows": True,
    }


def test_report_cli_normalizes_config_failure_to_read_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        option_performance,
        "load_runtime_config",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("private path")),
    )
    args = _args("option-performance", "report", "--period", "mtd")

    with pytest.raises(AgentToolError) as caught:
        option_performance.handle_option_performance_command(args)

    assert caught.value.code == "READ_ERROR"
    assert caught.value.details == {"reason_codes": ["ledger_read_failed"]}
    assert "private path" not in caught.value.message


@pytest.mark.parametrize(
    "flags",
    [
        ["--start-date", "2026-09-01"],
        ["--end-date", "2026-09-02"],
        ["--refresh-quotes"],
        ["--no-refresh-quotes"],
    ],
)
def test_report_cli_rejects_removed_period_and_quote_flags(flags: list[str]) -> None:
    with pytest.raises(SystemExit):
        _args("option-performance", "report", *flags)


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (["--period", "month", "--month", "2026-08"], {"period": "month", "month": "2026-08"}),
        (["--period", "year", "--year", "2025"], {"period": "year", "year": "2025"}),
    ],
)
def test_report_cli_propagates_natural_periods(
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
    expected: dict[str, str],
) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        option_performance,
        "option_performance_report_tool",
        lambda payload, **_kwargs: (captured.update(payload) or {}, [], {}),
    )

    option_performance.handle_option_performance_command(
        _args("option-performance", "report", *flags)
    )

    assert {key: captured[key] for key in expected} == expected


def test_evidence_flags_are_mutually_exclusive() -> None:
    with pytest.raises(SystemExit):
        _args("option-performance", "evidence", "import", "--file", "facts.json", "--dry-run", "--apply")


def test_evidence_import_does_not_advertise_unapplied_scope_filters() -> None:
    with pytest.raises(SystemExit):
        _args("option-performance", "evidence", "import", "--file", "facts.json", "--account", "lx")


class _ImportResult:
    def __init__(self, applied: bool):
        self.applied = applied

    def to_dict(self):
        return {"applied": self.applied, "inserted_count": int(self.applied), "envelope": {}}


class _EvidenceRepo:
    def __init__(self):
        self.calls = []

    def import_envelope(self, value, *, apply, migrated_at_ms):
        self.calls.append((value, apply, migrated_at_ms))
        return _ImportResult(apply)


def _patch_config_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Shared config/ledger-path stubs for the evidence-import and cash-conversion commands."""
    monkeypatch.setattr(
        option_performance,
        "load_runtime_config",
        lambda **_kwargs: (tmp_path / "config.us.json", {"portfolio": {}}),
    )
    monkeypatch.setattr(
        option_performance,
        "resolve_public_data_config_path",
        lambda _payload, _portfolio: tmp_path / "portfolio.runtime.json",
    )
    monkeypatch.setattr(
        option_performance,
        "open_position_ledger_from_data_config",
        lambda **_kwargs: (tmp_path / "portfolio.runtime.json", object()),
    )


def _patch_import_dependencies(monkeypatch: pytest.MonkeyPatch, repo: _EvidenceRepo, tmp_path: Path) -> None:
    _patch_config_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(option_performance, "open_performance_evidence_repository", lambda _ledger: repo)
    monkeypatch.setattr(option_performance, "repo_base", lambda: tmp_path)
    monkeypatch.setattr(option_performance, "mask_path", lambda value: str(value))


def test_evidence_import_defaults_to_dry_run_and_apply_is_explicit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps({"schema_version": "option_performance_evidence.v1", "valuation_marks": [], "fx_rates": []}))
    repo = _EvidenceRepo()
    _patch_import_dependencies(monkeypatch, repo, tmp_path)

    dry_args = _args("option-performance", "evidence", "import", "--file", str(facts))
    dry = option_performance.handle_option_performance_command(dry_args)
    apply_args = _args("option-performance", "evidence", "import", "--file", str(facts), "--apply")
    applied = option_performance.handle_option_performance_command(apply_args)

    assert dry["dry_run"] is True
    assert applied["dry_run"] is False
    assert [call[1] for call in repo.calls] == [False, True]


def test_evidence_capture_defaults_to_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def _capture(payload, *, apply, **_kwargs):
        captured.update(payload)
        captured["apply"] = apply
        return {"schema_version": "option_performance_evidence_capture.output.v1", "dry_run": not apply}, [], {}

    monkeypatch.setattr(option_performance, "capture_option_performance_evidence", _capture)
    args = _args("option-performance", "evidence", "capture", "--config-key", "us", "--account", "lx")

    data = option_performance.handle_option_performance_command(args)

    assert data["dry_run"] is True
    assert captured["apply"] is False
    assert captured["account"] == "lx"


def test_cash_conversion_backfill_defaults_to_dry_run_and_preserves_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    def _backfill(args):
        captured.update(vars(args))
        return {
            "schema_version": "option_performance_cash_conversion_backfill.output.v1",
            "dry_run": not args.apply,
        }

    monkeypatch.setattr(option_performance, "_backfill_cash_conversion", _backfill)
    args = _args(
        "option-performance", "cash-conversion", "backfill", "--account", "lx",
        "--start-date", "2026-04-01", "--end-date", "2026-07-24",
    )

    result = option_performance.handle_option_performance_command(args)

    assert result["dry_run"] is True
    assert captured["apply"] is False
    assert captured["account"] == "lx"
    assert captured["start_date"] == "2026-04-01"
    assert captured["end_date"] == "2026-07-24"


def test_cash_conversion_backfill_apply_and_dry_run_are_mutually_exclusive() -> None:
    with pytest.raises(SystemExit):
        _args("option-performance", "cash-conversion", "backfill", "--dry-run", "--apply")


def test_cash_conversion_correction_defaults_to_dry_run_and_preserves_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = {}

    def _correct(args):
        captured.update(vars(args))
        return {
            "schema_version": "option_performance_cash_conversion_correction.output.v1",
            "dry_run": True,
        }

    monkeypatch.setattr(option_performance, "_correct_cash_conversion", _correct)
    args = _args(
        "option-performance", "cash-conversion", "correct", "--account", "lx",
        "--start-date", "2026-01-01", "--end-date", "2026-08-26",
    )

    result = option_performance.handle_option_performance_command(args)

    assert result["dry_run"] is True
    assert captured["apply"] is False
    assert captured["account"] == "lx"


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (["--apply"], "use --confirm or --yes"),
        (["--confirm"], "require --apply together"),
        (["--dry-run", "--apply", "--confirm"], "cannot be combined"),
    ],
)
def test_cash_conversion_correction_requires_explicit_apply_and_confirmation(
    flags: list[str],
    message: str,
) -> None:
    args = _args("option-performance", "cash-conversion", "correct", *flags)
    with pytest.raises(SystemExit, match=message):
        option_performance.handle_option_performance_command(args)


def test_cash_conversion_correction_confirmed_apply_uses_guard_and_returns_audit_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls = {}

    class _Result:
        def to_dict(self):
            return {
                "applied": True,
                "batch_id": "cashfxcorr_test",
                "preview_conversion_count": 2,
                "migrated_conversion_count": 2,
                "unresolved": [],
                "changes": [],
            }

    _patch_config_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(
        option_performance,
        "guard_ledger_write",
        lambda **kwargs: calls.setdefault("guard", kwargs) or {"ok": True},
    )
    monkeypatch.setattr(
        option_performance,
        "open_performance_evidence_repository",
        lambda _repo: object(),
    )

    def _correct(*_args, **kwargs):
        calls["correct"] = kwargs
        return _Result()

    monkeypatch.setattr(option_performance, "correct_superseded_cash_conversions", _correct)
    args = _args(
        "option-performance", "cash-conversion", "correct", "--account", "lx", "--apply", "--confirm"
    )

    result = option_performance.handle_option_performance_command(args)

    assert calls["guard"]["data_config"] == tmp_path / "portfolio.runtime.json"
    assert calls["correct"]["apply"] is True
    assert result["dry_run"] is False
    assert result["corrected_conversion_count"] == 2
    assert result["audit_id"] == "cashfxcorr_test"


@pytest.mark.parametrize(
    "flag",
    [
        ["--cursor", "opaque-cursor"],
        ["--view", "rows"],
        ["--group-by", "symbols"],
        ["--symbol", "NVDA"],
        ["--limit", "5"],
    ],
)
def test_report_cli_rejects_evaluation_pagination_flags_without_io(
    monkeypatch: pytest.MonkeyPatch,
    flag: list[str],
) -> None:
    monkeypatch.setattr(
        option_performance,
        "option_performance_report_tool",
        lambda *_a, **_kw: pytest.fail("evaluation pagination rejection must happen before I/O"),
    )
    args = _args("option-performance", "report", "--basis", "evaluation", *flag)
    with pytest.raises(AgentToolError) as caught:
        option_performance.handle_option_performance_command(args)
    assert caught.value.code == "INPUT_ERROR"
    assert caught.value.message == "Evaluation does not use legacy row pagination."


def test_report_cli_non_evaluation_presentation_strips_none_and_accepts_tool_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.application import query_cursor
    from src.application.agent_tools import positions
    from test_option_performance_agent_tool import _patch_dependencies

    report = _canonical_report(include_rows=True)
    report["rows"] = [
        {"fact_id": f"fact-{i}", "symbol": "NVDA", "note": "x" * 120} for i in range(4)
    ]
    _patch_dependencies(monkeypatch, report=report)
    monkeypatch.setattr(query_cursor, "_key", lambda: "cli-cursor-test-key")
    for attr in (
        "load_runtime_config",
        "resolve_public_data_config_path",
        "open_performance_query_ledger_from_data_config",
        "build_option_period_performance",
        "repo_base",
        "mask_path",
    ):
        monkeypatch.setattr(option_performance, attr, getattr(positions, attr))

    # Issue a cursor via internal tool (no None keys, no include_rows=False), then continue via CLI.
    tool_p1, _, _ = positions.OPTION_PERFORMANCE_REPORT_TOOL.call(
        {"config_key": "us", "period": "mtd", "basis": "terminated", "view": "rows", "limit": 2}
    )
    assert tool_p1["next_cursor"] and [r["fact_id"] for r in tool_p1["rows"]] == ["fact-0", "fact-1"]

    cli_p2 = option_performance.handle_option_performance_command(
        _args(
            "option-performance", "report", "--config-key", "us", "--period", "mtd",
            "--basis", "terminated", "--view", "rows", "--limit", "2", "--cursor", tool_p1["next_cursor"],
        )
    )
    assert [r["fact_id"] for r in cli_p2["rows"]] == ["fact-2", "fact-3"]
    assert cli_p2["next_cursor"] is None

    # CLI self-pagination page 1 -> page 2 also works cleanly.
    cli_p1 = option_performance.handle_option_performance_command(
        _args(
            "option-performance", "report", "--config-key", "us", "--period", "mtd",
            "--basis", "terminated", "--view", "rows", "--limit", "2",
        )
    )
    assert cli_p1["next_cursor"]
    cli_p2_self = option_performance.handle_option_performance_command(
        _args(
            "option-performance", "report", "--config-key", "us", "--period", "mtd",
            "--basis", "terminated", "--view", "rows", "--limit", "2", "--cursor", cli_p1["next_cursor"],
        )
    )
    assert [r["fact_id"] for r in cli_p2_self["rows"]] == ["fact-2", "fact-3"]


def _write_hk_runtime_config(path: Path) -> Path:
    path.write_text(
        json.dumps(
            {
                "_generated": {
                    "schema_version": "runtime_config.generated.v1",
                    "source_format": "yaml",
                    "market": "hk",
                },
                "portfolio": {
                    "account": "lx",
                    "accounts": {"lx": {"type": "futu"}},
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def test_hk_config_path_without_config_key_works_across_cli_and_capture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from argparse import Namespace
    from types import SimpleNamespace
    from src.application.agent_tool_config import load_runtime_config
    from src.application.agent_tools.materialization_impl import capture_option_performance_evidence
    from src.application.agent_tools.runtime_helpers import normalize_broker, resolve_public_data_config_path

    hk_std = _write_hk_runtime_config(tmp_path / "config.hk.json")
    hk_custom = _write_hk_runtime_config(tmp_path / "custom_runtime.json")

    class _EvRepo:
        def read_all(self):
            return SimpleNamespace(valuation_marks=[])

        def import_envelope(self, env, *, apply, migrated_at_ms):
            return _ImportResult(apply)

    class _Coll:
        envelope = {"schema_version": "option_performance_evidence.v1", "valuation_marks": [], "fx_rates": []}

        def to_dict(self):
            return {"counts": {}}

    class _Ledger:
        def list_trade_events(self):
            return []

        def list_position_lots(self):
            return []

        def list_assigned_stock_events(self):
            return []

    # 1. capture_option_performance_evidence infers hk for standard and custom filenames.
    for cfg_file in (hk_std, hk_custom):
        data, _, _ = capture_option_performance_evidence(
            {"config_path": str(cfg_file)},
            apply=False,
            load_runtime_config=load_runtime_config,
            resolve_public_data_config_path=resolve_public_data_config_path,
            normalize_broker=normalize_broker,
            resolve_option_positions_repo=lambda **kw: (tmp_path / "portfolio.runtime.json", _Ledger()),
            open_performance_evidence_repository=lambda _repo: _EvRepo(),
            repo_base=lambda: tmp_path,
            mask_path=str,
            evidence_collector=lambda **kw: _Coll(),
        )
        assert data["scope"]["config_key"] == "hk"

    # Explicit mismatch still fails closed.
    with pytest.raises(AgentToolError) as mismatch:
        capture_option_performance_evidence(
            {"config_key": "us", "config_path": str(hk_std)},
            apply=False,
            load_runtime_config=load_runtime_config,
            resolve_public_data_config_path=resolve_public_data_config_path,
            normalize_broker=normalize_broker,
            resolve_option_positions_repo=lambda **kw: (tmp_path / "portfolio.runtime.json", _Ledger()),
            open_performance_evidence_repository=lambda _repo: _EvRepo(),
            repo_base=lambda: tmp_path,
            mask_path=str,
            evidence_collector=lambda **kw: _Coll(),
        )
    assert mismatch.value.code == "CONFIG_ERROR"

    # 2. CLI blank --config-path falls back to "us"; empty config_key + hk config_path resolves None.
    for blank in ("", "   "):
        ns = _args("option-performance", "report", "--config-path", blank)
        assert option_performance._effective_config_key(ns) == "us"
    ns_empty_key = Namespace(config_key="", config_path=str(hk_std))
    assert option_performance._effective_config_key(ns_empty_key) is None

    # 3. CLI report (direct and paged) does not inject "us" when only HK --config-path is passed.
    seen_report: list[dict[str, object]] = []
    monkeypatch.setattr(option_performance, "load_runtime_config", load_runtime_config)
    monkeypatch.setattr(
        option_performance,
        "resolve_public_data_config_path",
        resolve_public_data_config_path,
    )
    monkeypatch.setattr(
        option_performance,
        "open_performance_query_ledger_from_data_config",
        lambda **_kwargs: (tmp_path / "portfolio.runtime.json", _Ledger()),
    )
    monkeypatch.setattr(
        option_performance,
        "open_position_ledger_from_data_config",
        lambda **_kwargs: (tmp_path / "portfolio.runtime.json", _Ledger()),
    )
    monkeypatch.setattr(option_performance, "open_performance_evidence_repository", lambda _r: _EvRepo())
    monkeypatch.setattr(option_performance, "repo_base", lambda: tmp_path)
    monkeypatch.setattr(option_performance, "mask_path", str)

    def _build_report(_repo, **kwargs):
        seen_report.append(kwargs)
        rep = _canonical_report(include_rows=kwargs.get("include_rows", False))
        rep["scope"]["config_key"] = kwargs["config_key"]
        return rep

    monkeypatch.setattr(option_performance, "build_option_period_performance", _build_report)
    direct = option_performance.handle_option_performance_command(
        _args("option-performance", "report", "--config-path", str(hk_std))
    )
    assert direct["scope"]["config_key"] == "hk"
    assert seen_report[-1]["config_key"] == "hk"

    paged = option_performance.handle_option_performance_command(
        _args("option-performance", "report", "--config-path", str(hk_std), "--view", "rows", "--limit", "1")
    )
    assert paged["scope"]["config_key"] == "hk"
    assert seen_report[-1]["config_key"] == "hk"

    # Explicit wrong --config-key us + HK --config-path fails closed.
    with pytest.raises(AgentToolError) as cli_mismatch:
        option_performance.handle_option_performance_command(
            _args("option-performance", "report", "--config-key", "us", "--config-path", str(hk_std))
        )
    assert cli_mismatch.value.code == "READ_ERROR"

    # 4. evidence import & cash-conversion backfill/correct resolve HK scope.
    facts = tmp_path / "facts.json"
    facts.write_text(json.dumps({"schema_version": "option_performance_evidence.v1", "valuation_marks": [], "fx_rates": []}))
    imp = option_performance.handle_option_performance_command(
        _args("option-performance", "evidence", "import", "--config-path", str(hk_custom), "--file", str(facts))
    )
    assert imp["scope"]["config_key"] == "hk"

    class _MigResult:
        def to_dict(self):
            return {"applied": False, "batch_id": None, "preview_conversion_count": 0, "migrated_conversion_count": 0, "unresolved": [], "changes": []}

    monkeypatch.setattr(option_performance, "backfill_cash_conversions", lambda *_a, **_kw: _MigResult())
    monkeypatch.setattr(option_performance, "correct_superseded_cash_conversions", lambda *_a, **_kw: _MigResult())
    bf = option_performance.handle_option_performance_command(
        _args("option-performance", "cash-conversion", "backfill", "--config-path", str(hk_custom))
    )
    assert bf["scope"]["config_key"] == "hk"
    corr = option_performance.handle_option_performance_command(
        _args("option-performance", "cash-conversion", "correct", "--config-path", str(hk_std))
    )
    assert corr["scope"]["config_key"] == "hk"

    # 5. evidence capture via CLI passes config_key=None for HK --config-path.
    cap_seen: dict[str, object] = {}
    monkeypatch.setattr(
        option_performance,
        "capture_option_performance_evidence",
        lambda payload, **_kw: (cap_seen.update(payload) or {"scope": {"config_key": "hk"}}, [], {}),
    )
    option_performance.handle_option_performance_command(
        _args("option-performance", "evidence", "capture", "--config-path", str(hk_std))
    )
    assert cap_seen["config_key"] is None
    assert cap_seen["config_path"] == str(hk_std)

    # 6. serve passes config_key=None when only HK --config-path is provided.
    from src.application.performance import query_http

    serve_seen: dict[str, object] = {}

    class _Srv:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

        def serve_forever(self):
            raise KeyboardInterrupt

    monkeypatch.setattr(query_http, "create_performance_query_server", lambda **kw: serve_seen.update(kw) or _Srv())
    option_performance.handle_option_performance_command(
        _args("option-performance", "serve", "--config-path", str(hk_std), "--port", "0")
    )
    assert serve_seen["config_key"] is None
    assert serve_seen["config_path"] == str(hk_std)
