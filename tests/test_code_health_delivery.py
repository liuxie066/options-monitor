from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from scripts import code_health_delivery as delivery
from scripts import code_health_issues as issues
from scripts import code_health_pull_requests as prs
from scripts import code_health_repair as repair
from scripts import code_health_review as review
from src.application import plugin_release
from test_code_health_issues import process, response
from test_code_health_pull_requests import git, passing_checks, repository as pr_repository  # noqa: F401
from test_code_health_review_shards import commit_review_run  # noqa: F401


A, B, C = [letter * 40 for letter in "abc"]


@pytest.mark.parametrize(("decision", "service", "outcome", "disposition"), [
    ("not_worthwhile", False, "not_worthwhile", "reply"),
    ("needs_decision", False, "needs_decision", "needs_decision"),
    ("worthwhile", True, "needs_decision", "needs_decision"),
    ("not_worthwhile", True, "needs_decision", "needs_decision"),
])
def test_confirmed_reproduction_is_not_automatic_repair_admission(tmp_path, decision, service, outcome, disposition):
    payload = response(outcome="confirmed", triage={"decision": decision,
        "reason": "Maintenance cost exceeds the value, or a product decision is needed.", "third_party_service": service})
    result = process(tmp_path, payload)
    record = issues.read_state(tmp_path)["issues"]["1"]
    assert result["reviewed"] == [1] and result["repair_tasks"] == []
    assert record["outcome"] == outcome and record["disposition"] == disposition
    assert record["review_outcome"] == "confirmed"
    assert not list((tmp_path / "repairs").glob("*/task.json"))


def test_missing_value_triage_cannot_grandfather_an_old_confirmation(tmp_path):
    payload = response(outcome="confirmed")
    del payload["reviews"][0]["triage"]
    assert process(tmp_path, payload)["reviewed"] == []
    previous = {"target": A, "input_digest": "old", "outcome": "confirmed", "reviewed_at": "2026-11-01"}
    assert issues.completed_review(previous, A, "old") is None


def test_defaults_and_independent_capacity_preserve_existing_allocations():
    config = review.runtime_config({"issues_enabled": True, "repair_enabled": True})
    assert {key: config[key] for key in ("pull_requests_enabled", "comments_enabled", "release_enabled",
                                        "pull_request_merge_enabled", "pull_request_close_enabled")} == {
        "pull_requests_enabled": True, "comments_enabled": True, "release_enabled": True,
        "pull_request_merge_enabled": True, "pull_request_close_enabled": False}
    assert config["max_repairs"] == 3 and config["max_pull_requests"] == 3
    assert review.phase_budgets(config) == {"total": 15000, "review": 6600, "issues": 3600,
                                          "repair_reserved": 1800, "pull_requests": 1800, "delivery": 1200}
    for total in (12000, 14000):
        with pytest.raises(ValueError, match="increase timeout_seconds"):
            review.phase_budgets({**config, "timeout_seconds": total})
    disabled = review.phase_budgets({**config, "pull_requests_enabled": False, "comments_enabled": False,
                                     "release_enabled": False, "timeout_seconds": 12000})
    assert disabled["review"] == 6600 and disabled["issues"] == 3600 and disabled["repair_reserved"] == 1800
    smoke = review.phase_budgets(config, smoke=True)
    assert all(smoke[key] == 0 for key in ("issues", "repair_reserved", "pull_requests", "delivery"))


@pytest.mark.parametrize("key", ["comments_enabled", "release_enabled", "pull_requests_enabled", "pull_request_merge_enabled"])
def test_write_and_pr_switches_reject_truthy_non_booleans(key):
    with pytest.raises(ValueError, match="must be a boolean"):
        review.runtime_config({key: "false"})


def test_pr_close_switch_cannot_authorize_closing_any_pr():
    with pytest.raises(ValueError, match="per-PR human decision"):
        review.runtime_config({"pull_request_close_enabled": True})


def test_phase_carryover_moves_unused_budget_forward_but_protects_reserves(commit_review_run, monkeypatch):
    root, _, clock = commit_review_run
    config = json.loads((root / "config.json").read_text())
    config.update({"timeout_seconds": 15000, "pull_requests_enabled": True, "comments_enabled": True,
                   "release_enabled": True, "issues_enabled": True, "repair_enabled": True,
                   "review_budget_seconds": 6600, "issue_timeout_seconds": 3600})
    review.write_json(root / "config.json", config)
    seen = []
    def agent(config, stage, prompt):
        plan = json.loads((stage / "plan.json").read_text())
        clock[0] += 1
        return {"outcome": "complete", "completed_commits": [plan["commits"][0]["sha"]],
                "report_markdown": "审查每个逻辑并记录完整复核和测试证据。" * 20,
                "verification_gaps": [], "confirmed_findings": []}
    def plan(root, config, target, command, *, deadline, hydrate):
        seen.append(("issues", deadline - clock[0]))
        clock[0] += 3600
        return {"issues": [], "target": target, "issue_inputs": {}}
    def intake(*args, **kwargs):
        return {"status": "no_eligible_issues", "reviewed": []}
    def pull(root, config, run, deadline, invoke, *, command):
        seen.append(("pr", deadline - clock[0]))
        clock[0] += 1800
        raise TimeoutError("PR stage used only its own budget")
    def fix(root, config, run, source, target, plan, status, deadline):
        seen.append(("repair", deadline - clock[0]))
        clock[0] = deadline
        return {"inventory": {}}
    def deliver(root, config, run, deadline, invoke, **kwargs):
        seen.append(("delivery", deadline - clock[0]))
        return {"status": "complete"}
    monkeypatch.setattr(review, "invoke_agent", agent)
    monkeypatch.setattr(issues, "plan_issues", plan)
    monkeypatch.setattr(issues, "process_issues", intake)
    monkeypatch.setattr(prs, "process_pull_requests", pull)
    monkeypatch.setattr(review, "run_repair_phase", fix)
    monkeypatch.setattr(delivery, "process_delivery", deliver)
    receipt = review.run_once(root)
    # Review finishes four units in four clock ticks, so 6596 of its 6600 seconds flow to
    # issues and then, because intake finishes before its augmented deadline, to PRs.
    assert seen[:2] == [("issues", 3600 + 6596), ("pr", 1800 + 6596)]
    assert seen[2][0] == "repair" and seen[2][1] >= 1800
    assert seen[3] == ("delivery", 1200)
    assert receipt["pull_requests"]["status"] == "pending"
    assert receipt["daily_summary"]["reviewed_commits"] == 4


def test_unused_review_budget_flows_to_prs_when_issues_are_disabled(commit_review_run, monkeypatch):
    root, _, clock = commit_review_run
    config = json.loads((root / "config.json").read_text())
    config.update({"timeout_seconds": 15000, "pull_requests_enabled": True, "comments_enabled": True,
                   "release_enabled": True, "issues_enabled": False, "repair_enabled": True,
                   "review_budget_seconds": 6600})
    review.write_json(root / "config.json", config)
    seen = []
    def agent(config, stage, prompt):
        plan = json.loads((stage / "plan.json").read_text())
        clock[0] += 1
        return {"outcome": "complete", "completed_commits": [plan["commits"][0]["sha"]],
                "report_markdown": "审查每个逻辑并记录完整复核和测试证据。" * 20,
                "verification_gaps": [], "confirmed_findings": []}
    def pull(root, config, run, deadline, invoke, *, command):
        seen.append(("pr", deadline - clock[0]))
        raise TimeoutError("PR stage used only its own budget")
    def fix(root, config, run, source, target, plan, status, deadline):
        seen.append(("repair", deadline - clock[0]))
        return {"inventory": {}}
    def deliver(root, config, run, deadline, invoke, **kwargs):
        seen.append(("delivery", deadline - clock[0]))
        return {"status": "complete"}
    monkeypatch.setattr(review, "invoke_agent", agent)
    monkeypatch.setattr(prs, "process_pull_requests", pull)
    monkeypatch.setattr(review, "run_repair_phase", fix)
    monkeypatch.setattr(delivery, "process_delivery", deliver)
    review.run_once(root)
    # Review leaves 6596 seconds unused and there is no issue stage to absorb them.
    assert seen[0] == ("pr", 1800 + 6596)


def test_pull_request_agent_no_output_skips_repair_and_delivery(commit_review_run, monkeypatch):
    root, _, clock = commit_review_run
    config = json.loads((root / "config.json").read_text())
    config.update({"timeout_seconds": 15000, "pull_requests_enabled": True, "comments_enabled": True,
                   "release_enabled": True, "issues_enabled": True, "repair_enabled": True,
                   "review_budget_seconds": 6600, "issue_timeout_seconds": 3600})
    review.write_json(root / "config.json", config)
    calls = []
    def agent(config, stage, prompt):
        plan = json.loads((stage / "plan.json").read_text())
        clock[0] += 1
        return {"outcome": "complete", "completed_commits": [plan["commits"][0]["sha"]],
                "report_markdown": "审查每个逻辑并记录完整复核和测试证据。" * 20,
                "verification_gaps": [], "confirmed_findings": []}
    def intake(*args, **kwargs):
        return {"issues": [], "target": "fixture", "issue_inputs": {}}
    def pull(*args, **kwargs):
        calls.append("pull_requests")
        return {"status": "partial", "reviewed": [1], "pending": [1, 2], "results": [],
                "agent_unavailable": {"pr": 1, "reason": "no output",
                                      "diagnostics": {"failure_kind": "agent_no_output"}}}
    def fix(*args, **kwargs):
        calls.append("repair")
        return {"inventory": {}}
    def deliver(*args, **kwargs):
        calls.append("delivery")
        return {"status": "complete"}
    monkeypatch.setattr(review, "invoke_agent", agent)
    monkeypatch.setattr(issues, "plan_issues", intake)
    monkeypatch.setattr(issues, "process_issues",
                        lambda *args, **kwargs: {"status": "no_eligible_issues", "reviewed": []})
    monkeypatch.setattr(prs, "process_pull_requests", pull)
    monkeypatch.setattr(review, "run_repair_phase", fix)
    monkeypatch.setattr(delivery, "process_delivery", deliver)
    receipt = review.run_once(root)
    assert calls == ["pull_requests"]
    assert receipt["repair"]["status"] == "skipped"
    assert receipt["delivery"]["status"] == "skipped"
    assert receipt["daily_summary"]["agent_unavailable"]["pr"] == 1
    assert "模型无输出" in (Path(receipt["run_dir"]) / "report.md").read_text()


def test_repair_agent_no_output_skips_delivery_and_is_reported(commit_review_run, monkeypatch):
    root, _, clock = commit_review_run
    config = json.loads((root / "config.json").read_text())
    config.update({"timeout_seconds": 15000, "pull_requests_enabled": False, "comments_enabled": True,
                   "release_enabled": True, "issues_enabled": True, "repair_enabled": True,
                   "review_budget_seconds": 6600, "issue_timeout_seconds": 3600})
    review.write_json(root / "config.json", config)
    calls = []
    def agent(config, stage, prompt):
        plan = json.loads((stage / "plan.json").read_text())
        clock[0] += 1
        return {"outcome": "complete", "completed_commits": [plan["commits"][0]["sha"]],
                "report_markdown": "审查每个逻辑并记录完整复核和测试证据。" * 20,
                "verification_gaps": [], "confirmed_findings": []}
    def intake(*args, **kwargs):
        return {"issues": [], "target": "fixture", "issue_inputs": {}}
    def fix(*args, **kwargs):
        calls.append("repair")
        return {"status": "partial", "inventory": {},
                "agent_unavailable": {"task": "t", "reason": "issue #7 revalidation produced no model output",
                                      "diagnostics": {"failure_kind": "agent_no_output"}}}
    def deliver(*args, **kwargs):
        calls.append("delivery")
        return {"status": "complete"}
    monkeypatch.setattr(review, "invoke_agent", agent)
    monkeypatch.setattr(issues, "plan_issues", intake)
    monkeypatch.setattr(issues, "process_issues",
                        lambda *args, **kwargs: {"status": "no_eligible_issues", "reviewed": []})
    monkeypatch.setattr(review, "run_repair_phase", fix)
    monkeypatch.setattr(delivery, "process_delivery", deliver)
    receipt = review.run_once(root)
    assert calls == ["repair"]
    assert receipt["delivery"]["status"] == "skipped"
    assert receipt["daily_summary"]["agent_unavailable"]["task"] == "t"
    assert "模型无输出" in (Path(receipt["run_dir"]) / "report.md").read_text()


@pytest.fixture
def comment_transport(tmp_path):
    delivery.save_json(tmp_path / "issue-state.json", {"issues": {"7": {
        "triage": {"decision": "not_worthwhile"}, "reviewed_at": "2026-11-09"}}})
    config = {"gh": "gh-fixture", "repository": "fixture/repo"}
    comments, calls = [], []
    fail = {"after_post": False, "before_get": False}
    def command(argv, **kwargs):
        calls.append(argv)
        if fail["before_get"]:
            raise RuntimeError("temporary connection failure")
        if argv[1:] == ["api", "user"]:
            return json.dumps({"login": "owner"})
        if argv[1:3] == ["issue", "comment"]:
            body = Path(argv[argv.index("--body-file") + 1]).read_text()
            comment_id = 101 + len(comments)
            comments.append({"id": comment_id, "body": body, "user": {"login": "owner"},
                             "html_url": f"https://example.invalid/comment/{comment_id}"})
            if fail["after_post"]:
                raise TimeoutError("response lost after GitHub accepted the reply")
            return comments[-1]["html_url"]
        if "comments?" in argv[-1]:
            return json.dumps([comments])
        if argv[-1].endswith("/issues/7"):
            return json.dumps({"number": 7, "state": "open"})
        pytest.fail(str(argv))
    def send(**extra):
        return delivery.comment(tmp_path, config, tmp_path / "run", time.monotonic() + 30,
                                command, kind="issue", number=7, body="Not worthwhile: maintenance cost exceeds user benefit.", **extra)
    return tmp_path, config, comments, calls, fail, command, send


def test_comments_are_read_back_and_sent_once(comment_transport):
    root, _, rows, calls, _, _, send = comment_transport
    assert send()["status"] == "posted"
    assert send()["id"] == 101
    assert len(rows) == 1 and sum(call[1:3] == ["issue", "comment"] for call in calls) == 1
    assert issues.own_comment_ids(root, 7) == [101]
    assert not any("PATCH" in call or "close" in call for call in calls)


@pytest.mark.parametrize("failure", ["before_get", "after_post"])
def test_comment_failures_keep_outbox_and_recover_without_duplicates(comment_transport, failure):
    root, config, rows, calls, fail, command, send = comment_transport
    fail[failure] = True
    with pytest.raises((RuntimeError, TimeoutError)):
        send()
    assert next(iter(delivery.read_json(root / "comment-state.json", {}).values()))["status"] == "pending"
    fail[failure] = False
    result = delivery.process_delivery(root, {**config, "release_enabled": False}, root / "retry", time.monotonic() + 30,
                                      None, command=command, receipt={})
    assert not result["errors"] and len(rows) == 1
    assert sum(call[1:3] == ["issue", "comment"] for call in calls) == 1


def test_comments_cannot_target_an_unhandled_issue_or_pr(tmp_path):
    for kind in ("issue", "pr"):
        with pytest.raises(ValueError, match="only locally handled"):
            delivery.comment(tmp_path, {"repository": "fixture/repo"}, tmp_path, time.monotonic() + 30,
                             lambda *a, **k: pytest.fail("no GitHub access"), kind=kind, number=3, body="unhandled")


@pytest.fixture
def issue_closure_transport(comment_transport):
    root, config, comments, calls, fail, transport, _ = comment_transport
    config["release_enabled"] = False
    row = {"number": 7, "outcome": "not_worthwhile", "review_outcome": "not_worthwhile",
           "disposition": "reply", "reviewed_at": "2026-11-14",
           "triage": {"decision": "not_worthwhile", "third_party_service": False,
                      "reason": "The short duplicate logic is consistent; extraction costs exceed its benefit."}}
    remote_issue = {"number": 7, "html_url": "https://github.com/fixture/repo/issues/7",
                    "title": "fixture", "body": "original", "state": "open",
                    "assignees": [], "labels": [], "milestone": None}
    row.update(fingerprint_version=3, input_digest=issues.issue_input_digest(remote_issue, []))
    delivery.save_json(root / "issue-state.json", {"issues": {"7": row}})
    issue_run = root / "issues"
    issue_run.mkdir()
    summary = issues.summarize(issue_run, {"target": A, "issues": [{"number": 7}]}, {7: row}, {})
    receipt = {"issues": {"reviewed": [7], "run_dir": str(issue_run), "summary": summary}}
    remote = {"state": "open", "close_failure": None, "comment_failure": False,
              "issue": remote_issue, "prs": [], "timeline": []}

    def command(argv, **kwargs):
        if argv[1:3] == ["issue", "close"]:
            calls.append(argv)
            if remote["close_failure"] == "before":
                raise RuntimeError("closure temporarily unavailable")
            if remote["close_failure"] != "no_effect":
                remote["state"] = "closed"
            if remote["close_failure"] == "after":
                raise TimeoutError("closure response lost")
            return "closed"
        if argv[-1].endswith("/issues/7") and not fail["before_get"]:
            calls.append(argv)
            return json.dumps({**remote["issue"], "state": remote["state"]})
        if argv[-1].endswith("/timeline?per_page=100"):
            calls.append(argv)
            return json.dumps([remote["timeline"]])
        if argv[-1].endswith("/pulls?state=open&per_page=100"):
            calls.append(argv)
            return json.dumps([remote["prs"]])
        if "/pulls/" in argv[-1]:
            calls.append(argv)
            return json.dumps(next(row for row in remote["prs"] if str(row["number"]) == argv[-1].split("/")[-1]))
        if (argv[1:3] == ["issue", "comment"] and remote["comment_failure"]
                and (remote["comment_failure"] != "explanation" or comments)):
            calls.append(argv)
            raise RuntimeError("comment temporarily unavailable")
        result = transport(argv, **kwargs)
        if argv[1:3] == ["issue", "comment"] and len(comments) == 2 and remote.get("after_explanation"):
            remote["after_explanation"]()
        return result

    def run(*, reviewed=(7,)):
        receipt["issues"]["reviewed"] = list(reviewed)
        return delivery.process_delivery(root, config, root / "delivery", time.monotonic() + 30,
                                         lambda *args, **kwargs: pytest.fail("unexpected agent call"),
                                         command=command, receipt=receipt)

    return root, config, comments, calls, fail, remote, receipt, run


def test_not_worthwhile_closes_after_comments_and_updates_summary_once(issue_closure_transport):
    root, _, comments, calls, _, remote, receipt, run = issue_closure_transport
    result = run()
    assert result["status"] == "complete" and result["github_closed"] == [7] and not result["errors"]
    assert remote["state"] == "closed" and len(comments) == 2
    assert comments[0]["html_url"] in comments[1]["body"] and "按 not_worthwhile 分诊结论关闭" in comments[1]["body"]
    close_index = next(index for index, argv in enumerate(calls) if argv[1:3] == ["issue", "close"])
    assert sum(argv[1:3] == ["issue", "comment"] for argv in calls[:close_index]) == 2
    assert any("comments?" in call[-1] for call in calls[:close_index])
    assert calls[close_index][-2:] == ["--reason", "not planned"]
    assert receipt["issues"]["summary"]["github_closed"] == [7]
    for filename in ("summary.json", "close-recommendations.json", "receipt.json"):
        published = delivery.read_json(root / "issues" / filename, {})
        assert published.get("summary", published)["github_closed"] == [7]
    assert "GitHub 已确认关闭：#7" in (root / "issues/report.md").read_text()
    assert run(reviewed=[])["github_closed"] == []
    assert sum(argv[1:3] == ["issue", "close"] for argv in calls) == 1 and len(comments) == 2


def test_reopened_issue_is_not_reported_or_closed_again_from_an_old_marker(issue_closure_transport):
    _, _, comments, calls, _, remote, receipt, run = issue_closure_transport
    assert run()["github_closed"] == [7]
    remote["state"] = "open"
    receipt["issues"]["summary"]["github_closed"] = []  # A fresh run's issue summary.
    before = len(calls)
    assert run(reviewed=[])["github_closed"] == []
    assert receipt["issues"]["summary"]["github_closed"] == [] and remote["state"] == "open"
    assert len(calls) == before and len(comments) == 2


def test_externally_closed_issue_is_not_counted_as_a_loop_closure(issue_closure_transport):
    root, _, comments, calls, _, remote, _, run = issue_closure_transport
    remote["state"] = "closed"
    assert run()["github_closed"] == []
    assert not any(argv[1:3] == ["issue", "close"] for argv in calls) and len(comments) == 1
    assert delivery.read_json(root / "issues/summary.json", {})["github_closed"] == []


@pytest.mark.parametrize("review_outcome", [None, "blocked", "needs_decision"])
def test_unproven_or_blocked_review_cannot_close_a_not_worthwhile_record(issue_closure_transport, review_outcome):
    root, _, _, calls, _, remote, _, run = issue_closure_transport
    state = delivery.read_json(root / "issue-state.json", {})
    row = state["issues"]["7"]
    if review_outcome is None:
        row.pop("review_outcome")
        row.update(target=A, input_digest="legacy")
        assert issues.completed_review(row, A, "legacy") is None
        assert issues.completed_review({"completed_reviews": {issues.review_identity(A, "legacy"): row}}, A, "legacy") is None
    else:
        row["review_outcome"] = review_outcome
    delivery.save_json(root / "issue-state.json", state)
    assert run()["github_closed"] == [] and remote["state"] == "open"
    assert not any(argv[1:3] == ["issue", "close"] for argv in calls)


@pytest.mark.parametrize("lost_response", [False, True])
def test_not_worthwhile_comment_failure_does_not_close_and_retries_without_review(issue_closure_transport, lost_response):
    root, _, comments, calls, fail, remote, _, run = issue_closure_transport
    fail["after_post"] = lost_response
    remote["comment_failure"] = not lost_response
    result = run()
    assert result["status"] == "partial" and result["github_closed"] == [] and result["errors"]
    assert remote["state"] == "open" and not any(argv[1:3] == ["issue", "close"] for argv in calls)
    assert next(iter(delivery.read_json(root / "comment-state.json", {}).values()))["status"] == "pending"
    fail["after_post"] = remote["comment_failure"] = False
    assert run(reviewed=[])["github_closed"] == [7]
    assert len(comments) == 2 and remote["state"] == "closed"


def test_failed_closure_explanation_keeps_issue_open_and_retries(issue_closure_transport):
    root, _, comments, calls, _, remote, _, run = issue_closure_transport
    remote["comment_failure"] = "explanation"
    assert run()["errors"] and remote["state"] == "open" and len(comments) == 1
    assert not any(argv[1:3] == ["issue", "close"] for argv in calls)
    row = next(iter(delivery.read_json(root / "comment-state.json", {}).values()))
    assert row["close_status"] == "pending" and row["close_error"] and "close_requested_at" not in row
    remote["comment_failure"] = False
    assert run(reviewed=[])["github_closed"] == [7] and len(comments) == 2


@pytest.mark.parametrize("failure", ["before", "after", "no_effect"])
def test_not_worthwhile_close_failure_is_durable_and_reconciled(issue_closure_transport, failure):
    root, _, comments, calls, _, remote, _, run = issue_closure_transport
    remote["close_failure"] = failure
    result = run()
    assert result["status"] == "partial" and result["github_closed"] == []
    row = next(iter(delivery.read_json(root / "comment-state.json", {}).values()))
    assert row["status"] == "posted" and row["close_status"] == "pending" and row["close_error"]
    remote["close_failure"] = None
    assert run(reviewed=[])["github_closed"] == [7]
    row = next(iter(delivery.read_json(root / "comment-state.json", {}).values()))
    assert row["close_status"] == "closed" and "close_error" not in row and len(comments) == 2
    assert sum(argv[1:3] == ["issue", "close"] for argv in calls) == (1 if failure == "after" else 2)


@pytest.mark.parametrize(("outcome", "disposition", "decision", "service"), [
    ("needs_decision", "needs_decision", "needs_decision", False),
    ("needs_decision", "needs_decision", "not_worthwhile", True),
    ("blocked", "needs_decision", "not_worthwhile", False),
    ("already_fixed", "close_recommended", "worthwhile", False),
    ("not_reproduced", "close_recommended", "worthwhile", False),
])
def test_other_issue_outcomes_remain_open(issue_closure_transport, outcome, disposition, decision, service):
    root, _, comments, calls, _, remote, _, run = issue_closure_transport
    state = delivery.read_json(root / "issue-state.json", {})
    row = state["issues"]["7"]
    row.update(outcome=outcome, disposition=disposition)
    row["triage"].update(decision=decision, third_party_service=service)
    delivery.save_json(root / "issue-state.json", state)
    assert run()["github_closed"] == [] and remote["state"] == "open" and len(comments) == 1
    assert not any(argv[1:3] == ["issue", "close"] for argv in calls)


def test_disabled_comments_prevent_not_worthwhile_closure(issue_closure_transport):
    _, config, comments, calls, _, remote, _, run = issue_closure_transport
    config["comments_enabled"] = False
    assert run()["github_closed"] == [] and remote["state"] == "open"
    assert not comments and not calls


@pytest.mark.parametrize("outcome", ["blocked", "needs_decision"])
def test_not_worthwhile_does_not_override_a_blocked_or_undecided_review(tmp_path, outcome):
    payload = response(outcome=outcome, triage={"decision": "not_worthwhile", "reason": "Requires a decision.",
                                              "third_party_service": False})
    assert process(tmp_path, payload)["reviewed"] == [1]
    row = issues.read_state(tmp_path)["issues"]["1"]
    assert row["outcome"] == outcome and row["disposition"] == "needs_decision"


def test_own_replies_do_not_invalidate_issue_but_real_feedback_does():
    issue = {"number": 1, "title": "Bug", "body": "Original", "state": "open", "updated_at": "before", "comments": 0}
    before = issues.issue_input_digest(issue, [])
    changed = {**issue, "updated_at": "after", "comments": 1}
    own = [{"id": 100, "body": "owned reply"}]
    assert issues.issue_input_digest(changed, [], own, ignored_comment_ids=[100]) == before
    assert issues.issue_input_digest(changed, [], own + [{"id": 101, "body": "new user evidence"}], ignored_comment_ids=[100]) != before


def test_own_pr_comment_is_not_new_input_but_forged_marker_is():
    pr = {"number": 1, "headRefOid": A, "comments": []}
    config = {"_own_pr_comments": [{"number": 1, "actor": "owner", "marker": "<!-- owned -->"}]}
    before = prs._inputs(pr, B, config)
    own = {**pr, "updatedAt": "after", "comments": [{"author": {"login": "owner"}, "body": "<!-- owned --> reply"}]}
    assert prs._inputs(own, B, config) == before
    own["comments"][0]["author"]["login"] = "someone-else"
    assert prs._inputs(own, B, config) != before


@pytest.mark.parametrize("refusal", [None, "config", "head", "tests", "service", "worktree"])
def test_only_exact_locally_verified_pr_can_be_squash_merged(pr_repository, refusal):
    ctx = pr_repository
    summary = ctx.run()
    row = summary["results"][0]
    assert row["status"] == "merge_eligible"
    mutations = []
    merged = {}
    config = {**ctx.config, "pull_request_merge_enabled": refusal != "config"}
    if refusal == "head":
        ctx.items[0]["headRefOid"] = C
    elif refusal == "tests":
        row["regression_verification"]["exit_code"] = 1
    elif refusal == "service":
        row["review"]["third_party_service"] = True
    elif refusal == "worktree":
        (Path(row["worktree"]) / "calc.py").write_text("unverified edits\n")
    def command(argv, **kwargs):
        if argv[0] == "gh-fixture" and argv[1:3] == ["pr", "merge"]:
            mutations.append(argv)
            assert "--squash" in argv and argv[argv.index("--match-head-commit") + 1] == ctx.head
            git(ctx.seed, "switch", "main")
            git(ctx.seed, "merge", "--squash", ctx.head)
            git(ctx.seed, "commit", "-m", "fixture squash")
            merged.update(number=1, state="MERGED", headRefOid=ctx.head, baseRefName="main",
                          mergedAt="2026-11-09", mergeCommit={"oid": git(ctx.seed, "rev-parse", "HEAD")})
            return ""
        if merged and argv[0] == "gh-fixture" and argv[1:3] == ["pr", "view"]:
            return json.dumps(merged)
        return ctx.command(argv, **kwargs)
    delivery.merge_pull_requests(ctx.root, config, ctx.root / "merge", time.monotonic() + 60, command=command, receipt=summary)
    if refusal is None:
        assert row["status"] == "merged" and len(mutations) == 1
        assert git(ctx.seed, "rev-parse", "HEAD^1") == ctx.base
        assert git(ctx.seed, "rev-parse", "HEAD^{tree}") == git(ctx.seed, "rev-parse", ctx.head + "^{tree}")
    else:
        assert not mutations and row["status"] != "merged"
    state = delivery.read_json(ctx.root / "pull-request-state.json", {})
    assert state["pull_requests"]["1"]["result"]["head"] == row["head"]


def release_plan(commits=(A, B)):
    return {"outcome": "ready", "reason": "Full delta reviewed as patch-only.", "third_party_service": False,
            "release_notes": [{"category": "Bug Fixes", "text": "Preserve the complete operand result.", "commits": list(commits)}],
            "no_release_note": [], "design_evidence": [{"commit": sha, "references": ["docs/CODE_HEALTH_REVIEW.md"]} for sha in commits]}


@pytest.mark.parametrize("case", ["missing", "extra", "overlap", "design", "third_party", "major"])
def test_release_plan_cannot_hide_or_expand_the_full_main_delta(case):
    plan = release_plan()
    if case == "missing":
        plan["release_notes"][0]["commits"] = [A]
    elif case == "extra":
        plan["release_notes"][0]["commits"].append(C)
    elif case == "overlap":
        plan["no_release_note"] = [{"commit": A, "reason": "No note"}]
    elif case == "design":
        plan["design_evidence"].pop()
    elif case == "third_party":
        plan["third_party_service"] = True
    else:
        plan["release_notes"][0]["category"] = "Breaking Changes"
    with pytest.raises(ValueError):
        delivery.validate_release_plan(plan, [A, B], "fixture/repo")


def test_release_changelog_preserves_prior_notes_and_history():
    original = "# Changes\n\n## Unreleased\n\n### Bug Fixes\n\n- Earlier fix\n\n## 1.2.3 - 2026-11-01\n\nHistorical note\n"
    notes = release_plan()["release_notes"]
    with pytest.raises(ValueError, match="dropped"):
        delivery.release_changelog(original, notes)
    notes.append({"category": "Bug Fixes", "text": "Earlier fix", "commits": [A]})
    rendered = delivery.release_changelog(original, notes, "1.2.4")
    assert "## Unreleased\n\n## 1.2.4" in rendered
    assert "- Earlier fix" in rendered and rendered.endswith("Historical note\n")
    with pytest.raises(ValueError, match="product/version decision"):
        delivery.release_changelog(original.replace("Bug Fixes", "New Features"), notes)


def _copy_plugin_contract_tree(tree: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    for rel in (
        "src/__init__.py",
        "src/application/__init__.py",
        "src/application/plugin_runtime.py",
        "src/application/plugin_release.py",
    ):
        dest = tree / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo_root / rel, dest)


@pytest.fixture
def release_observer(tmp_path):
    tree = tmp_path / "tree"
    (tree / "scripts").mkdir(parents=True)
    _copy_plugin_contract_tree(tree)
    (tree / "VERSION").write_text("1.2.4\n", encoding="utf-8")
    task = {"pr_number": 9, "head": A, "target": B, "version": "1.2.4", "worktree": str(tree), "sources": []}
    package_version = plugin_release._package_version(task["version"])
    official_wheels = [
        plugin_release._asset(distribution, package_version)
        for _, distribution, _, _ in plugin_release.OFFICIAL_PLUGINS
    ]
    names = {
        "options-monitor-v1.2.4.tar.gz",
        "om-schema.json",
        "VERSION",
        plugin_release.CATALOG,
        plugin_release.NOTES,
        *official_wheels,
    }
    state = {"pr": {"number": 9, "state": "MERGED", "headRefOid": A, "baseRefName": "main", "mergeCommit": {"oid": C},
                     "mergedAt": "2026-11-09", "mergeable": "MERGEABLE", "statusCheckRollup": passing_checks()},
             "runs": [{"databaseId": 10, "headSha": C, "event": "push", "status": "completed", "conclusion": "success"}],
             "tag": {"object": {"type": "commit", "sha": C}},
             "release": {"id": 20, "tag_name": "v1.2.4", "draft": False, "prerelease": False, "html_url": "https://example.invalid/v1.2.4",
                         "body": f"<!-- om-runtime-bundles:start -->Status: **ready** Commit: `{C}`<!-- om-runtime-bundles:end -->"},
             "assets": [{"name": name, "size": 100, "state": "uploaded"} for name in names],
             "assets_pages": None,
             "worktree_head": A,
             "worktree_status": "",
             "contract_raw": None}
    calls = []
    def command(argv, **kwargs):
        calls.append(argv)
        if argv[0] == sys.executable:
            if state["contract_raw"] is not None:
                return state["contract_raw"]
            proc = subprocess.run(
                argv, cwd=kwargs.get("cwd"), capture_output=True, text=True, check=True, timeout=kwargs.get("timeout")
            )
            return proc.stdout
        if argv[0] == "git" and argv[1] == "ls-remote":
            return B + "\trefs/heads/main"
        if argv[0] == "git" and argv[1] == "-C" and argv[3:5] == ["rev-parse", "HEAD"]:
            return state["worktree_head"]
        if argv[0] == "git" and argv[1] == "-C" and argv[3:5] == ["status", "--porcelain"]:
            return state["worktree_status"]
        if argv[1:3] == ["pr", "view"]:
            return json.dumps(state["pr"])
        if argv[1:3] == ["run", "list"]:
            return json.dumps(state["runs"])
        if "/git/ref/" in argv[-1]:
            return json.dumps(state["tag"])
        if "/releases/tags/" in argv[-1]:
            return json.dumps(state["release"])
        if "/assets?" in argv[-1]:
            pages = state["assets_pages"] if state["assets_pages"] is not None else [state["assets"]]
            return json.dumps(pages)
        pytest.fail(str(argv))
    config = {
        "gh": "gh-fixture",
        "git": "git",
        "repository": "fixture/repo",
        "repository_url": "fixture-url",
        "verification_python": sys.executable,
    }
    def observe():
        return delivery.observe_release(tmp_path, config, tmp_path / "release", time.monotonic() + 60, command, task)
    return task, state, calls, observe


def test_release_is_complete_only_with_exact_sha_workflow_tag_assets_and_runtime_ready(release_observer):
    _, _, calls, observe = release_observer
    result = observe()
    assert result["status"] == "released" and result["version"] == "1.2.4" and result["merge_commit"] == C
    assert not any("create" in call or "merge" in call for call in calls)


@pytest.mark.parametrize(
    "case",
    [
        "head",
        "tag",
        "draft",
        "runtime",
        "asset",
        "zero_asset",
        "negative_size_asset",
        "bool_size_asset",
        "float_size_asset",
        "str_size_asset",
        "starter_wheel",
        "duplicate_version_zero",
        "wheel",
        "duplicate_wheel",
        "duplicate_wheel_zero",
        "duplicate_wheel_starter",
        "extra_wheel",
        "extra_zero_wheel",
        "extra_non_wheel",
        "extra_non_wheel_starter_zero",
        "cross_page_duplicate_asset",
        "wrong_wheel",
        "malformed_pages_dict",
        "malformed_pages_str",
        "missing_contract_worktree",
        "worktree_head_drift",
        "worktree_dirty",
        "worktree_version_mismatch",
        "invalid_contract_json",
    ],
)
def test_incomplete_or_unrelated_release_evidence_is_never_reported_published(release_observer, case):
    task, state, _, observe = release_observer
    first_wheel = next(row["name"] for row in state["assets"] if row["name"].endswith(".whl"))
    if case == "head":
        state["pr"]["headRefOid"] = B
    elif case == "tag":
        state["tag"]["object"]["sha"] = B
    elif case == "draft":
        state["release"]["draft"] = True
    elif case == "runtime":
        state["release"]["body"] = state["release"]["body"].replace("ready", "building")
    elif case == "asset":
        state["assets"] = [row for row in state["assets"] if row["name"] != "VERSION"]
    elif case == "zero_asset":
        state["assets"][0]["size"] = 0
    elif case == "negative_size_asset":
        state["assets"][0]["size"] = -1
    elif case == "bool_size_asset":
        state["assets"][0]["size"] = True
    elif case == "float_size_asset":
        state["assets"][0]["size"] = 1.5
    elif case == "str_size_asset":
        state["assets"][0]["size"] = "100"
    elif case == "starter_wheel":
        for row in state["assets"]:
            if row["name"] == first_wheel:
                row["state"] = "starter"
                break
    elif case == "duplicate_version_zero":
        state["assets"].append({"name": "VERSION", "size": 0, "state": "uploaded"})
    elif case == "wheel":
        state["assets"] = [row for row in state["assets"] if row["name"] != first_wheel]
    elif case == "duplicate_wheel":
        state["assets"].append({"name": first_wheel, "size": 100, "state": "uploaded"})
    elif case == "duplicate_wheel_zero":
        state["assets"].append({"name": first_wheel, "size": 0, "state": "uploaded"})
    elif case == "duplicate_wheel_starter":
        state["assets"].append({"name": first_wheel, "size": 100, "state": "starter"})
    elif case == "extra_wheel":
        state["assets"].append({"name": "unexpected_plugin-1.2.4-py3-none-any.whl", "size": 100, "state": "uploaded"})
    elif case == "extra_zero_wheel":
        state["assets"].append({"name": "unexpected_plugin-1.2.4-py3-none-any.whl", "size": 0, "state": "uploaded"})
    elif case == "extra_non_wheel":
        state["assets"].append({"name": "extra.zip", "size": 100, "state": "uploaded"})
    elif case == "extra_non_wheel_starter_zero":
        state["assets"].append({"name": "extra.zip", "size": 0, "state": "starter"})
    elif case == "cross_page_duplicate_asset":
        state["assets_pages"] = [state["assets"][:-1], [state["assets"][-1], {"name": "VERSION", "size": 100, "state": "uploaded"}]]
    elif case == "malformed_pages_dict":
        state["assets_pages"] = [state["assets"], {}]
    elif case == "malformed_pages_str":
        state["assets_pages"] = [state["assets"], ""]
    elif case == "missing_contract_worktree":
        task["worktree"] = str(Path(task["worktree"]) / "missing")
    elif case == "worktree_head_drift":
        state["worktree_head"] = B
    elif case == "worktree_dirty":
        state["worktree_status"] = " M src/application/plugin_runtime.py"
    elif case == "worktree_version_mismatch":
        (Path(task["worktree"]) / "VERSION").write_text("4.6.119\n", encoding="utf-8")
    elif case == "invalid_contract_json":
        state["contract_raw"] = "{}"
    else:
        state["assets"] = [
            {"name": "options_monitor_wrong-1.2.4-py3-none-any.whl", "size": 100, "state": "uploaded"}
            if row["name"] == first_wheel else row
            for row in state["assets"]
        ]
    with pytest.raises(ValueError):
        observe()


@pytest.mark.parametrize(
    "case",
    [
        "none_version",
        "invalid_version",
        "prerelease_version",
        "missing_worktree",
        "worktree_head_drift",
        "worktree_dirty",
        "worktree_version_mismatch",
        "invalid_contract_json",
    ],
)
def test_observe_release_never_merges_open_pr_when_release_contract_is_invalid(release_observer, case):
    task, state, calls, observe = release_observer
    state["pr"]["state"] = "OPEN"
    state["pr"]["mergedAt"] = None
    state["pr"]["mergeCommit"] = None
    if case == "none_version":
        task["version"] = None
    elif case == "invalid_version":
        task["version"] = "not-a-semver"
        (Path(task["worktree"]) / "VERSION").write_text("not-a-semver\n", encoding="utf-8")
    elif case == "prerelease_version":
        task["version"] = "1.2.4-rc.1"
        (Path(task["worktree"]) / "VERSION").write_text("1.2.4-rc.1\n", encoding="utf-8")
    elif case == "missing_worktree":
        task["worktree"] = str(Path(task["worktree"]) / "missing")
    elif case == "worktree_head_drift":
        state["worktree_head"] = B
    elif case == "worktree_dirty":
        state["worktree_status"] = " M src/application/plugin_release.py"
    elif case == "worktree_version_mismatch":
        (Path(task["worktree"]) / "VERSION").write_text("9.9.9\n", encoding="utf-8")
    else:
        state["contract_raw"] = "not-json"
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        observe()
    assert not any(call[1:3] == ["pr", "merge"] for call in calls)


def test_observe_release_derives_expected_wheels_from_target_worktree_contract(release_observer):
    task, state, _, observe = release_observer
    assert observe()["status"] == "released"

    runtime_path = Path(task["worktree"]) / "src/application/plugin_runtime.py"
    runtime_text = runtime_path.read_text(encoding="utf-8")
    added_entry = (
        '        "extra-bot": {"distribution": "options-monitor-extra-bot", '
        '"module": "om_extra_bot", "source": "extra-bot"},\n'
    )
    updated = runtime_text.replace('"plugins": {\n', '"plugins": {\n' + added_entry, 1)
    assert updated != runtime_text
    runtime_path.write_text(updated, encoding="utf-8")

    with pytest.raises(ValueError, match="release assets are incomplete or duplicated"):
        observe()
    state["assets"].append({"name": "options_monitor_extra_bot-1.2.4-py3-none-any.whl", "size": 100, "state": "uploaded"})
    assert observe()["status"] == "released"


def test_standalone_installed_code_health_runner_imports_without_repo_src(tmp_path):
    repo_scripts = Path(__file__).resolve().parents[1] / "scripts"
    install_dir = tmp_path / "standalone-code-health"
    install_dir.mkdir()
    for name in (
        "code_health_review.py",
        "code_health_issues.py",
        "code_health_repair.py",
        "code_health_pull_requests.py",
        "code_health_delivery.py",
    ):
        shutil.copy2(repo_scripts / name, install_dir / name)

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            (
                "import importlib.util, sys; "
                "assert importlib.util.find_spec('src') is None; "
                "sys.path.insert(0, sys.argv[1]); "
                "import code_health_review, code_health_delivery; "
                "print('ok')"
            ),
            str(install_dir),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


@pytest.mark.parametrize("case", ["pending", "failed", "other_sha", "newer_failed_attempt"])
def test_failed_or_pending_release_workflow_stays_merged_unreleased(release_observer, case):
    _, state, _, observe = release_observer
    if case == "pending":
        state["runs"][0]["status"] = "in_progress"
    elif case == "failed":
        state["runs"][0]["conclusion"] = "failure"
    elif case == "other_sha":
        state["runs"][0]["headSha"] = B
    else:
        state["runs"].append({**state["runs"][0], "databaseId": 11, "conclusion": "failure"})
    assert observe()["status"] == "merged_unreleased"


@pytest.mark.parametrize("path", ["VERSION", "release/coverage/v1.2.4.json"])
def test_generic_pr_review_cannot_bypass_the_release_delta_gate(pr_repository, path):
    ctx = pr_repository
    ctx.change_head({path: "metadata\n"})
    result = ctx.run()["results"][0]
    assert result["status"] == "needs_decision" and "canonical full-delta" in result["reason"]
    assert not ctx.invocations


def test_pending_release_defers_other_loop_merges_without_skipping_review(commit_review_run, monkeypatch):
    root, _, _ = commit_review_run
    config = json.loads((root / "config.json").read_text())
    config.update({"timeout_seconds": 15000, "pull_requests_enabled": True, "comments_enabled": True,
                   "release_enabled": True, "pull_request_merge_enabled": True})
    review.write_json(root / "config.json", config)
    delivery.save_json(root / "releases/pending/task.json", {"pr_number": 12, "status": "awaiting_release_checks"})
    observed = []
    def agent(config, stage, prompt):
        sha = json.loads((stage / "plan.json").read_text())["commits"][0]["sha"]
        return {"outcome": "complete", "completed_commits": [sha], "report_markdown": "可追溯的完整审查结果和证据。" * 20,
                "verification_gaps": [], "confirmed_findings": []}
    def pull(root, config, run, deadline, invoke, *, command):
        observed.append((config["pull_request_merge_enabled"], config["_release_pr_numbers"]))
        return {"status": "complete", "reviewed": [2], "pending": [], "results": []}
    monkeypatch.setattr(review, "invoke_agent", agent)
    monkeypatch.setattr(prs, "process_pull_requests", pull)
    monkeypatch.setattr(delivery, "process_delivery", lambda *args, **kwargs: {"status": "complete"})
    receipt = review.run_once(root)
    assert observed == [(False, [12])]
    assert receipt["merge_deferred_for_release"] is True
    assert receipt["daily_summary"]["reviewed_pull_requests"] == 1


@pytest.mark.parametrize("changed", ["body", "comment", "assignee", "label", "linked_pr", "legacy"])
def test_stale_rejection_cannot_close_issue_after_pending_rereview(issue_closure_transport, changed):
    root, _, comments, calls, _, remote, _, run = issue_closure_transport
    if changed == "body": remote["issue"]["body"] = "new correction"
    elif changed == "comment": comments.append({"id": 900, "body": "new evidence", "user": {"login": "human"}})
    elif changed == "assignee": remote["issue"]["assignees"] = [{"login": "human"}]
    elif changed == "label": remote["issue"]["labels"] = [{"name": "confirmed"}]
    elif changed == "linked_pr": remote["prs"] = [{"number": 9, "state": "open", "title": "Fix #7", "body": ""}]
    else:
        state = delivery.read_json(root / "issue-state.json", {})
        state["issues"]["7"].pop("input_digest")
        delivery.save_json(root / "issue-state.json", state)
    delivery.save_json(root / "issues" / "pending.json", {"7": {"reason": "review timeout"}})
    result = run(reviewed=[])
    assert result["errors"] and result["github_closed"] == []
    assert remote["state"] == "open"
    assert not any(call[1:3] == ["issue", "close"] for call in calls)


def test_issue_change_after_explanation_blocks_close(issue_closure_transport):
    _, _, comments, calls, _, remote, _, run = issue_closure_transport
    remote["after_explanation"] = lambda: remote["issue"].update(body="new evidence")
    result = run()
    assert len(comments) == 2
    assert result["errors"]
    assert remote["state"] == "open"
    assert not any(call[1:3] == ["issue", "close"] for call in calls)


@pytest.mark.parametrize("ownership", ["assignee", "linked_pr"])
def test_unchanged_digest_does_not_authorize_closing_owned_issue(issue_closure_transport, ownership):
    root, _, _, calls, _, remote, _, run = issue_closure_transport
    if ownership == "assignee":
        remote["issue"]["assignees"] = [{"login": "human"}]
    else:
        remote["prs"] = [{"number": 9, "state": "open", "title": "Fix #7", "body": ""}]
    state = delivery.read_json(root / "issue-state.json", {})
    state["issues"]["7"]["input_digest"] = issues.issue_input_digest(remote["issue"], [])
    delivery.save_json(root / "issue-state.json", state)
    result = run()
    assert result["errors"]
    assert remote["state"] == "open"
    assert not any(call[1:3] == ["issue", "close"] for call in calls)


def test_comment_dedupe_key_skips_reworded_duplicate_replies(tmp_path):
    delivery.save_json(tmp_path / "issue-state.json", {
        "issues": {"12": {"outcome": "needs_decision", "reviewed_at": "2026-12-05T00:00:00+00:00",
                          "triage": {"decision": "needs_decision", "reason": "r", "third_party_service": False}}}})
    calls, posted_comments = [], []

    def command(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ["api", "user"]:
            return json.dumps({"login": "bot"})
        if argv[1:3] == ["api", "repos/fixture/repo/issues/12"]:
            return json.dumps({"number": 12, "state": "open"})
        if argv[1] == "api" and "comments" in argv[-1]:
            return json.dumps([posted_comments])
        if argv[1:3] == ["issue", "comment"]:
            body_text = Path(argv[argv.index("--body-file") + 1]).read_text()
            idx = len(posted_comments) + 101
            posted_comments.append({"id": idx, "body": body_text, "user": {"login": "bot"},
                                    "html_url": f"https://github.com/fixture/repo/issues/12#issuecomment-{idx}"})
            return posted_comments[-1]["html_url"]
        raise AssertionError(f"unexpected command: {argv}")

    config = {"gh": "gh", "repository": "fixture/repo", "comments_enabled": True}
    first = delivery.comment(tmp_path, config, tmp_path / "r1", time.monotonic() + 60, command,
                             kind="issue", number=12, body="First wording", dedupe_key="issue-decision:abc")
    assert first["status"] == "posted" and not first.get("duplicate_of_previous")
    calls.clear()

    second = delivery.comment(tmp_path, config, tmp_path / "r2", time.monotonic() + 60, command,
                              kind="issue", number=12, body="Reworded same decision", dedupe_key="issue-decision:abc")
    assert second["duplicate_of_previous"] is True and second["url"] == first["url"]
    assert calls == []

    # Different dedupe_key (decision or input changed) posts a new comment.
    third = delivery.comment(tmp_path, config, tmp_path / "r3", time.monotonic() + 60, command,
                             kind="issue", number=12, body="Changed decision", dedupe_key="issue-decision:def")
    assert third["status"] == "posted" and not third.get("duplicate_of_previous")
    assert any(c[1:3] == ["issue", "comment"] for c in calls)

    # Finding 8: a previously pending entry with the same dedupe_key is retired as superseded instead of looping forever.
    import hashlib
    stale_body = "Old failed attempt wording"
    stale_token = hashlib.sha256(f"fixture/repo:issue:12:{stale_body}".encode()).hexdigest()
    ledger = delivery.read_json(tmp_path / "comment-state.json", {})
    ledger[stale_token] = {"repository": "fixture/repo", "kind": "issue", "number": 12, "status": "pending",
                           "marker": f"<!-- code-health:{stale_token} -->", "body": stale_body,
                           "purpose": "", "dedupe_key": "issue-decision:abc"}
    delivery.save_json(tmp_path / "comment-state.json", ledger)
    calls.clear()
    retired = delivery.comment(tmp_path, config, tmp_path / "r4", time.monotonic() + 60, command,
                               kind="issue", number=12, body=stale_body, dedupe_key="issue-decision:abc")
    assert retired["duplicate_of_previous"] is True and calls == []
    assert delivery.read_json(tmp_path / "comment-state.json", {})[stale_token]["status"] == "superseded"


def test_merge_pull_requests_blocks_core_module_from_manifest_even_if_cached_changed_files_stale(pr_repository, monkeypatch):
    pr_repository.change_head({"src/application/ledger/projection.py": "def calc():\n    return 1\n"})
    # Pretend a cached/stale record reached merge_eligible with incomplete changed_files.
    receipt = pr_repository.run()
    row = receipt["results"][0]
    assert row["status"] == "awaiting_human_merge"
    row["status"] = "merge_eligible"
    row["changed_files"] = ["calc.py"]
    row.pop("human_merge_paths", None)
    # Bypass _final_gate to isolate the merge_pull_requests manifest defense-in-depth check.
    monkeypatch.setattr(prs, "_final_gate", lambda *a, **k: ("merge_eligible", "ok"))
    delivery.merge_pull_requests(pr_repository.root, {**pr_repository.config, "pull_request_merge_enabled": True},
                                 pr_repository.root / "merge-run", time.monotonic() + 60,
                                 command=pr_repository.command, receipt=receipt)
    assert row["status"] == "awaiting_human_merge"
    assert "src/application/ledger/projection.py" in row["human_merge_paths"]
    assert not any(call[:3] == ["gh", "pr", "merge"] for call in pr_repository.calls)
