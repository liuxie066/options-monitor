from __future__ import annotations

from datetime import datetime
from pathlib import Path
import json
import subprocess
import sys
import time

import pytest

from scripts import code_health_review as review
from scripts.code_health_review import agent_command, restore_review_instructions, run_lock, select_commits, validate_result


A, B, C, D = [letter * 40 for letter in "abcd"]
BACKFILL_REPORT = "原报告、完整讨论、冻结目标、真实入口及上下游、验证命令、退出码和证据缺口均已核对，结论与下一步单独记录。" * 8


@pytest.mark.parametrize(("total", "intake", "expected"), [
    (12000, 3600, {"total": 12000, "review": 6600, "issues": 3600, "repair_reserved": 1800}),
    (3600, 600, {"total": 3600, "review": 1200, "issues": 600, "repair_reserved": 1800}),
    (1800, 3600, {"total": 1800, "review": 0, "issues": 0, "repair_reserved": 1800}),
])
def test_repair_reservation_precedes_both_audit_caps(total, intake, expected):
    config = {"timeout_seconds": total, "issue_timeout_seconds": intake,
              "issues_enabled": True, "repair_enabled": True}
    assert review.phase_budgets(config) == {**expected, "pull_requests": 0, "delivery": 0}
    assert sum(expected[key] for key in ("review", "issues", "repair_reserved")) <= total


def test_enabled_repair_cannot_silently_reserve_zero_budget():
    with pytest.raises(ValueError, match="reserved repair budget"):
        review.phase_budgets({"repair_enabled": True, "repair_budget_seconds": 0})
    assert review.phase_budgets({"repair_enabled": True, "repair_budget_seconds": 0}, smoke=True)["repair_reserved"] == 0


@pytest.mark.parametrize("authorized", [False, True])
def test_daily_cli_passes_only_explicit_delivery_and_exact_head_approval(tmp_path, monkeypatch, authorized):
    task = "1" * 16
    flags = ["--deliver-repairs", "--approve-repair-merge", f"{task}={A}"] if authorized else []
    monkeypatch.setattr(sys, "argv", ["code_health_review.py", "run", "--state-dir", str(tmp_path), *flags])
    observed = []
    def daily(root, **kwargs):
        observed.append((root, kwargs))
        return {"status": "complete"}
    monkeypatch.setattr(review, "run_once", daily)
    assert review.main() == 0
    assert observed == [(tmp_path, {"smoke": False, "dry_run": False, "deliver_repairs": authorized,
                                   "merge_approvals": {task: A} if authorized else {}})]


@pytest.mark.parametrize("args", [
    ["issues-backfill", "--deliver-repairs"], ["status", "--deliver-repairs"],
    ["run", "--deliver-repairs", "--dry-run"], ["run", "--deliver-repairs", "--smoke"],
    ["run", "--approve-repair-merge", "1" * 16 + "=" + A],
    ["run", "--deliver-repairs", "--approve-repair-merge", "1" * 16 + "=latest"],
])
def test_invalid_delivery_cli_cannot_enter_any_runner(tmp_path, monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["code_health_review.py", *args, "--state-dir", str(tmp_path)])
    forbidden = []
    def runner(*args, **kwargs):
        forbidden.append(True)
        raise AssertionError("runner must not execute")
    monkeypatch.setattr(review, "run_once", runner)
    monkeypatch.setattr(review, "run_issue_backfill", runner)
    with pytest.raises(SystemExit) as failure:
        review.main()
    assert failure.value.code == 2 and forbidden == [] and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", ["smoke", "dry_run"])
def test_direct_daily_api_cannot_authorize_remote_delivery_in_readonly_mode(tmp_path, mode):
    with pytest.raises(ValueError, match="remote repair delivery"):
        review.run_once(tmp_path, **{mode: True}, deliver_repairs=True)


@pytest.mark.parametrize("value", [None, "false", 0, 1, [], {}])
def test_delivery_config_requires_a_boolean_before_running(tmp_path, value):
    review.write_json(tmp_path / "config.json", {"repair_delivery_enabled": value})
    with pytest.raises(ValueError, match="repair_delivery_enabled must be a boolean"):
        review.run_once(tmp_path)
    assert not (tmp_path / "runs").exists()


def test_ready_delivery_gets_bounded_turn_without_starving_local_repairs(tmp_path, monkeypatch):
    clock, phases = [0], []
    monkeypatch.setattr(review.time, "monotonic", lambda: clock[0])
    def delivery(root, config, run, deadline, *, authorized, merge_approvals, exclude=()):
        assert authorized and merge_approvals == {"old": A}
        phases.append(("delivery", deadline, exclude))
        first = not exclude
        if first:
            assert deadline == 120
            clock[0] += 120
        else:
            assert exclude == ["old"] and deadline == 1800
        task = "old" if first else "new"
        return {"processed": [task], "results": [{"id": task, "merge_proven": not first}],
                "prs": [{"id": task, "created": not first}], "merged": [] if first else ["new"],
                "closed": [] if first else [7], "manual_todo": []}
    def local(root, config, run, deadline, invoke, **kwargs):
        phases.append(("local", deadline - clock[0]))
        clock[0] += 100
        return {"status": "complete", "entered": True, "attempted": ["new"], "local_verified": ["new"],
                "inventory": {"pending": [], "blocked": ["blocked"], "ready": ["old", "new"]},
                "manual_todo": [{"id": "old"}, {"id": "blocked", "reason": "retained failure"}]}
    monkeypatch.setattr(review.repair, "deliver_repairs", delivery)
    monkeypatch.setattr(review.repair, "run_repairs", local)
    result = review.run_repair_phase(tmp_path, {"_deliver_repairs": True, "_merge_approvals": {"old": A}},
                                     tmp_path, tmp_path, None, None, None, 1800)
    assert phases == [("delivery", 120, ()), ("local", 1680), ("delivery", 1800, ["old"])]
    assert result["attempted"] == result["local_verified"] == result["merged"] == ["new"]
    assert result["prs_created"] == [{"id": "new", "created": True}] and result["closed"] == [7]
    assert result["inventory"]["ready"] == [] and result["inventory"]["merged"] == ["new"]
    assert result["manual_todo"] == [{"id": "blocked", "reason": "retained failure"}]


@pytest.mark.parametrize("failure_kind", ["agent_no_output", "unit_timeout"])
def test_repair_timeout_gates_post_repair_delivery(tmp_path, monkeypatch, failure_kind):
    """Keep both queue selectors real; replace local work and the remote delivery boundary."""
    root = tmp_path / "state"
    run = root / "runs" / "daily"
    (run / "work").mkdir(parents=True)
    (run / "work" / "probe.log").write_text("recorded local reproduction evidence\n")
    for owner in ("code_health_review", "code_health_issues", "code_health_repair"):
        finding = {"key": f"{owner}:delivery-timeout", "title": "local regression fixture",
                   "commit": A, "owner_path": f"scripts/{owner}.py",
                   "failure_scenario": "local repair timeout with ready delivery work",
                   "expected": "gate delivery on agent availability", "actual": "delivery continues",
                   "evidence_log": "probe.log",
                   "fix_scope": [f"scripts/{owner}.py", f"tests/test_{owner}.py"]}
        review.repair.persist_findings(root, run, {"confirmed_findings": [finding]}, A)
    records = sorted((root / "repairs").glob("*/task.json"))
    ready_ids = []
    for record in records[:2]:
        task = json.loads(record.read_text())
        task["status"] = "awaiting_delivery_authorization"
        review.repair.save(record, task)
        ready_ids.append(task["id"])
    pending_id = records[2].parent.name
    # An unfinished prior delivery has evidence that must survive a skipped refresh.
    retained_task = json.loads(records[1].read_text())
    retained_task["delivery"] = {"head": B, "last_result": {
        "id": ready_ids[1], "status": "pending", "reason": "previous delivery timed out"}}
    review.repair.save(records[1], retained_task)
    retained_bytes = records[1].read_bytes()
    clock, events, delivery_results = [0], [], []
    diagnostics = {"failure_kind": failure_kind,
                   "model_output_events": 0 if failure_kind == "agent_no_output" else 3}
    monkeypatch.setattr(review.time, "monotonic", lambda: clock[0])

    def forbidden(*args, **kwargs):
        pytest.fail("this regression must not launch commands or agents")

    monkeypatch.setattr(review, "command", forbidden)
    monkeypatch.setattr(review, "invoke_agent", forbidden)
    monkeypatch.setattr(review.repair, "run", forbidden)

    def deliver_one(root, config, run_dir, deadline, record, task, approved_head):
        assert approved_head is None
        events.append(("delivery", task["id"], deadline))
        # The first ready task uses the entire bounded pre-repair delivery slice.
        clock[0] = deadline if len(delivery_results) == 0 else clock[0] + 1
        pr = {"id": task["id"], "number": 80 + len(delivery_results),
              "url": f"https://github.com/fixture/repo/pull/{80 + len(delivery_results)}",
              "head": B, "created": True}
        result = {"id": task["id"], "status": "awaiting_merge_authorization", "pr": pr,
                  "merge_approval_required": True, "merged": False, "closed": []}
        task["delivery"] = {"head": B, "pr_url": pr["url"], "pr_number": pr["number"],
                            "last_result": result}
        review.repair.save(record, task)
        delivery_results.append(result)
        return result

    def local_timeout(root, config, run_dir, deadline, invoke, *, revalidate_issue, _task_id):
        assert _task_id == pending_id
        events.append(("local", _task_id, deadline))
        clock[0] += 60
        raise review.repair.AgentTimeout("local repair timed out", diagnostics=diagnostics)

    monkeypatch.setattr(review.repair, "_deliver_one", deliver_one)
    monkeypatch.setattr(review.repair, "repair_one", local_timeout)
    result = review.run_repair_phase(
        root, {"repair_delivery_enabled": True, "repair_unit_timeout_seconds": 60},
        run, run / "work", A, {}, "complete", 1800)

    assert events[:2] == [("delivery", ready_ids[0], 120), ("local", pending_id, 180)]
    assert clock[0] < 1800  # Skipping must depend on availability, not exhausted budget.
    assert result["results"][0]["diagnostics"] == diagnostics
    assert result["merged"] == result["closed"] == []
    assert result["inventory"]["pending"] == [pending_id]
    if failure_kind == "unit_timeout":
        assert result["agent_unavailable"] is None
        assert events[2:] == [("delivery", ready_ids[1], 1800)]
        assert result["delivery"] == delivery_results
        assert result["prs_created"] == [item["pr"] for item in delivery_results]
        assert result["inventory"]["ready"] == []
        return

    assert result["agent_unavailable"]["diagnostics"] == diagnostics
    assert events[2:] == [], "agent_no_output must stop post-repair delivery of remaining ready work"
    assert result["delivery"] == delivery_results[:1]
    assert result["prs_created"] == [delivery_results[0]["pr"]]
    assert result["inventory"]["ready"] == [ready_ids[1]]
    assert records[1].read_bytes() == retained_bytes
    retained = result["delivery_not_refreshed"]
    assert len(retained) == 1 and retained[0]["id"] == ready_ids[1]
    assert retained[0]["status"] == "pending" and retained[0]["refreshed_this_run"] is False
    assert retained[0]["reason"] == "previous delivery timed out"
    reasons = result.get("deferred", []) + result["manual_todo"]
    assert any(item["id"] == ready_ids[1] and "agent_no_output" in item["reason"] for item in reasons)


def test_repair_revalidation_surfaces_nested_issue_no_output(tmp_path, monkeypatch):
    empty = {"processed": [], "results": [], "prs": [], "merged": [], "closed": [], "manual_todo": []}
    monkeypatch.setattr(review.repair, "deliver_repairs", lambda *args, **kwargs: dict(empty))
    diagnostics = {"failure_kind": "agent_no_output", "model_output_events": 0}
    seen = []

    def local(root, config, run, deadline, invoke, *, revalidate_issue):
        with pytest.raises(review.repair.AgentNoOutput) as excinfo:
            revalidate_issue(7)
        seen.append(excinfo.value.diagnostics)
        return {"status": "no_pending_repairs", "entered": True, "processed": [], "results": [],
                "attempted": [], "local_verified": [], "inventory": {}, "deferred": [], "manual_todo": [],
                "agent_unavailable": {"task": "t", "reason": str(excinfo.value),
                                      "diagnostics": excinfo.value.diagnostics}}

    monkeypatch.setattr(review.repair, "run_repairs", local)
    monkeypatch.setattr(review.issues, "plan_issues",
                        lambda *args, **kwargs: {"issues": [], "issue_inputs": {"7": {"input_digest": "d"}}})
    monkeypatch.setattr(review.issues, "process_issues", lambda *args, **kwargs: {
        "status": "partial", "reviewed": [],
        "agent_unavailable": {"number": 7, "reason": "no output", "diagnostics": diagnostics}})
    result = review.run_repair_phase(tmp_path, {"_deliver_repairs": True}, tmp_path, tmp_path, B, None,
                                     "complete", time.monotonic() + 100)
    assert seen == [diagnostics]
    assert result["agent_unavailable"]["diagnostics"] == diagnostics


def test_daily_summary_separates_intake_local_verification_pr_and_merge(tmp_path):
    pr = {"id": "old", "number": 80, "url": "https://github.com/fixture/repo/pull/80", "head": A, "created": False}
    receipt = {"completed_commits": [A], "repair_tasks": ["queued"], "issues": {"reviewed": [7]},
               "repair": {"attempted": ["old"], "local_verified": ["old"], "prs": [pr],
                          "prs_created": [], "merged": [], "closed": [],
                          "inventory": {"pending": ["queued"], "blocked": ["failed"], "ready": [],
                                        "awaiting_merge_authorization": ["old"]},
                          "manual_todo": [{"id": "failed", "reason": "real failure", "needed_action": "refresh environment"}]}}
    review.save_daily_summary(tmp_path, receipt)
    saved = json.loads((tmp_path / "daily-summary.json").read_text())
    assert saved == receipt["daily_summary"]
    assert saved["queued_repairs"] == ["queued"] and saved["local_verified"] == ["old"]
    assert saved["prs_created"] == saved["merged"] == saved["closed"] == []
    assert saved["pending"] == ["queued"] and saved["blocked"] == ["failed"] and saved["ready"] == []
    assert saved["manual_todo"][0]["reason"] == "real failure"
    assert saved["awaiting_merge_authorization"] == ["old"]
    assert saved["blocked_reasons"] == [{"id": "failed", "reason": "real failure"}]
    report = (tmp_path / "report.md").read_text()
    assert "复用 PR [#80]" in report and "新建 PR 0" in report and "等待合并批准 1" in report
    assert "blocked 1" in report and "blocked `failed`：real failure" in report
    assert "开 PR 均不等于合并修复" in report


@pytest.fixture
def backfill_environment(tmp_path, monkeypatch):
    source = tmp_path / "repository"
    source.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    git("init", "-q", "-b", "main")
    (source / "AGENTS.md").write_text("Read-only review fixture")
    (source / "example.py").write_text("value = 0\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (source / "example.py").write_text("value = 1\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "current")
    root = tmp_path / "state"
    root.mkdir()
    (root / "previous.md").write_text("Previous verified review")
    review.write_json(root / "state.json", {"cursor": base, "last_review": str(root / "previous.md")})
    config = {"git": "git", "gh": "github-fixture", "repository": "fixture/repo", "repository_url": str(source), "pull_requests_enabled": False, "comments_enabled": False, "release_enabled": False,
              "timeout_seconds": 12000, "review_budget_seconds": 6600, "issue_timeout_seconds": 3600,
              "issue_unit_timeout_seconds": 600, "review_unit_timeout_seconds": 600,
              "issues_enabled": True, "repair_enabled": False, "max_units": 10}
    review.write_json(root / "config.json", config)
    review.write_json(root / "installation.json", {"next_calendar_trigger": "unchanged"})
    review.write_json(root / "last-run.json", {"mode": "daily", "status": "unchanged"})
    inventory = [{"number": number, "title": f"Issue {number}", "body": "Original trigger", "state": "open",
                  "updated_at": "2026-11-07", "assignees": [],
                  "html_url": f"https://github.com/fixture/repo/issues/{number}"} for number in range(1, 65)]
    calls = []
    original = review.command

    def command(argv, **kwargs):
        calls.append(argv)
        if argv[0] != "github-fixture":
            return original(argv, **kwargs)
        assert not any(word in argv for word in ("-X", "PATCH", "POST", "--method", "--input", "--field"))
        if argv[1:3] == ["issue", "list"]:
            return json.dumps(inventory)
        assert argv[:2] == ["github-fixture", "api"]
        path = argv[-1].removeprefix("repos/fixture/repo/")
        if path.startswith("issues?"):
            return json.dumps([inventory])
        if path.startswith("pulls?"):
            return "[[]]"
        if path.startswith("commits/"):
            return "[]"
        if "/comments?" in path or "/timeline?" in path:
            return "[[]]"
        return json.dumps(next(row for row in inventory if row["number"] == int(path.split("/")[1])))

    monkeypatch.setattr(review, "command", command)
    return root, config, inventory, calls, git


@pytest.mark.parametrize("mode", ["daily", "smoke", "dry_run"])
def test_config_cannot_inject_merge_approval_or_publish_from_readonly_modes(backfill_environment, monkeypatch, mode):
    root, config, _, _, git = backfill_environment
    task = "1" * 16
    config.update({"repair_enabled": True, "repair_delivery_enabled": True, "issues_enabled": False,
                   "_deliver_repairs": True, "_merge_approvals": {task: A}, "merge_approvals": {task: A},
                   "approve_repair_merge": [f"{task}={A}"], "auto_merge": True})
    review.write_json(root / "config.json", config)
    review.write_json(root / "state.json", {"cursor": git("rev-parse", "HEAD"), "last_review": str(root / "previous.md")})
    observed = []
    def delivery(root, repair_config, run, deadline, **kwargs):
        observed.append((repair_config["_deliver_repairs"], kwargs))
        return {key: [] for key in ("results", "processed", "prs", "merged", "closed", "manual_todo")}
    monkeypatch.setattr(review.repair, "deliver_repairs", delivery)
    monkeypatch.setattr(review.repair, "run_repairs", lambda *args, **kwargs: {"inventory": {}})
    monkeypatch.setattr(review, "invoke_agent", lambda *args, **kwargs:
                        {"outcome": "complete", "completed_commits": [], "verification_gaps": [],
                         "confirmed_findings": [], "report_markdown": BACKFILL_REPORT})
    review.run_once(root, **({mode: True} if mode != "daily" else {}))
    if mode == "daily":
        assert len(observed) == 2
        assert all(not explicit and kwargs["authorized"] and kwargs["merge_approvals"] == {}
                   for explicit, kwargs in observed)
    else:
        assert observed == []


def backfill_decision(run, number, outcome):
    work = run / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "probe.log").write_text(json.dumps({"command": "probe original-trigger", "exit_code": 0,
                                               "output": "expected=1 actual=" + ("1" if outcome == "already_fixed" else "2")}) + "\n")
    finding = {"key": f"example:failure-{number}", "title": f"Failure {number}", "owner_path": "example.py",
               "failure_scenario": "original trigger", "expected": "1", "actual": "2", "evidence_log": "probe.log",
               "fix_scope": ["example.py", "tests/test_example.py"]} if outcome == "confirmed" else None
    closure = {"reason": "Original trigger now passes the complete expected assertions", "fix_commit": "",
               "resolution_scope": "full", "acceptance_comment_id": 0, "acceptance_quote": "",
               "verification_log": "probe.log", "commands": [{"command": "probe original-trigger", "exit_code": 0}]} if outcome == "already_fixed" else None
    return {"outcome": "complete", "report_markdown": BACKFILL_REPORT, "reviews": [{
        "number": number, "outcome": outcome, "report_markdown": BACKFILL_REPORT,
        "comment_draft": "Local recommendation only; GitHub remains open", "finding": finding,
        "closure_evidence": closure,
        "triage": {"decision": "worthwhile", "reason": "Project defect or closure verification.", "third_party_service": False},
    }]}


def test_backfill_scans_64_checkpoints_batches_and_resumes_only_pending(backfill_environment, monkeypatch, capsys):
    root, _, inventory, calls, _ = backfill_environment
    preserved = {name: (root / name).read_bytes() for name in ("state.json", "config.json", "installation.json", "last-run.json")}
    invoked = []

    def invoke(config, run, prompt, **kwargs):
        number = json.loads((run / "plan.json").read_text())["issues"][0]["number"]
        invoked.append(number)
        assert config["timeout_seconds"] <= 600
        if number == 2:
            raise TimeoutError("one issue timed out")
        outcome = "already_fixed" if number % 4 == 0 else "confirmed" if number % 4 == 1 else "needs_decision"
        return backfill_decision(run, number, outcome)

    monkeypatch.setattr(review, "invoke_agent", invoke)
    receipt = review.run_issue_backfill(root)
    summary = receipt["issues"]["summary"]
    assert receipt["status"] == "partial"
    assert sorted(invoked) == [row["number"] for row in inventory]
    assert summary["counts"] == {"close_recommended": 16, "repair": 16, "reply": 0, "needs_decision": 31, "pending": 1}
    assert summary["pending"] == [2]
    assert [len(batch) for batch in summary["closure_batches"]] == [10, 6]
    assert summary["github_closed"] == []
    run = Path(receipt["run_dir"])
    assert len(list((run / "issues/items").glob("*/result.json"))) == 63
    assert (run / "issues/items/2/pending.json").exists()
    assert "收尾候选" in (run / "issues/report.md").read_text()
    printed = capsys.readouterr().out
    assert '"issue_batch": 1' in printed and '"issue_batch": 7' in printed
    for name, original in preserved.items():
        assert (root / name).read_bytes() == original
    before = len(calls)
    original_plan = json.loads((run / "plan.json").read_text())
    original_input = next(row["input_digest"] for row in original_plan["issues"] if row["number"] == 2)
    inventory[1].update({"updated_at": "2026-11-08", "body": "Original trigger plus clarification"})
    resumed = []

    def finish(config, stage, prompt, **kwargs):
        resumed_plan = json.loads((stage / "plan.json").read_text())
        number = resumed_plan["issues"][0]["number"]
        assert resumed_plan["target"] == original_plan["target"]
        assert resumed_plan["issues"][0]["input_digest"] != original_input
        assert resumed_plan["issues"][0]["issue"]["body"] == inventory[1]["body"]
        resumed.append(number)
        return backfill_decision(stage, number, "needs_decision")

    monkeypatch.setattr(review, "invoke_agent", finish)
    complete = review.run_issue_backfill(root, resume_run=run)
    assert complete["status"] == "complete"
    assert resumed == [2]
    assert complete["issues"]["summary"]["counts"] == {
        "close_recommended": 16, "repair": 16, "reply": 0, "needs_decision": 32, "pending": 0}
    assert not any("fetch" in argv for argv in calls[before:])
    assert sum("issues?" in argv[-1] for argv in calls[before:]) == 1
    assert len(list((root / "repairs").glob("*/task.json"))) == 16
    for name, original in preserved.items():
        assert (root / name).read_bytes() == original


def test_daily_phase_caps_are_independent_and_saved_time_is_available_to_repair(backfill_environment, monkeypatch):
    root, config, inventory, _, git = backfill_environment
    source = Path(config["repository_url"])
    (source / "example.py").write_text("value = 2\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "next")
    inventory[:] = inventory[:2]
    config.update({"review_budget_seconds": 600, "issue_timeout_seconds": 600, "repair_enabled": True,
                   "review_timeout_seconds": 9000})
    review.write_json(root / "config.json", config)
    clock = [0]
    monkeypatch.setattr(review.time, "monotonic", lambda: clock[0])
    calls = []

    def invoke(stage_config, stage, prompt, **kwargs):
        plan = json.loads((stage / "plan.json").read_text())
        calls.append(("issue" if "issues" in plan else "commit", stage_config["timeout_seconds"]))
        clock[0] += stage_config["timeout_seconds"]
        if "issues" in plan:
            return backfill_decision(stage, plan["issues"][0]["number"], "needs_decision")
        return {"outcome": "complete", "completed_commits": [plan["commits"][0]["sha"]],
                "report_markdown": BACKFILL_REPORT, "verification_gaps": [], "confirmed_findings": []}

    repair_budget = []
    monkeypatch.setattr(review, "invoke_agent", invoke)
    monkeypatch.setattr(review.repair, "run_repairs", lambda root, config, run, deadline, invoke, **kwargs:
                        repair_budget.append(deadline - clock[0]) or {"status": "no_pending_repairs"})
    receipt = review.run_once(root)
    assert calls == [("commit", 600), ("issue", 600)]
    assert receipt["status"] == "partial"
    assert receipt["issues"]["status"] == "partial"
    assert receipt["issues"]["summary"]["pending"] == [2]
    assert repair_budget == [10800]


def test_audits_cannot_consume_guaranteed_repair_budget(backfill_environment, monkeypatch):
    root, config, inventory, _, _ = backfill_environment
    inventory[:] = inventory[:1]
    config.update({"timeout_seconds": 3000, "review_budget_seconds": 6600, "issue_timeout_seconds": 600,
                   "repair_enabled": True, "repair_budget_seconds": 1800})
    review.write_json(root / "config.json", config)
    before = (root / "config.json").read_bytes()
    clock = [0]
    monkeypatch.setattr(review.time, "monotonic", lambda: clock[0])

    def invoke(stage_config, stage, prompt, **kwargs):
        plan = json.loads((stage / "plan.json").read_text())
        assert stage_config["timeout_seconds"] == 600
        clock[0] += 600
        if "issues" in plan:
            return backfill_decision(stage, 1, "needs_decision")
        return {"outcome": "complete", "completed_commits": [plan["commits"][0]["sha"]],
                "report_markdown": BACKFILL_REPORT, "verification_gaps": [], "confirmed_findings": []}

    observed = []
    def advance(root, config, run, deadline, invoke, **kwargs):
        observed.append(deadline - clock[0])
        return {"status": "complete", "entered": True, "attempted": ["legacy-task"], "local_verified": [],
                "inventory": {"pending": ["legacy-task"], "blocked": ["manual-task"], "needs_triage": [], "ready": []}}

    monkeypatch.setattr(review, "invoke_agent", invoke)
    monkeypatch.setattr(review.repair, "run_repairs", advance)
    receipt = review.run_once(root)
    assert observed == [1800]
    assert receipt["budgets"] == {"total": 3000, "review": 600, "issues": 600, "repair_reserved": 1800,
                                  "pull_requests": 0, "delivery": 0}
    assert receipt["daily_summary"]["repair_attempted"] == ["legacy-task"]
    assert receipt["daily_summary"]["merged"] == []
    assert receipt["daily_summary"]["blocked"] == ["manual-task"]
    assert (root / "config.json").read_bytes() == before


def test_failed_preparation_still_enters_repair_phase(backfill_environment, monkeypatch):
    root, config, _, _, _ = backfill_environment
    config.update({"repair_enabled": True})
    review.write_json(root / "config.json", config)
    original = review.command
    def fail_fetch(argv, **kwargs):
        if "fetch" in argv:
            raise TimeoutError("main fetch unavailable")
        return original(argv, **kwargs)
    entered = []
    def advance(*args, **kwargs):
        entered.append(True)
        return {"status": "partial", "entered": True, "attempted": [], "inventory": {"pending": ["retained"]}}
    monkeypatch.setattr(review, "command", fail_fetch)
    monkeypatch.setattr(review.repair, "run_repairs", advance)
    receipt = review.run_once(root)
    assert receipt["status"] == "pending" and entered == [True]
    assert receipt["repair"]["entered"] is True
    assert receipt["daily_summary"]["pending"] == ["retained"]


def test_backfill_partial_exit_is_not_reported_as_success(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["code_health_review.py", "issues-backfill", "--state-dir", str(tmp_path)])
    monkeypatch.setattr(review, "run_issue_backfill", lambda *args, **kwargs: {"status": "partial"})
    assert review.main() == 2


def fake_git(*args):
    if args == ("rev-list", "--first-parent", D):
        return "\n".join([D, C, B, A])
    if args == ("rev-list", "--first-parent", "--reverse", f"{A}..{D}"):
        return "\n".join([B, C, D])
    raise AssertionError(args)


def result(completed, outcome="partial"):
    return {
        "outcome": outcome,
        "completed_commits": completed,
        "report_markdown": "可追溯的审查证据及明确的未完成项。" * 20,
        "verification_gaps": [],
        "confirmed_findings": [],
    }


def test_selects_first_parent_units_in_order_without_skipping_direct_commits():
    assert select_commits(fake_git, A, D, 2) == [B, C]


@pytest.mark.parametrize("max_units", [1, 3, 10])
def test_review_prompt_uses_configured_mainline_limit(tmp_path, max_units):
    prompt = review.review_prompt(tmp_path, tmp_path / "run", {"cursor": A, "target": D}, max_units=max_units)
    assert f"按序最多{max_units}个主线单元" in prompt
    assert "最多三个主线单元" not in prompt


@pytest.mark.parametrize(("zone", "current", "expected"), [
    ("Asia/Shanghai", "2026-11-04T09:16:59", "2026-11-04T09:17:00+08:00"),
    ("Asia/Shanghai", "2026-11-04T09:17:00", "2026-11-05T09:17:00+08:00"),
    ("Asia/Shanghai", "2026-11-04T23:59:59", "2026-11-05T09:17:00+08:00"),
    ("Asia/Shanghai", "2026-12-31T23:59:59", "2027-01-01T09:17:00+08:00"),
    ("America/New_York", "2026-03-07T23:59:59", "2026-03-08T09:17:00-04:00"),
    ("America/New_York", "2026-10-31T23:59:59", "2026-11-01T09:17:00-05:00"),
])
def test_next_calendar_trigger_uses_next_local_0917(monkeypatch, zone, current, expected):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(current)

    try:
        with monkeypatch.context() as clock:
            clock.setenv("TZ", zone)
            time.tzset()
            clock.setattr(review, "datetime", Clock)
            assert review.next_calendar_trigger() == expected
    finally:
        time.tzset()


def test_missing_cursor_cannot_silently_restart_or_skip_history():
    with pytest.raises(ValueError, match="first-parent"):
        select_commits(fake_git, "e" * 40, D, 3)


@pytest.mark.parametrize(("completed", "accepted"), [([C], [C]), ([B, C], [B, C])])
def test_out_of_order_completed_units_keep_plan_order(completed, accepted):
    # A timeout no longer stops the whole review, so a later unit may finish first.
    assert validate_result(result(completed), [B, C]) == accepted


@pytest.mark.parametrize("completed", [[B, D], [B, B], "all"])
def test_unplanned_or_duplicate_results_cannot_advance(completed):
    with pytest.raises(ValueError):
        validate_result(result(completed), [B, C])


def test_only_completed_prefix_can_advance_after_partial_review():
    assert validate_result(result([B]), [B, C]) == [B]
    assert validate_result(result([B, C], "complete"), [B, C]) == [B, C]
    with pytest.raises(ValueError, match="every planned"):
        validate_result(result([B], "complete"), [B, C])
    with pytest.raises(ValueError, match="blocked"):
        validate_result(result([B], "blocked"), [B, C])


def test_result_without_report_cannot_advance():
    payload = result([B], "complete")
    payload["report_markdown"] = "done"
    with pytest.raises(ValueError, match="report"):
        validate_result(payload, [B])


def test_smoke_accepts_empty_plan_without_advancing():
    assert validate_result(result([], "complete"), []) == []


@pytest.mark.parametrize(("remaining", "expected"), [(1800, 600), (601, 600), (450, 450), (30, 30), (29, None), (0, None)])
def test_review_unit_budget_is_bounded_by_phase_remaining(monkeypatch, remaining, expected):
    monkeypatch.setattr(review.time, "monotonic", lambda: 0)
    config = {"timeout_seconds": 1800, "review_timeout_seconds": 900, "issue_timeout_seconds": 600, "repair_enabled": True}
    if expected is None:
        with pytest.raises(TimeoutError):
            review.review_stage_config(config, remaining)
    else:
        assert review.review_stage_config(config, remaining)["timeout_seconds"] == expected
    assert config["timeout_seconds"] == 1800


@pytest.mark.parametrize(("baseline", "expected"), [(0, 30), (60, 60), (450, 450), (1200, 1200), (2400, 1800)])
def test_review_unit_budget_honors_custom_baseline_and_unit_minimum(monkeypatch, baseline, expected):
    monkeypatch.setattr(review.time, "monotonic", lambda: 0)
    config = {"timeout_seconds": 1800, "review_unit_timeout_seconds": baseline}
    assert review.review_stage_config(config, 1800)["timeout_seconds"] == expected


@pytest.mark.parametrize("unit_count", [1, 3, 9])
def test_daily_review_invokes_one_model_per_planned_commit(tmp_path, monkeypatch, unit_count):
    import json
    import subprocess

    source = tmp_path / "source"
    source.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    git("init", "-q", "-b", "main")
    (source / "AGENTS.md").write_text("Frozen review instructions")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    for index in range(unit_count):
        (source / "change.txt").write_text(str(index))
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", f"unit {index}")
    root = tmp_path / "state"
    root.mkdir()
    (root / "previous.md").write_text("previous report")
    review.write_json(root / "state.json", {"cursor": base, "last_review": str(root / "previous.md")})
    review.write_json(root / "config.json", {
        "git": "git", "gh": "github-client", "repository": "fixture/repo", "repository_url": str(source), "pull_requests_enabled": False, "comments_enabled": False, "release_enabled": False,
        "timeout_seconds": 1800, "review_timeout_seconds": 900, "max_units": 10, "repair_enabled": True,
        "repair_budget_seconds": 30,
    })
    original_command = review.command
    calls = []

    def command(argv, **kwargs):
        return "[]" if argv[0] == "github-client" else original_command(argv, **kwargs)

    def invoke(config, run, prompt):
        calls.append(config["timeout_seconds"])
        plan = json.loads((run / "plan.json").read_text())
        assert len(plan["commits"]) == 1
        return result([row["sha"] for row in plan["commits"]], "complete")

    monkeypatch.setattr(review, "command", command)
    monkeypatch.setattr(review, "invoke_agent", invoke)
    monkeypatch.setattr(review.time, "monotonic", lambda: 0)
    monkeypatch.setattr(review.repair, "run_repairs", lambda *args, **kwargs: {"status": "no_pending_repairs"})
    receipt = review.run_once(root)
    assert calls == [600] * unit_count
    assert len(receipt["review_units"]) == unit_count
    assert len(receipt["planned_commits"]) == unit_count
    assert receipt["completed_commits"] == receipt["planned_commits"]
    assert receipt["status"] == "complete"


@pytest.mark.parametrize(("has_issues", "expected"), [(False, [600, 600, 600]), (True, [600, 600, 580])])
def test_commit_unit_limits_are_bounded_by_independent_review_budget(
    tmp_path, monkeypatch, has_issues, expected,
):
    import json

    clock = [0]
    monkeypatch.setattr(review.time, "monotonic", lambda: clock[0])
    run = tmp_path / "run"
    (run / "source").mkdir(parents=True)
    (run / "changes").mkdir()
    plan = {"cursor": A, "target": D, "previous_review": "previous report",
            "confirmed_finding_keys": [], "commits": [{"sha": sha} for sha in [B, C, D]]}
    state = {"cursor": A, "last_review": "previous report"}
    review.write_json(tmp_path / "state.json", state)
    config = {"max_units": 10, "timeout_seconds": 1800, "review_timeout_seconds": 900,
              "issue_timeout_seconds": 600, "repair_enabled": True}
    limits = []

    def invoke_agent(stage, unit, prompt):
        index = len(limits)
        limits.append(stage["timeout_seconds"])
        assert f"本阶段硬超时为{expected[index]}秒" in prompt
        clock[0] += [510, 110, 50][index]
        sha = json.loads((unit / "plan.json").read_text())["commits"][0]["sha"]
        return result([sha], outcome="complete")

    monkeypatch.setattr(review, "invoke_agent", invoke_agent)
    receipt = {}
    review.review_commits(tmp_path, config, run, plan, state, receipt, 1200 if has_issues else 1800)
    assert limits == expected
    assert receipt["status"] == "complete"
    assert receipt["completed_commits"] == [B, C, D]
    assert json.loads((tmp_path / "state.json").read_text())["cursor"] == D
    assert review.repair.remaining_config(config, 1800)["timeout_seconds"] == 1130
    assert config["timeout_seconds"] == 1800


@pytest.mark.parametrize("next_outcome", ["timeout", "partial", "budget", "report_write_error"])
def test_completed_unit_survives_later_incomplete_review_and_bounds_the_stage(tmp_path, monkeypatch, next_outcome):
    import json

    root, run = tmp_path, tmp_path / "run"
    run.mkdir()
    (run / "source").mkdir()
    (run / "changes").mkdir()
    old = root / "previous.md"
    old.write_text("previous review")
    state = {"cursor": A, "last_review": str(old)}
    review.write_json(root / "state.json", state)
    config = {"timeout_seconds": 1800, "review_timeout_seconds": 900, "issue_timeout_seconds": 600,
              "max_units": 10, "repair_enabled": True}
    plan = {"cursor": A, "target": D, "previous_review": old.read_text(), "confirmed_finding_keys": [],
            "commits": [{"sha": B}, {"sha": C}, {"sha": D}]}
    receipt = {"mode": "daily", "cursor_before": A, "target": D, "planned_commits": [B, C, D]}
    clock, calls = [0], []
    monkeypatch.setattr(review.time, "monotonic", lambda: clock[0])

    def invoke(cfg, stage, prompt):
        current = json.loads((stage / "plan.json").read_text())
        sha, = [row["sha"] for row in current["commits"]]
        calls.append((sha, cfg["timeout_seconds"]))
        assert f"硬超时为{cfg['timeout_seconds']}秒" in prompt
        assert "不是额外30分钟" in prompt
        assert f"冻结源码：{run / 'source'}" in prompt
        if sha == C:
            assert json.loads((root / "state.json").read_text())["cursor"] == B
            checkpoint = json.loads((run / "receipt.json").read_text())
            assert checkpoint["completed_commits"] == [B]
            assert "finished_at" not in checkpoint
            if next_outcome == "timeout":
                raise TimeoutError("unit budget exceeded")
            if next_outcome == "report_write_error":
                original_write = Path.write_text

                def interrupted_write(path, value, *args, **kwargs):
                    if path == run / "report.md.tmp":
                        original_write(path, value[:10], *args, **kwargs)
                        raise OSError("injected interrupted report write")
                    return original_write(path, value, *args, **kwargs)

                monkeypatch.setattr(Path, "write_text", interrupted_write)
                return result([C], "complete")
            return result([], "partial")
        if sha == D:
            return result([D], "complete")
        assert sha == B
        work = stage / "work"
        work.mkdir()
        (work / "probe.log").write_text("assert actual == expected; actual=2 expected=1\n")
        finding = {"key": "fixture:wrong-value", "title": "Wrong value", "commit": B,
                   "owner_path": "example.py", "failure_scenario": "read value", "expected": "1", "actual": "2",
                   "evidence_log": str(work / "probe.log"), "fix_scope": ["example.py", "tests/test_example.py"]}
        clock[0] += 1190 if next_outcome == "budget" else 250
        return {**result([B], "complete"), "confirmed_findings": [finding]}

    monkeypatch.setattr(review, "invoke_agent", invoke)
    if next_outcome == "report_write_error":
        with pytest.raises(OSError, match="interrupted report"):
            review.review_commits(root, config, run, plan, state, receipt, 1200)
        saved_state = json.loads((root / "state.json").read_text())
        assert saved_state["cursor"] == B
        saved_report = Path(saved_state["last_review"]).read_text()
        assert result([B], "complete")["report_markdown"] in saved_report
        assert f"## 提交 `{C}`" not in saved_report
        assert json.loads((run / "receipt.json").read_text())["completed_commits"] == [B]
        return
    review.review_commits(root, config, run, plan, state, receipt, 1200)
    assert calls == ([(B, 600)] if next_outcome == "budget" else [(B, 600), (C, 600), (D, 600)])
    assert receipt["status"] == "partial"
    assert receipt["completed_commits"] == ([B] if next_outcome == "budget" else [B, D])
    assert json.loads((root / "state.json").read_text())["cursor"] == B
    aggregate = json.loads((run / "result.json").read_text())
    assert validate_result(aggregate, [B, C, D], work=run / "work") == ([B] if next_outcome == "budget" else [B, D])
    assert len(aggregate["confirmed_findings"]) == 1
    evidence = run / "work" / aggregate["confirmed_findings"][0]["evidence_log"]
    assert evidence.read_text().startswith("assert actual")
    task_path, = (root / "repairs").glob("*/task.json")
    task = json.loads(task_path.read_text())
    assert task["finding"]["evidence_log"] == "probe.log"
    assert Path(task["evidence"]).is_file()
    assert "待续" in (run / "report.md").read_text()
    assert clock[0] < 1800 - 600


def test_last_partial_unit_is_not_promoted_to_complete(tmp_path, monkeypatch):
    import json

    run = tmp_path / "run"
    run.mkdir()
    (run / "source").mkdir()
    (run / "changes").mkdir()
    plan = {"cursor": A, "target": B, "previous_review": "history", "confirmed_finding_keys": [], "commits": [{"sha": B}]}
    state = {"cursor": A, "last_review": "history"}
    receipt = {}
    config = {"timeout_seconds": 1800, "max_units": 10}
    monkeypatch.setattr(review.time, "monotonic", lambda: 0)
    monkeypatch.setattr(review, "invoke_agent", lambda *a, **k: {**result([B], "partial"), "verification_gaps": ["follow-up"]})
    review.review_commits(tmp_path, config, run, plan, state, receipt, 1800)
    aggregate = json.loads((run / "result.json").read_text())
    assert aggregate["outcome"] == receipt["status"] == "partial"
    assert aggregate["completed_commits"] == receipt["completed_commits"] == [B]
    assert "follow-up" in aggregate["verification_gaps"]
    assert json.loads((tmp_path / "state.json").read_text())["cursor"] == B


def _unit_run(tmp_path, name):
    run = tmp_path / name
    (run / "source").mkdir(parents=True)
    (run / "changes").mkdir()
    return run


def _unit_plan(commits):
    return {"cursor": A, "target": D, "previous_review": "history", "confirmed_finding_keys": [],
            "commits": [{"sha": sha} for sha in commits]}


def test_timeout_continues_to_next_commit_and_escalates_after_two_rounds(tmp_path, monkeypatch):
    state = {"cursor": A, "last_review": "history"}
    plan = _unit_plan([B, C])
    config = {"timeout_seconds": 1800, "max_units": 10}
    calls = []

    def invoke(cfg, stage, prompt):
        sha = json.loads((stage / "plan.json").read_text())["commits"][0]["sha"]
        calls.append(sha)
        if sha == B:
            raise review.repair.AgentTimeout(
                "slow unit", diagnostics={"failure_kind": "unit_timeout", "model_output_events": 3})
        return result([sha])

    monkeypatch.setattr(review, "invoke_agent", invoke)
    monkeypatch.setattr(review.time, "monotonic", lambda: 0)
    receipt = {}
    review.review_commits(tmp_path, config, _unit_run(tmp_path, "run1"), plan, state, receipt, 1800)
    assert calls == [B, C]
    assert receipt["completed_commits"] == [C]
    assert receipt["cursor_advance_sha"] == A
    assert receipt["review_blockers"][0]["commit"] == B
    assert receipt["review_blockers"][0]["attempts"] == 1
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["cursor"] == A
    assert saved["review_unit_failures"][B]["count"] == 1
    assert C in saved["reviewed_units"]
    assert saved["review_needs_human"] == {}

    calls.clear()
    state = json.loads((tmp_path / "state.json").read_text())
    receipt = {}
    review.review_commits(tmp_path, config, _unit_run(tmp_path, "run2"), plan, state, receipt, 1800)
    assert calls == [B]  # C is reused instead of being re-reviewed.
    assert receipt["completed_commits"] == [C]
    assert receipt["needs_human_commits"][0]["commit"] == B
    assert receipt["cursor_advance_sha"] == C
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["cursor"] == C
    assert saved["review_needs_human"][B]["attempts"] == 2
    second_report = (tmp_path / "run2" / "report.md").read_text()
    assert f"`{B}`" in second_report and "连续失败 2 次" in second_report
    assert "needs_human" in second_report

    calls.clear()
    state = json.loads((tmp_path / "state.json").read_text())
    receipt = {}
    review.review_commits(tmp_path, config, _unit_run(tmp_path, "run3"), _unit_plan([]), state, receipt, 1800)
    assert calls == []
    assert receipt["needs_human_commits"][0]["commit"] == B


def test_agent_no_output_stops_review_without_quarantining_the_commit(tmp_path, monkeypatch):
    state = {"cursor": A, "last_review": "history"}
    plan = _unit_plan([B, C, D])
    calls = []

    def invoke(cfg, stage, prompt):
        calls.append(json.loads((stage / "plan.json").read_text())["commits"][0]["sha"])
        raise review.repair.AgentTimeout(
            "no output", diagnostics={"failure_kind": "agent_no_output", "model_output_events": 0})

    monkeypatch.setattr(review, "invoke_agent", invoke)
    monkeypatch.setattr(review.time, "monotonic", lambda: 0)
    receipt = {}
    review.review_commits(tmp_path, {"timeout_seconds": 1800, "max_units": 10},
                          _unit_run(tmp_path, "run"), plan, state, receipt, 1800)
    assert calls == [B]
    assert receipt["agent_unavailable"]["commit"] == B
    assert receipt["review_blockers"][0]["counts_toward_needs_human"] is False
    assert "模型无输出" in (tmp_path / "run" / "report.md").read_text()
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["cursor"] == A
    assert saved["review_unit_failures"] == {}
    assert saved["review_needs_human"] == {}


def test_incomplete_unit_keeps_its_verification_gaps_and_continues(tmp_path, monkeypatch):
    state = {"cursor": A, "last_review": "history"}
    plan = _unit_plan([B, C])
    calls = []

    def invoke(cfg, stage, prompt):
        sha = json.loads((stage / "plan.json").read_text())["commits"][0]["sha"]
        calls.append(sha)
        if sha == B:
            return {**result([], "partial"), "verification_gaps": ["incomplete-unit gap"]}
        return result([C])

    monkeypatch.setattr(review, "invoke_agent", invoke)
    monkeypatch.setattr(review.time, "monotonic", lambda: 0)
    run = _unit_run(tmp_path, "run")
    receipt = {}
    review.review_commits(tmp_path, {"timeout_seconds": 1800, "max_units": 10},
                          run, plan, state, receipt, 1800)
    assert calls == [B, C]
    aggregate = json.loads((run / "result.json").read_text())
    assert "incomplete-unit gap" in aggregate["verification_gaps"]
    assert receipt["completed_commits"] == [C]
    assert json.loads((tmp_path / "state.json").read_text())["cursor"] == A


def test_concurrent_runs_cannot_share_cursor_lock(tmp_path):
    with run_lock(tmp_path):
        with pytest.raises(RuntimeError, match="another daily"):
            with run_lock(tmp_path):
                pytest.fail("lock admitted a concurrent writer")


def test_archive_export_ignore_does_not_remove_frozen_review_instructions(tmp_path):
    calls = []

    def git(*args):
        calls.append(args)
        if args == ("ls-tree", "-r", "--name-only", D):
            return "AGENTS.md\nCLAUDE.md\nsrc/AGENTS.md\nsrc/code.py"
        assert args[0] == "show" and args[1].startswith(D + ":")
        return "frozen development instructions"

    restore_review_instructions(git, D, tmp_path)
    assert (tmp_path / "AGENTS.md").read_text() == "frozen development instructions\n"
    assert (tmp_path / "src/AGENTS.md").is_file()
    assert not (tmp_path / "src/code.py").exists()
    assert len(calls) == 4


@pytest.mark.parametrize("installed", [False, True])
def test_daily_run_resumes_pending_repair_without_new_prs(tmp_path, monkeypatch, installed):
    import json
    installation = {
        "installed_at": "2026-11-03T05:16:41+00:00", "schedule": {"hour": 9, "minute": 17},
        "next_calendar_trigger": "2026-11-04T09:17:00+08:00",
    }
    installation_path = tmp_path / "installation.json"
    if installed:
        installation_path.write_text(json.dumps(installation))
    expected_trigger = "2026-11-05T09:17:00+08:00"
    monkeypatch.setattr(review, "next_calendar_trigger", lambda: expected_trigger)
    (tmp_path / "repository.git").mkdir()
    (tmp_path / "report.md").write_text("previous review")
    (tmp_path / "config.json").write_text(json.dumps({
        "git": "git", "repository_url": "unused", "repository": "owner/repo", "max_units": 3,
        "pull_requests_enabled": False, "comments_enabled": False, "release_enabled": False,
        "timeout_seconds": 1800, "repair_enabled": True,
    }))
    (tmp_path / "state.json").write_text(json.dumps({"cursor": A, "last_review": str(tmp_path / "report.md")}))
    def command(argv, **kwargs):
        if "fetch" in argv:
            return ""
        if "rev-parse" in argv or argv[-3:] == ["rev-list", "--first-parent", A]:
            return A
        if "rev-list" in argv:
            return ""
        raise AssertionError(argv)
    monkeypatch.setattr(review, "command", command)
    observed = []
    def resume(root, config, run, deadline, invoke, *, revalidate_issue=None):
        assert callable(revalidate_issue)
        observed.append(root)
        return {"status": "awaiting_delivery_authorization", "id": "existing"}
    monkeypatch.setattr(review.repair, "run_repairs", resume)
    receipt = review.run_once(tmp_path)
    assert receipt["status"] == "no_changes"
    assert receipt["repair"]["status"] == "awaiting_delivery_authorization"
    assert observed == [tmp_path]
    assert json.loads((tmp_path / "state.json").read_text())["cursor"] == A
    assert json.loads((tmp_path / "last-run.json").read_text()) == receipt
    if installed:
        assert json.loads(installation_path.read_text()) == {**installation, "next_calendar_trigger": expected_trigger}
    else:
        assert not installation_path.exists()


@pytest.mark.parametrize("missing_evidence", [False, True])
@pytest.mark.parametrize("max_units", [3, 10])
def test_daily_entry_persists_findings_before_cursor_with_real_git(tmp_path, monkeypatch, missing_evidence, max_units):
    import json
    import subprocess
    import sys

    source = tmp_path / "source"
    source.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    git("init", "-q", "-b", "main")
    (source / "AGENTS.md").write_text("Frozen fixture instructions\n")
    (source / ".gitattributes").write_text("AGENTS.md export-ignore\n")
    (source / "example.py").write_text("value = 1\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture base")
    base = git("rev-parse", "HEAD")
    (source / "example.py").write_text("value = 2\n")
    git("add", "example.py")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture change")
    target = git("rev-parse", "HEAD")

    root = tmp_path / "state"
    root.mkdir()
    previous = root / "previous.md"
    previous.write_text("previous review\n")
    (root / "policy.md").write_text("Fixture review policy\n")
    (root / "state.json").write_text(json.dumps({"cursor": base, "last_review": str(previous)}))
    unrelated = root / "repairs/unrelated/task.json"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text('{"status": "blocked", "finding": {"key": "unrelated"}}\n')
    unrelated_before = unrelated.read_bytes()
    finding = {
        "key": "example:value", "title": "Fixture value differs", "commit": target,
        "owner_path": "example.py", "failure_scenario": "read value",
        "expected": "1", "actual": "2", "evidence_log": "probe.log",
        "fix_scope": ["example.py", "tests/test_example.py"],
    }
    payload = {**result([target], "complete"), "confirmed_findings": [finding]}
    agent = tmp_path / "model-client"
    agent.write_text(
        f"#!{Path(sys.executable).resolve()}\n"
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "assert args[:4] == ['exec', '--ephemeral', '--ignore-user-config', '--skip-git-repo-check']\n"
        "assert args[args.index('--sandbox') + 1] == 'workspace-write'\n"
        "assert 'sandbox_workspace_write.network_access=false' in args\n"
        "assert 'sandbox_workspace_write.writable_roots=[]' in args\n"
        "work = pathlib.Path(args[args.index('--cd') + 1])\n"
        "plan = json.loads((work.parent / 'plan.json').read_text())\n"
        f"assert plan['cursor'] == {base!r} and plan['target'] == {target!r}\n"
        "assert (work.parents[3] / 'source/AGENTS.md').read_text() == 'Frozen fixture instructions\\n'\n"
        "prompt = sys.stdin.read()\n"
        "assert '禁止修业务代码' in prompt\n"
        f"assert '按序最多{max_units}个主线单元' in prompt\n"
        + ("" if missing_evidence else "(work / 'probe.log').write_text('expected=1 actual=2\\n')\n")
        + f"pathlib.Path(args[args.index('--output-last-message') + 1]).write_text({json.dumps(payload)!r})\n"
    )
    agent.chmod(0o700)
    (root / "config.json").write_text(json.dumps({
        "git": "git", "gh": "github-client", "codex": str(agent),
        "repository_url": str(source), "pull_requests_enabled": False, "comments_enabled": False, "release_enabled": False, "repository": "fixture/repo", "max_units": max_units,
        "timeout_seconds": 180, "repair_enabled": False,
        "model": "fixture", "model_base_url": "http://fixture.invalid",
        "model_catalog": str(root / "catalog.json"),
    }))

    original_command, original_write = review.command, review.write_json
    calls, forbidden, durable_at_advance = [], [], []
    responses = {
        ("github-client", "api", f"repos/fixture/repo/commits/{target}/pulls"):
            [{"number": 1, "merge_commit_sha": target}],
        ("github-client", "pr", "view", "1", "--repo", "fixture/repo", "--json",
         "headRefOid,mergeCommit,reviews,statusCheckRollup"):
            {"headRefOid": target, "mergeCommit": {"oid": target}, "reviews": [], "statusCheckRollup": []},
        ("github-client", "issue", "list", "--repo", "fixture/repo", "--state", "all", "--limit", "100",
         "--json", "number,title,state,url"): [],
    }

    def external_clients(argv, **kwargs):
        calls.append(tuple(argv))
        if tuple(argv) in responses:
            return json.dumps(responses[tuple(argv)])
        if argv[0] == "git" and not {"push", "commit", "merge", "reset", "clean"}.intersection(argv[1:]):
            return original_command(argv, **kwargs)
        forbidden.append(tuple(argv))
        raise AssertionError(f"forbidden external call: {argv}")

    def observe_cursor(path, value):
        if path == root / "state.json":
            records = [json.loads(p.read_text()) for p in (root / "repairs").glob("*/task.json")]
            durable = [item for item in records if item.get("base_sha") == target]
            assert len(durable) == 1 and durable[0]["finding"] == finding
            assert Path(durable[0]["evidence"]).read_text() == "expected=1 actual=2\n"
            durable_at_advance.append(value["cursor"])
        return original_write(path, value)

    monkeypatch.setattr(review, "command", external_clients)
    monkeypatch.setattr(review, "write_json", observe_cursor)
    if missing_evidence:
        with pytest.raises(ValueError, match="durable reproduction evidence"):
            review.run_once(root)
    else:
        receipt = review.run_once(root)
        assert receipt["status"] == "complete"
        assert len(receipt["repair_tasks"]) == 1
        plan = json.loads((Path(receipt["run_dir"]) / "plan.json").read_text())
        assert plan["commits"][0]["pull_requests"][0]["review_evidence"]["headRefOid"] == target
        assert (Path(receipt["run_dir"]) / "report.md").is_file()
    assert json.loads((root / "state.json").read_text())["cursor"] == (base if missing_evidence else target)
    assert durable_at_advance == ([] if missing_evidence else [target])
    assert unrelated.read_bytes() == unrelated_before
    assert len(list((root / "repairs").glob("*/task.json"))) == (1 if missing_evidence else 2)
    assert [call for call in calls if call[0] == "github-client"] == list(responses)
    assert forbidden == []
    assert git("status", "--porcelain") == ""


def test_model_execution_timeout_remains_resumable(tmp_path, monkeypatch):
    import subprocess

    class TimedOutModel:
        pid = 12345
        returncode = -15

        def __init__(self, *args, **kwargs):
            pass

        def communicate(self, prompt, timeout):
            raise subprocess.TimeoutExpired("model", timeout)

        def wait(self, timeout):
            return -15

    monkeypatch.setattr(review.subprocess, "Popen", TimedOutModel)
    monkeypatch.setattr(review.os, "killpg", lambda *_: None)
    monkeypatch.setattr(review, "agent_command", lambda *args, **kwargs: ["unused"])
    stage = tmp_path / "stage"
    with pytest.raises(review.repair.AgentTimeout, match="agent_no_output") as error:
        review.invoke_agent({"timeout_seconds": 1}, stage, "read only")
    diagnostics = json.loads((stage / "agent-diagnostics.json").read_text())
    assert diagnostics["failure_kind"] == "agent_no_output"
    assert diagnostics["model_output_events"] == 0
    assert diagnostics["timeout_seconds"] == 1
    assert error.value.diagnostics == diagnostics


def test_only_thread_and_turn_started_events_count_as_no_output(tmp_path, monkeypatch):
    import subprocess

    class SilentModel:
        pid = 12347
        returncode = -15

        def __init__(self, *args, stdout=None, **kwargs):
            stdout.write('{"type":"thread.started"}\n')
            stdout.write('{"type":"turn.started"}\n')
            stdout.flush()

        def communicate(self, prompt, timeout):
            raise subprocess.TimeoutExpired("model", timeout)

        def wait(self, timeout):
            return -15

    monkeypatch.setattr(review.subprocess, "Popen", SilentModel)
    monkeypatch.setattr(review.os, "killpg", lambda *_: None)
    monkeypatch.setattr(review, "agent_command", lambda *args, **kwargs: ["unused"])
    stage = tmp_path / "stage"
    with pytest.raises(review.repair.AgentTimeout, match="agent_no_output"):
        review.invoke_agent({"timeout_seconds": 1}, stage, "read only")
    diagnostics = json.loads((stage / "agent-diagnostics.json").read_text())
    assert diagnostics["failure_kind"] == "agent_no_output"
    assert diagnostics["agent_jsonl_lines"] == 2
    assert diagnostics["event_types"] == {"thread.started": 1, "turn.started": 1}
    assert diagnostics["model_output_events"] == 0


def test_slow_agent_with_output_is_not_misclassified_as_no_output(tmp_path, monkeypatch):
    import subprocess

    class SlowModel:
        pid = 12346
        returncode = -15

        def __init__(self, *args, stdout=None, **kwargs):
            stdout.write('{"type":"thread.started"}\n')
            stdout.write('{"type":"turn.started"}\n')
            stdout.write('{"type":"item.started","item":{"type":"command_execution"}}\n')
            stdout.flush()

        def communicate(self, prompt, timeout):
            raise subprocess.TimeoutExpired("model", timeout)

        def wait(self, timeout):
            return -15

    monkeypatch.setattr(review.subprocess, "Popen", SlowModel)
    monkeypatch.setattr(review.os, "killpg", lambda *_: None)
    monkeypatch.setattr(review, "agent_command", lambda *args, **kwargs: ["unused"])
    stage = tmp_path / "stage"
    with pytest.raises(review.repair.AgentTimeout, match="unit_timeout"):
        review.invoke_agent({"timeout_seconds": 1}, stage, "read only")
    diagnostics = json.loads((stage / "agent-diagnostics.json").read_text())
    assert diagnostics["failure_kind"] == "unit_timeout"
    assert diagnostics["model_output_events"] == 1
    assert diagnostics["event_types"]["item.started"] == 1
    assert diagnostics["last_event"] == {"type": "item.started", "item_type": "command_execution"}


def test_agent_writes_only_run_workspace_without_network_or_approval():
    argv = agent_command(
        {"codex": "/test/codex", "model": "test", "model_base_url": "http://localhost", "model_catalog": "/catalog"},
        Path("/run/work"), Path("/run/schema"), Path("/run/result"),
    )
    assert argv[argv.index("--sandbox") + 1] == "workspace-write"
    assert argv[argv.index("--cd") + 1] == "/run/work"
    assert "sandbox_workspace_write.network_access=false" in argv
    assert "sandbox_workspace_write.writable_roots=[]" in argv
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv
    assert '--add-dir' not in argv
    assert '--ignore-user-config' in argv
    assert 'approval_policy="never"' in argv


def test_review_prompt_defines_severity_gate_and_fix_scope_completeness(tmp_path):
    text = review.review_prompt(
        tmp_path, tmp_path / "run",
        {"cursor": "a" * 40, "target": "b" * 40, "timeout_seconds": 600, "commits": []},
        max_units=10,
    )
    assert "[P0]" in text and "[P3]" in text
    assert "仅 P0–P2" in text
    assert "tests/*.py" in text
    assert "docs/DEPENDENCY_GRAPH.md" in text
    assert "本阶段硬超时为600秒" in text and "不是额外30分钟" in text


def test_cleanup_retention_slims_old_runs_but_preserves_all_repair_work_and_evidence(tmp_path):
    root = tmp_path / "code-health-review"
    runs = root / "runs"
    for name in ("20261101T010000Z-1", "20261102T010000Z-2", "20261103T010000Z-3"):
        run_dir = runs / name
        (run_dir / "source").mkdir(parents=True)
        (run_dir / "source/app.py").write_text("x = 1\n")
        (run_dir / "source.tar").write_bytes(b"tar")
        (run_dir / "work/shards/001").mkdir(parents=True)
        (run_dir / "work/shards/001/agent.jsonl").write_text("{}\n")
        (run_dir / "report.md").write_text("# report\n")
        (run_dir / "receipt.json").write_text("{}\n")

    # Protected evidence inside oldest run + self-referencing symlink loop
    oldest = runs / "20261101T010000Z-1"
    protected_ev = oldest / "work/shards/001/repro.log"
    protected_ev.write_text("failure evidence\n")
    loop_link = oldest / "work/shards/001/loop.sqlite3"
    loop_link.symlink_to(loop_link)

    # Repairs: one pending (referencing protected_ev), one source_closed (with worktree), one merged (with worktree)
    pending_dir = root / "repairs/pending01"
    (pending_dir / "worktree").mkdir(parents=True)
    (pending_dir / "worktree/keep.py").write_text("keep\n")
    (pending_dir / "task.json").write_text(json.dumps({
        "id": "pending01", "status": "pending", "evidence": str(protected_ev),
    }))
    closed_dir = root / "repairs/closed01"
    (closed_dir / "worktree").mkdir(parents=True)
    (closed_dir / "worktree/old.py").write_text("old\n")
    (closed_dir / "attempt/agent.jsonl").parent.mkdir(parents=True)
    (closed_dir / "attempt/agent.jsonl").write_text("{}\n")
    closed_evidence = oldest / "work/shards/001/closed.log"
    closed_evidence.write_text("closed source evidence\n")
    (closed_dir / "task.json").write_text(json.dumps({
        "id": "closed01", "status": "source_closed", "evidence": str(closed_evidence),
    }))
    merged_dir = root / "repairs/merged01"
    (merged_dir / "worktree").mkdir(parents=True)
    merged_evidence = oldest / "work/shards/001/merged.log"
    merged_evidence.write_text("merge evidence\n")
    (merged_dir / "task.json").write_text(json.dumps({
        "id": "merged01", "status": "merged", "related_evidence": [str(merged_evidence)],
    }))

    summary = review.cleanup_retention(root, {"retention_keep_runs": 1}, current_run=runs / "20261103T010000Z-3")
    assert summary == {
        "status": "complete", "keep_runs": 1, "slimmed_runs": 2,
        "cleaned_worktrees": 0, "protected_evidence": 3,
    }
    # Latest run stays intact
    assert (runs / "20261103T010000Z-3/source/app.py").is_file()
    assert (runs / "20261103T010000Z-3/work/shards/001/agent.jsonl").is_file()
    # Older runs slimmed, reports preserved, protected evidence preserved, symlink loop removed
    assert not (oldest / "source").exists() and not (oldest / "source.tar").exists()
    assert (oldest / "report.md").is_file() and (oldest / "receipt.json").is_file()
    assert protected_ev.is_file() and not (oldest / "work/shards/001/agent.jsonl").exists()
    assert not loop_link.exists() and not loop_link.is_symlink()
    assert not (runs / "20261102T010000Z-2/work").exists()
    # A terminal task label does not authorize deleting repair work or its audit trail.
    assert (pending_dir / "worktree/keep.py").is_file()
    assert (closed_dir / "worktree/old.py").read_text() == "old\n"
    assert (closed_dir / "task.json").is_file() and closed_evidence.is_file()
    assert (closed_dir / "attempt/agent.jsonl").read_text() == "{}\n"
    assert (merged_dir / "worktree").is_dir() and (merged_dir / "task.json").is_file()
    assert merged_evidence.is_file()


@pytest.mark.parametrize("status", ["source_closed", "merged"])
@pytest.mark.parametrize("work_state", ["clean", "modified", "staged", "untracked", "unmerged", "locked"])
def test_cleanup_retention_does_not_own_real_repair_worktree_removal(tmp_path, status, work_state):
    source = tmp_path / "source"
    source.mkdir()

    def git(path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()

    git(source, "init", "-q", "-b", "main")
    (source / "app.py").write_text("original\n")
    git(source, "add", "app.py")
    git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
    root = tmp_path / "state"
    root.mkdir()
    mirror = root / "repository.git"
    subprocess.run(["git", "clone", "--quiet", "--mirror", str(source), str(mirror)], check=True)
    folder = root / "repairs/task01"
    folder.mkdir(parents=True)
    tree = folder / "worktree"
    git(mirror, "worktree", "add", "-q", "-b", "repair/task01", str(tree), "main")
    if work_state in {"modified", "staged", "unmerged"}:
        (tree / "app.py").write_text("private repair\n")
        if work_state in {"staged", "unmerged"}:
            git(tree, "add", "app.py")
        if work_state == "unmerged":
            git(tree, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "private repair")
    elif work_state == "untracked":
        (tree / "notes.txt").write_text("unsaved repair notes\n")
    elif work_state == "locked":
        git(mirror, "worktree", "lock", "--reason", "active owner", str(tree))
    task_path = folder / "task.json"
    task_path.write_text(json.dumps({"id": "task01", "status": status, "worktree": str(tree), "branch": "repair/task01"}))
    task_bytes = task_path.read_bytes()
    log = folder / "attempt/agent.jsonl"
    log.parent.mkdir()
    log.write_text('{"repair": "evidence"}\n')
    registry = git(mirror, "worktree", "list", "--porcelain")
    head = git(tree, "rev-parse", "HEAD")
    dirty = git(tree, "status", "--porcelain=v1", "--untracked-files=all")
    content = {p.name: p.read_bytes() for p in tree.iterdir() if p.name != ".git"}

    summary = review.cleanup_retention(root, {})

    assert tree.is_dir() and (tree / ".git").is_file()
    assert git(mirror, "worktree", "list", "--porcelain") == registry
    assert git(tree, "rev-parse", "HEAD") == head
    assert git(tree, "status", "--porcelain=v1", "--untracked-files=all") == dirty
    assert {p.name: p.read_bytes() for p in tree.iterdir() if p.name != ".git"} == content
    assert task_path.read_bytes() == task_bytes
    assert log.read_text() == '{"repair": "evidence"}\n'
    assert summary["cleaned_worktrees"] == 0


def test_cleanup_retention_respects_disabled_flag(tmp_path):
    root = tmp_path / "code-health-review"
    old_run = root / "runs/20261101T010000Z-1"
    (old_run / "source").mkdir(parents=True)
    assert review.cleanup_retention(root, {"retention_cleanup_enabled": False}) == {"status": "disabled"}
    assert (old_run / "source").is_dir()


def test_restore_review_source_materializes_export_ignored_tests_and_lessons(tmp_path):
    source = tmp_path / "repo"
    (source / "tests").mkdir(parents=True)
    (source / ".gitattributes").write_text("/* export-ignore\n/src -export-ignore\n")
    (source / "src").mkdir()
    (source / "src/app.py").write_text("x = 1\n")
    (source / "tests/test_app.py").write_text("def test_x():\n    assert True\n")
    (source / "LESSONS.md").write_text("# Lessons\n")
    subprocess.run(["git", "-C", str(source), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.name=Test", "-c", "user.email=t@e.invalid",
                    "commit", "-qm", "init"], check=True)
    target = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "clone", "--quiet", "--mirror", str(source), str(mirror)], check=True)

    run = tmp_path / "run"
    extracted = run / "source"
    extracted.mkdir(parents=True)
    archive = run / "source.tar"
    subprocess.run(["git", "--git-dir", str(mirror), "archive", "--format=tar", "-o", str(archive), target], check=True)
    import tarfile
    with tarfile.open(archive) as bundle:
        bundle.extractall(extracted, filter="data")
    assert not (extracted / "tests/test_app.py").exists()
    assert not (extracted / "LESSONS.md").exists()

    review.restore_review_source({"git": "git"}, mirror, target, extracted, time.monotonic() + 60)
    assert (extracted / "tests/test_app.py").is_file()
    assert (extracted / "LESSONS.md").is_file()
    assert not (run / "review-source.index").exists()


def test_early_delivery_runs_when_published_repair_pr_exists_and_updates_summary(backfill_environment, monkeypatch):
    root, config, _, _, git = backfill_environment
    config.update({"repair_enabled": True, "repair_delivery_enabled": True, "issues_enabled": False,
                   "pull_requests_enabled": True, "comments_enabled": True, "timeout_seconds": 15000})
    review.write_json(root / "config.json", config)
    review.write_json(root / "state.json", {"cursor": git("rev-parse", "HEAD"), "last_review": str(root / "previous.md")})
    task_dir = root / "repairs" / ("a" * 16)
    task_dir.mkdir(parents=True)
    review.write_json(task_dir / "task.json", {
        "id": "a" * 16, "status": "awaiting_delivery_authorization",
        "finding": {"key": "demo:published", "fix_scope": ["src/demo.py"]},
        "delivery": {"pr_url": "https://github.com/fixture/repo/pull/88", "head": "b" * 40},
    })
    order = []
    def fake_deliver(r, cfg, run, deadline, **kwargs):
        order.append("deliver")
        if len(order) == 1:
            return {"processed": ["a" * 16], "results": [{"id": "a" * 16, "status": "rebased"}],
                    "prs": [], "merged": [], "closed": [], "manual_todo": []}
        return {key: [] for key in ("results", "processed", "prs", "merged", "closed", "manual_todo")}
    def fake_prs(*args, **kwargs):
        order.append("pull_requests")
        return {"status": "complete", "reviewed": [88, 89], "pending": [],
                "results": [{"number": 88, "status": "merged"}, {"number": 89, "status": "awaiting_human_merge"}]}
    monkeypatch.setattr(review.repair, "deliver_repairs", fake_deliver)
    monkeypatch.setattr(review.repair, "run_repairs", lambda *a, **k: {"inventory": {}})
    monkeypatch.setattr(review.pull_requests, "process_pull_requests", fake_prs)
    monkeypatch.setattr(review.delivery, "process_delivery", lambda *a, **k: {
        "status": "complete", "comments": [], "comments_skipped": [{"kind": "issue", "number": 12}], "errors": []})
    monkeypatch.setattr(review, "invoke_agent", lambda *a, **k: {
        "outcome": "complete", "completed_commits": [], "verification_gaps": [],
        "confirmed_findings": [], "report_markdown": BACKFILL_REPORT})

    receipt = review.run_once(root)
    assert order[0] == "deliver" and "pull_requests" in order and order.index("deliver") < order.index("pull_requests")
    summary = receipt["daily_summary"]
    assert summary["rebased"] == ["a" * 16]
    assert summary["pull_requests_merged"] == [88]
    assert summary["awaiting_human_merge"] == [89]
    assert len(summary["skipped_duplicate_replies"]) == 1
