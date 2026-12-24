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
