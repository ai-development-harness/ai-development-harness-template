#!/usr/bin/env python3
"""Регрессионные проверки typed Control API и crash-safe proposal receipts."""
from __future__ import annotations

import concurrent.futures
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

import command_dispatch
import control_api
from control_api import invoke
from execution_status import block_execution, start_execution
from self_test_fixture import copy_effective_harness_checkout, isolate_project_artifacts
from semantic_artifacts import write_step_review


SOURCE = Path(__file__).resolve().parents[2]


def git(root: Path, *args: str) -> None:
    result = subprocess.run(["git", *args], cwd=root, text=True, capture_output=True)
    assert result.returncode == 0, (args, result.stdout, result.stderr)


def fixture(root: Path) -> None:
    copy_effective_harness_checkout(SOURCE, root)
    isolate_project_artifacts(root)
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "maintenance.auto", "false")
    git(root, "config", "gc.auto", "0")
    git(root, "config", "user.email", "control-api@example.invalid")
    git(root, "config", "user.name", "Control API Test")
    git(root, "add", ".")
    git(root, "commit", "-qm", "control API fixture")


def step_fixture(root: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "control_api_intent_fixture", Path(__file__).with_name("intent-resume-self-test.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    manifest = root / ".harness/manifest.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("initialized: false", "initialized: true", 1),
        encoding="utf-8",
    )
    for pattern in ("docs/requirements/REQ-*.md", "docs/adr/ADR-*.md", "docs/principles/PRN-*.md"):
        for path in root.glob(pattern):
            path.unlink()
    module.write(root / "docs/requirements/REQ-001-resume.md", module.requirement())
    module.write(root / "docs/adr/ADR-001-intent.md", module.adr())
    module.write(root / "docs/principles/PRN-001-resume.md", module.principle())
    module.write(root / "docs/architecture.md", "# Architecture\n")
    task = module.task().replace("status: ready", "status: not_planned", 1).replace(
        "revision: 1", "revision: 0", 1,
    ).replace("planned_at: 2026-10-05T00:00:00+00:00", "planned_at: null", 1)
    if "mutation_paths:" not in task:
        task = task.replace(
            "risk_flags:\n  - none\nplan:",
            "risk_flags:\n  - none\nmutation_paths:\n  - src\nplan:",
            1,
        )
    task = task.replace("- intent-resume-self-test.py.", "- command: `python3 -V`", 1)
    module.write(root / "planning/tasks/STEP-001.md", task)
    git(root, "add", ".")
    git(root, "commit", "-qm", "STEP fixture")


def request(root: Path, operation: str, value: dict | None = None) -> dict:
    return invoke({
        "schemaVersion": 1,
        "operation": operation,
        "projectRoot": str(root),
        "gitRoot": str(root),
        "input": value or {},
    })


def assert_error(result: dict, code: str) -> None:
    assert result["status"] == "BLOCKED", result
    assert result["outcome"] == "BLOCKED", result
    assert result["error"]["code"] == code, result
    assert result["error"]["category"], result
    assert isinstance(result["error"]["retryable"], bool), result
    assert isinstance(result["error"]["requiresHuman"], bool), result
    assert "Traceback" not in json.dumps(result), result


def test_envelope_and_roots(root: Path) -> None:
    context = request(root, "GetProjectContext")
    assert context["status"] == "PASS", context
    assert context["outcome"] == "PASS", context
    assert context["projectRoot"] == str(root.resolve()), context
    assert context["gitRoot"] == str(root.resolve()), context
    assert "StartOrResumeStepRun" in context["operations"], context

    unknown = invoke({
        "schemaVersion": 1, "operation": "Unknown", "projectRoot": str(root),
        "gitRoot": str(root), "input": {},
    })
    assert_error(unknown, "UNKNOWN_OPERATION")

    schema = invoke({
        "schemaVersion": 2, "operation": "GetProjectContext",
        "projectRoot": str(root), "gitRoot": str(root), "input": {},
    })
    assert_error(schema, "UNSUPPORTED_SCHEMA_VERSION")

    relative = invoke({
        "schemaVersion": 1, "operation": "GetProjectContext",
        "projectRoot": ".", "gitRoot": str(root), "input": {},
    })
    assert_error(relative, "INVALID_PROJECT_ROOT")

    multi = invoke({
        "schemaVersion": 1, "operation": "GetProjectContext",
        "projectRoot": str(root / "planning"), "gitRoot": str(root), "input": {},
    })
    assert_error(multi, "UNSUPPORTED_MULTI_PROJECT_CONTEXT")

    mismatch = invoke({
        "schemaVersion": 1, "operation": "GetProjectContext",
        "projectRoot": str(root), "gitRoot": str(root.parent), "input": {},
    })
    assert_error(mismatch, "UNSUPPORTED_MULTI_PROJECT_CONTEXT")

    outside = Path(tempfile.mkdtemp(prefix="control-api-outside-"))
    link = root / "escape-link"
    link.symlink_to(outside, target_is_directory=True)
    escaped = invoke({
        "schemaVersion": 1, "operation": "GetProjectContext",
        "projectRoot": str(link), "gitRoot": str(root), "input": {},
    })
    assert_error(escaped, "PROJECT_ROOT_ESCAPE")

    oversized = request(root, "BlockExecution", {
        "executionId": "exec-missing",
        "reasonCode": "HUMAN_INPUT_REQUIRED",
        "message": "x",
        "details": {"text": "x" * (16 * 1024 + 1)},
    })
    assert_error(oversized, "DETAILS_TOO_LARGE")


def test_cli_errors(root: Path) -> None:
    cli = root / ".harness/tools/control-api.py"
    invalid = subprocess.run(
        [sys.executable, str(cli)], cwd=root, input="{", text=True,
        capture_output=True, check=False,
    )
    assert invalid.returncode == 1, invalid
    assert invalid.stderr == "", invalid.stderr
    assert_error(json.loads(invalid.stdout), "INVALID_JSON")

    unknown = subprocess.run(
        [sys.executable, str(cli)], cwd=root,
        input=json.dumps({"schemaVersion": 1, "operation": "Unknown"}),
        text=True, capture_output=True, check=False,
    )
    assert unknown.returncode == 1, unknown
    assert unknown.stderr == "", unknown.stderr
    assert_error(json.loads(unknown.stdout), "UNKNOWN_OPERATION")

    nested = subprocess.run(
        [sys.executable, str(cli)], cwd=root,
        input="[" * 100_000 + "]" * 100_000,
        text=True, capture_output=True, check=False,
    )
    assert nested.returncode == 1, nested
    assert nested.stderr == "", nested.stderr
    assert_error(json.loads(nested.stdout), "INVALID_JSON")

    huge_number = subprocess.run(
        [sys.executable, str(cli)], cwd=root,
        input='{"schemaVersion":1,"operation":"GetProjectContext","value":' + "1" * 5000 + "}",
        text=True, capture_output=True, check=False,
    )
    assert huge_number.returncode == 1, huge_number
    assert huge_number.stderr == "", huge_number.stderr
    assert_error(json.loads(huge_number.stdout), "INVALID_JSON")


def proposal(root: Path, execution_id: str, proposal_id: str, kind: str, payload: dict) -> dict:
    return request(root, "SubmitSemanticProposal", {
        "rootExecutionId": execution_id,
        "childExecutionId": execution_id,
        "proposalId": proposal_id,
        "proposalKind": kind,
        "payload": payload,
    })


def test_step_lifecycle_and_receipts(root: Path) -> None:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert started["outcome"] == "SEMANTIC", started
    assert started["handoff"]["command"] == "STEP PLAN STEP-001", started
    execution_id = started["executionId"]
    assert execution_id, started

    resumed = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert resumed["executionId"] == execution_id, resumed
    current = request(root, "GetCurrentHandoff", {"executionId": execution_id})
    assert current["outcome"] == "SEMANTIC", current
    assert current["handoff"]["command"] == "STEP PLAN STEP-001", current
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "RUNNING", status

    plan_payload = {
        "implementationPlan": [{
            "title": "Обновить модуль",
            "actions": ["Изменить поведение и проверить результат."],
            "files": ["src/runtime.py"],
        }],
        "mutationPaths": ["src"],
        "verification": [{"kind": "command", "value": "python3 -V"}],
    }
    drafted = proposal(root, execution_id, "plan-draft-1", "plan_draft", plan_payload)
    assert drafted["outcome"] == "SEMANTIC", drafted
    assert drafted["writer"]["status"] == "PASS", drafted
    assert drafted["receipt"]["state"] == "writer_committed", drafted
    assert drafted["receipt"]["reused"] is False, drafted

    repeated = proposal(root, execution_id, "plan-draft-1", "plan_draft", plan_payload)
    assert repeated["receipt"]["reused"] is True, repeated
    assert repeated["writer"] == drafted["writer"], repeated
    collision = proposal(root, execution_id, "plan-draft-1", "plan_draft", {
        **plan_payload,
        "verification": [{"kind": "command", "value": "python3 --version"}],
    })
    assert_error(collision, "PROPOSAL_ID_COLLISION")

    stale = proposal(root, "exec-stale", "stale-1", "execution_result", {"result": "SUCCESS"})
    assert_error(stale, "STALE_SEMANTIC_RESULT")

    reviewed = proposal(root, execution_id, "plan-review-1", "planning_review", {
        "verdict": "pass", "findings": [], "rationale": "План покрывает критерии.",
    })
    assert reviewed["outcome"] == "SEMANTIC", reviewed
    assert reviewed["handoff"]["command"] == "STEP IMPLEMENT STEP-001", reviewed
    assert reviewed["receipt"]["state"] == "completed", reviewed
    reports = list((root / "planning/plan-reviews/STEP-001").glob("PLAN-REVIEW-*.md"))
    assert len(reports) == 1, reports

    review_retry = proposal(root, execution_id, "plan-review-1", "planning_review", {
        "verdict": "pass", "findings": [], "rationale": "План покрывает критерии.",
    })
    assert review_retry["receipt"]["reused"] is True, review_retry
    assert review_retry["handoff"] == reviewed["handoff"], review_retry
    assert len(list((root / "planning/plan-reviews/STEP-001").glob("PLAN-REVIEW-*.md"))) == 1

    blocked = request(root, "BlockExecution", {
        "executionId": execution_id,
        "reasonCode": "HUMAN_INPUT_REQUIRED",
        "message": "Нужно решение владельца.",
        "details": {"question": "Какой вариант принять?"},
    })
    assert blocked["outcome"] == "BLOCKED", blocked
    blockers = request(root, "ListHumanBlockers")
    assert blockers["blockers"] == [{
        "executionId": execution_id,
        "rootCommand": "STEP RUN STEP-001",
        "command": "STEP IMPLEMENT STEP-001",
        "reasonCode": "HUMAN_INPUT_REQUIRED",
        "message": "Нужно решение владельца.",
        "requiresHuman": True,
        "details": {"question": "Какой вариант принять?"},
    }], blockers


def audit_payload() -> dict:
    return {
        "scope": "project",
        "sections": {
            "Sources checked": "Observed actual project files.",
            "Actual state": "Current implementation assessed.",
            "Drift / findings": "No material drift found.",
            "Evidence": "Source and scenario verified.",
            "Corrective actions": "No corrective STEP required.",
        },
    }


def operational_request(root: Path, proposal_id: str) -> tuple[str, dict]:
    execution = start_execution(root, "PROJECT RECONCILE")
    execution_id = execution["executionId"]
    return execution_id, {
        "schemaVersion": 1,
        "operation": "SubmitSemanticProposal",
        "projectRoot": str(root),
        "gitRoot": str(root),
        "input": {
            "rootExecutionId": execution_id,
            "childExecutionId": execution_id,
            "proposalId": proposal_id,
            "proposalKind": "audit_report",
            "payload": audit_payload(),
        },
    }


def crash_after(method: str):
    original = getattr(control_api.ProposalLedger, method)
    def crash(self, *args, **kwargs):
        original(self, *args, **kwargs)
        raise KeyboardInterrupt(f"crash after {method}")
    return crash


def test_fault_recovery(root: Path) -> None:
    points = ("before_writer", "after_reservation", "after_report", "before_commit", "after_commit")
    for point in points:
        proposal_id = f"fault-{point}"
        execution_id, payload = operational_request(root, proposal_id)
        reports = root / "planning/audits"
        before = len(list(reports.glob("AUDIT-*.md")))
        try:
            if point == "before_writer":
                with patch("control_api.write_operational_report", side_effect=KeyboardInterrupt("crash before writer")):
                    invoke(payload)
            elif point in {"after_reservation", "after_report"}:
                method = "reserve" if point == "after_reservation" else "confirm"
                with patch.object(control_api.ProposalLedger, method, crash_after(method)):
                    invoke(payload)
            elif point == "before_commit":
                with patch("control_api.complete_dispatch", side_effect=KeyboardInterrupt("crash before commit")):
                    invoke(payload)
            else:
                original = control_api.complete_dispatch
                def after_commit(*args, **kwargs):
                    original(*args, **kwargs)
                    raise KeyboardInterrupt("crash after commit")
                with patch("control_api.complete_dispatch", after_commit):
                    invoke(payload)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError(f"fault was not injected: {point}")

        recovered = invoke(payload)
        assert recovered["outcome"] == "DONE", (point, recovered)
        assert recovered["writer"]["status"] == "PASS", (point, recovered)
        after = list(reports.glob("AUDIT-*.md"))
        assert len(after) == before + 1, (point, before, after)
        repeated = invoke(payload)
        assert repeated["receipt"]["reused"] is True, (point, repeated)
        assert repeated["writer"] == recovered["writer"], (point, repeated, recovered)
        assert len(list(reports.glob("AUDIT-*.md"))) == before + 1, point


def test_completion_recovery_requires_proposal_proof(root: Path) -> None:
    execution_id, payload = operational_request(root, "foreign-block-after-crash")
    with patch("control_api.complete_dispatch", side_effect=KeyboardInterrupt("crash before commit")):
        try:
            invoke(payload)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("fault was not injected")
    block_execution(root, "PROJECT RECONCILE", expected_execution_id=execution_id)
    recovered = invoke(payload)
    assert_error(recovered, "STALE_SEMANTIC_RESULT")
    receipt = control_api._load_receipt(root, "foreign-block-after-crash")
    assert receipt["state"] == "completion_started", receipt
    assert "response" not in receipt, receipt


def test_terminal_recovery_does_not_use_new_invocation(root: Path) -> None:
    execution_id, payload = operational_request(root, "terminal-before-new-invocation")
    original = control_api.complete_dispatch
    def after_commit(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt("crash after terminal commit")
    with patch("control_api.complete_dispatch", after_commit):
        try:
            invoke(payload)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("fault was not injected")
    newer = start_execution(root, "PROJECT RECONCILE")
    assert newer["executionId"] != execution_id
    recovered = invoke(payload)
    assert recovered["outcome"] == "DONE", recovered
    assert recovered["executionId"] == execution_id, recovered
    assert recovered["result"]["executionId"] == execution_id, recovered
    status = request(root, "GetExecutionStatus", {"executionId": newer["executionId"]})
    assert status["outcome"] == "RUNNING", status


def test_rejected_receipt_is_evictable(root: Path) -> None:
    stale = start_execution(root, "PROJECT RECONCILE")
    block_execution(root, "PROJECT RECONCILE", expected_execution_id=stale["executionId"])
    _, stale_payload = operational_request(root, "stale-rejected-receipt")
    # operational_request возобновляет blocked root, поэтому подставляем exact blocked ID.
    stale_payload["input"]["rootExecutionId"] = stale["executionId"]
    stale_payload["input"]["childExecutionId"] = stale["executionId"]
    with patch("control_api.MAX_PROPOSAL_RECEIPTS", 1):
        rejected = invoke(stale_payload)
        assert_error(rejected, "STALE_SEMANTIC_RESULT")
        _, valid_payload = operational_request(root, "valid-after-rejected")
        recovered = invoke(valid_payload)
        assert recovered["outcome"] == "DONE", recovered


def test_foreign_block_before_completion_start(root: Path) -> None:
    execution_id, payload = operational_request(root, "foreign-block-before-start")
    original = control_api._save_receipt
    def crash_before_completion_marker(receipt_root, receipt):
        if receipt.get("state") == "completion_started":
            raise KeyboardInterrupt("crash before completion_started")
        original(receipt_root, receipt)
    with patch("control_api._save_receipt", crash_before_completion_marker):
        try:
            invoke(payload)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("fault was not injected")
    block_execution(root, "PROJECT RECONCILE", expected_execution_id=execution_id)
    recovered = invoke(payload)
    assert_error(recovered, "STALE_SEMANTIC_RESULT")
    receipt = control_api._load_receipt(root, "foreign-block-before-start")
    assert receipt["state"] == "writer_committed", receipt
    assert "response" not in receipt, receipt


def test_rejected_completion_is_not_cached(root: Path) -> None:
    execution_id = start_ready_implementation(root, "oversized-completion")
    planned = invoke(review_ready_request(root, execution_id, "oversized-completion-ready"))
    assert planned["handoff"]["command"] == "STEP IMPLEMENT STEP-001", planned
    payload = {
        "result": "FAIL", "details": {"text": "x" * (16 * 1024 + 1)},
    }
    first = proposal(root, execution_id, "oversized-completion", "execution_result", payload)
    assert_error(first, "EXECUTION_COMPLETE_BLOCKED")
    receipt = control_api._load_receipt(root, "oversized-completion")
    assert receipt["state"] == "accepted", receipt
    assert "response" not in receipt, receipt
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "RUNNING", status
    second = proposal(root, execution_id, "oversized-completion", "execution_result", payload)
    assert second["receipt"]["reused"] is False, second
    assert_error(second, "EXECUTION_COMPLETE_BLOCKED")


def test_artifact_inode_replacement_is_blocked(root: Path) -> None:
    execution_id, payload = operational_request(root, "artifact-inode-replacement")
    original = control_api._save_receipt
    def lose_writer_result(receipt_root, receipt):
        if receipt.get("state") == "writer_committed":
            raise KeyboardInterrupt("crash after operational writer")
        original(receipt_root, receipt)
    with patch("control_api._save_receipt", lose_writer_result):
        try:
            invoke(payload)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("fault was not injected")
    receipt = control_api._load_receipt(root, "artifact-inode-replacement")
    report = root / receipt["artifact"]["path"]
    content = report.read_bytes()
    replacement = report.with_suffix(".replacement")
    replacement.write_bytes(content)
    assert replacement.stat().st_ino != report.stat().st_ino
    replacement.replace(report)
    recovered = invoke(payload)
    assert_error(recovered, "PROPOSAL_ARTIFACT_CHANGED")
    block_execution(root, "PROJECT RECONCILE", expected_execution_id=execution_id)


def test_artifact_path_escape_is_blocked(root: Path) -> None:
    execution_id, payload = operational_request(root, "artifact-path-escape")
    with patch.object(control_api.ProposalLedger, "reserve", crash_after("reserve")):
        try:
            invoke(payload)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("fault was not injected")
    path = control_api._receipt_path(root, "artifact-path-escape")
    receipt = json.loads(path.read_text(encoding="utf-8"))
    receipt["artifact"]["path"] = "../../outside-report.md"
    receipt["artifact"]["staging"] = "../../outside-staging.md"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    recovered = invoke(payload)
    assert_error(recovered, "PROPOSAL_ARTIFACT_INVALID")
    block_execution(root, "PROJECT RECONCILE", expected_execution_id=execution_id)


def test_planning_review_fault_recovery(root: Path, point: str) -> None:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = started["executionId"]
    drafted = proposal(root, execution_id, f"plan-draft-{point}", "plan_draft", {
        "implementationPlan": [{
            "title": "Обновить модуль", "actions": ["Изменить поведение."],
            "files": ["src/runtime.py"],
        }],
        "mutationPaths": ["src"],
        "verification": [{"kind": "command", "value": "python3 -V"}],
    })
    assert drafted["writer"]["status"] == "PASS", drafted
    review_payload = {
        "verdict": "pass", "findings": [], "rationale": "План покрывает критерии.",
    }
    review_request = {
        "schemaVersion": 1,
        "operation": "SubmitSemanticProposal",
        "projectRoot": str(root),
        "gitRoot": str(root),
        "input": {
            "rootExecutionId": execution_id,
            "childExecutionId": execution_id,
            "proposalId": f"plan-review-{point}",
            "proposalKind": "planning_review",
            "payload": review_payload,
        },
    }
    try:
        if point in {"after_reservation", "after_report"}:
            method = "reserve" if point == "after_reservation" else "confirm"
            with patch.object(control_api.ProposalLedger, method, crash_after(method)):
                invoke(review_request)
        elif point == "after_child_commit":
            original = command_dispatch.complete_command
            def after_child_commit(*args, **kwargs):
                original(*args, **kwargs)
                raise KeyboardInterrupt("crash after child state commit")
            with patch("command_dispatch.complete_command", after_child_commit):
                invoke(review_request)
        else:
            original = control_api._save_receipt
            def lose_writer_result(receipt_root, receipt):
                if receipt.get("state") == "writer_committed":
                    raise KeyboardInterrupt("crash after writer")
                original(receipt_root, receipt)
            with patch("control_api._save_receipt", lose_writer_result):
                invoke(review_request)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError(f"fault was not injected: {point}")

    if point == "after_child_commit":
        current = request(root, "GetCurrentHandoff", {"executionId": execution_id})
        assert current["outcome"] == "SEMANTIC", current
        assert current["handoff"]["command"] == "STEP IMPLEMENT STEP-001", current

    recovered = invoke(review_request)
    assert recovered["outcome"] == "SEMANTIC", (point, recovered)
    assert recovered["handoff"]["command"] == "STEP IMPLEMENT STEP-001", recovered
    assert recovered["writer"]["planReviewCycles"] == 1, (point, recovered)
    assert recovered["writer"]["plan"]["planRevision"] == 1, (point, recovered)
    reports = list((root / "planning/plan-reviews/STEP-001").glob("PLAN-REVIEW-*.md"))
    assert len(reports) == 1, (point, reports)


def start_ready_implementation(root: Path, proposal_prefix: str) -> str:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = started["executionId"]
    drafted = proposal(root, execution_id, f"{proposal_prefix}-draft", "plan_draft", {
        "implementationPlan": [{
            "title": "Обновить модуль", "actions": ["Изменить поведение."],
            "files": ["src/runtime.py"],
        }],
        "mutationPaths": ["src"],
        "verification": [{"kind": "command", "value": "python3 -V"}],
    })
    assert drafted["writer"]["status"] == "PASS", drafted
    return execution_id


def review_ready_request(root: Path, execution_id: str, proposal_id: str) -> dict:
    return {
        "schemaVersion": 1,
        "operation": "SubmitSemanticProposal",
        "projectRoot": str(root),
        "gitRoot": str(root),
        "input": {
            "rootExecutionId": execution_id,
            "childExecutionId": execution_id,
            "proposalId": proposal_id,
            "proposalKind": "planning_review",
            "payload": {"verdict": "pass", "findings": [], "rationale": "План покрывает критерии."},
        },
    }


def test_foreign_block_after_completion(root: Path) -> None:
    execution_id = start_ready_implementation(root, "foreign-after-commit")
    payload = review_ready_request(root, execution_id, "foreign-after-commit-review")
    original = control_api.complete_dispatch
    def after_commit(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt("crash after orchestration commit")
    with patch("control_api.complete_dispatch", after_commit):
        try:
            invoke(payload)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("fault was not injected")
    block_execution(root, "STEP RUN STEP-001", expected_execution_id=execution_id)
    recovered = invoke(payload)
    assert_error(recovered, "STALE_SEMANTIC_RESULT")
    receipt = control_api._load_receipt(root, "foreign-after-commit-review")
    assert receipt["state"] == "completion_started", receipt
    assert "response" not in receipt, receipt


def test_foreign_block_intermediate_completion(root: Path) -> None:
    execution_id = start_ready_implementation(root, "foreign-intermediate")
    payload = review_ready_request(root, execution_id, "foreign-intermediate-review")
    original = command_dispatch.complete_command
    def after_child_commit(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt("crash after child commit")
    with patch("command_dispatch.complete_command", after_child_commit):
        try:
            invoke(payload)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("fault was not injected")
    block_execution(root, "STEP RUN STEP-001", expected_execution_id=execution_id)
    recovered = invoke(payload)
    assert_error(recovered, "STALE_SEMANTIC_RESULT")
    receipt = control_api._load_receipt(root, "foreign-intermediate-review")
    assert receipt["state"] == "completion_started", receipt
    assert "response" not in receipt, receipt


def test_active_receipts_are_not_evicted(root: Path) -> None:
    execution_id = start_ready_implementation(root, "active-receipt")
    reviewed = invoke(review_ready_request(root, execution_id, "active-receipt-review"))
    assert reviewed["handoff"]["command"] == "STEP IMPLEMENT STEP-001", reviewed
    with patch("control_api.MAX_PROPOSAL_RECEIPTS", 1):
        limited = proposal(root, execution_id, "active-receipt-new", "execution_result", {"result": "SUCCESS"})
        assert_error(limited, "PROPOSAL_RECEIPT_LIMIT")
        unchanged = invoke(review_ready_request(root, execution_id, "active-receipt-review"))
        assert unchanged["receipt"]["reused"] is True, unchanged
        changed = review_ready_request(root, execution_id, "active-receipt-review")
        changed["input"]["payload"]["rationale"] = "Другие canonical bytes."
        collision = invoke(changed)
        assert_error(collision, "PROPOSAL_ID_COLLISION")


def start_review_handoff(root: Path, prefix: str) -> tuple[str, dict]:
    execution_id = start_ready_implementation(root, prefix)
    planned = invoke(review_ready_request(root, execution_id, f"{prefix}-ready"))
    assert planned["handoff"]["command"] == "STEP IMPLEMENT STEP-001", planned
    (root / "src").mkdir(exist_ok=True)
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    implemented = proposal(root, execution_id, f"{prefix}-implement", "execution_result", {"result": "SUCCESS"})
    assert implemented["handoff"]["command"] == "STEP REVIEW STEP-001", implemented
    return execution_id, implemented


def test_review_completion_blocked(root: Path) -> None:
    execution_id, handoff = start_review_handoff(root, "review-blocked")
    required = handoff["handoff"]["context"]["deterministic"]["specializedReviewGate"]["required"]
    reviewed = proposal(root, execution_id, "review-blocked-report", "step_review", {
        "verdict": "pass",
        "findings": [],
        "verificationObservations": "Semantic review passed, evidence is incomplete.",
        "rationale": "Material defects не обнаружены, Completion Contract не доказан.",
        "specializedReviews": {
            kind: {"status": "pass", "evidence": "Scoped obligations проверены."}
            for kind in required
        },
    })
    assert reviewed["outcome"] == "BLOCKED", reviewed
    assert reviewed["receipt"]["state"] == "completed", reviewed
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "BLOCKED", status
    assert len(list((root / "planning/reviews/STEP-001").glob("REVIEW-*.md"))) == 1


def test_stale_proof_after_legacy_completion(root: Path) -> None:
    execution_id = start_ready_implementation(root, "legacy-transition")
    payload = review_ready_request(root, execution_id, "legacy-transition-review")
    original = control_api.complete_dispatch
    def after_child_commit(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt("crash after PLAN continuation")
    with patch("control_api.complete_dispatch", after_child_commit):
        try:
            invoke(payload)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("fault was not injected")
    (root / "src").mkdir(exist_ok=True)
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    legacy = command_dispatch.complete_dispatch(
        root, "STEP RUN STEP-001", "STEP IMPLEMENT STEP-001", "SUCCESS",
        execution_id=execution_id,
    )
    assert legacy["command"] == "STEP REVIEW STEP-001", legacy
    recovered = invoke(payload)
    assert_error(recovered, "STALE_SEMANTIC_RESULT")
    receipt = control_api._load_receipt(root, "legacy-transition-review")
    assert receipt["state"] == "completion_started", receipt
    assert "response" not in receipt, receipt


def test_review_completion_checks_intent_drift(root: Path) -> None:
    execution_id, handoff = start_review_handoff(root, "review-intent-drift")
    spec = importlib.util.spec_from_file_location(
        "control_api_intent_review_fixture", Path(__file__).with_name("semantic-artifacts-self-test.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    required = handoff["handoff"]["context"]["deterministic"]["specializedReviewGate"]["required"]
    written = write_step_review(root, "STEP-001", {
        "verdict": "fail",
        "findings": [module.valid_finding()],
        "verificationObservations": "Verification PASS проверен.",
        "rationale": "Подтверждён один material defect.",
        "specializedReviews": {
            kind: {"status": "pass", "evidence": "Scoped obligations проверены."}
            for kind in required
        },
    })
    assert written["status"] == "FAIL", written
    task = root / "planning/tasks/STEP-001.md"
    task.write_text(
        task.read_text(encoding="utf-8").replace(
            "Implement intent-aware resume.", "Changed contract after review.", 1,
        ),
        encoding="utf-8",
    )
    completed = command_dispatch.complete_dispatch(
        root, "STEP RUN STEP-001", "STEP REVIEW STEP-001", "FAIL",
        execution_id=execution_id,
    )
    assert completed["status"] == "BLOCKED", completed
    assert completed["reasonCode"] == "TASK_CONTRACT_CHANGED", completed


def test_step_review_fault_recovery(root: Path) -> None:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = started["executionId"]
    drafted = proposal(root, execution_id, "review-plan-draft", "plan_draft", {
        "implementationPlan": [{
            "title": "Обновить модуль", "actions": ["Изменить поведение."],
            "files": ["src/runtime.py"],
        }],
        "mutationPaths": ["src"],
        "verification": [{"kind": "command", "value": "python3 -V"}],
    })
    assert drafted["writer"]["status"] == "PASS", drafted
    planned = proposal(root, execution_id, "review-plan-ready", "planning_review", {
        "verdict": "pass", "findings": [], "rationale": "План покрывает критерии.",
    })
    assert planned["handoff"]["command"] == "STEP IMPLEMENT STEP-001", planned
    (root / "src").mkdir(exist_ok=True)
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    implemented = proposal(root, execution_id, "implement-result", "execution_result", {"result": "SUCCESS"})
    assert implemented["outcome"] == "SEMANTIC", implemented
    assert implemented["handoff"]["command"] == "STEP REVIEW STEP-001", implemented
    bypass = proposal(root, execution_id, "review-writer-bypass", "execution_result", {"result": "FAIL"})
    assert_error(bypass, "CANONICAL_WRITER_REQUIRED")
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "RUNNING", status
    assert not list((root / "planning/reviews/STEP-001").glob("REVIEW-*.md"))

    spec = importlib.util.spec_from_file_location(
        "control_api_review_fixture", Path(__file__).with_name("semantic-artifacts-self-test.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    required = implemented["handoff"]["context"]["deterministic"]["specializedReviewGate"]["required"]
    review_request = {
        "schemaVersion": 1,
        "operation": "SubmitSemanticProposal",
        "projectRoot": str(root),
        "gitRoot": str(root),
        "input": {
            "rootExecutionId": execution_id,
            "childExecutionId": execution_id,
            "proposalId": "step-review-after-writer",
            "proposalKind": "step_review",
            "payload": {
                "verdict": "fail",
                "findings": [module.valid_finding()],
                "verificationObservations": "Verification PASS проверен.",
                "rationale": "Подтверждён один material defect.",
                "specializedReviews": {
                    kind: {"status": "pass", "evidence": "Отдельная роль проверила scoped obligations."}
                    for kind in required
                },
            },
        },
    }
    original = control_api._save_receipt
    def lose_writer_result(receipt_root, receipt):
        if receipt.get("state") == "writer_committed":
            raise KeyboardInterrupt("crash after STEP REVIEW writer")
        original(receipt_root, receipt)
    try:
        with patch("control_api._save_receipt", lose_writer_result):
            invoke(review_request)
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("STEP REVIEW fault was not injected")

    recovered = invoke(review_request)
    assert recovered["outcome"] == "SEMANTIC", recovered
    assert recovered["handoff"]["command"] == "STEP FIX STEP-001", recovered
    assert recovered["writer"]["status"] == "FAIL", recovered
    reports = list((root / "planning/reviews/STEP-001").glob("REVIEW-*.md"))
    assert len(reports) == 1, reports


def test_git_fast_path_preserves_commit_proof(root: Path) -> None:
    handoff = command_dispatch.start_dispatch(root, "GIT COMMIT > GIT PUSH > GIT PR")
    assert handoff["status"] == "SEMANTIC", handoff
    assert handoff["command"] == "GIT COMMIT", handoff
    execution_id = handoff["executionId"]
    (root / "commit-proof.txt").write_text("new commit\n", encoding="utf-8")
    git(root, "add", "commit-proof.txt")
    git(root, "commit", "-qm", "test commit proof")
    with patch("command_dispatch.execute_push", return_value={
        "status": "SUCCESS", "action": "push", "mutated": True,
    }):
        completed = proposal(root, execution_id, "git-commit-proof", "execution_result", {"result": "SUCCESS"})
    assert completed["outcome"] == "SEMANTIC", completed
    assert completed["handoff"]["command"] == "GIT PR", completed
    assert completed["receipt"]["state"] == "completed", completed


def test_concurrent_identical_requests(root: Path) -> None:
    execution_id, payload = operational_request(root, "concurrent-same")
    cli = root / ".harness/tools/control-api.py"
    before = len(list((root / "planning/audits").glob("AUDIT-*.md")))
    def call(_):
        return subprocess.run(
            [sys.executable, str(cli)], cwd=root, input=json.dumps(payload),
            text=True, capture_output=True, timeout=30, check=False,
        )
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        completed = list(pool.map(call, range(2)))
    results = []
    for proc in completed:
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        assert proc.stderr == "", proc.stderr
        results.append(json.loads(proc.stdout))
    assert all(item["outcome"] == "DONE" for item in results), results
    assert len(list((root / "planning/audits").glob("AUDIT-*.md"))) == before + 1, results
    assert results[0]["writer"] == results[1]["writer"], results
    assert sorted(item["receipt"]["reused"] for item in results) == [False, True], results


def ready_implementation(root: Path, prefix: str) -> str:
    execution_id = start_ready_implementation(root, prefix)
    planned = invoke(review_ready_request(root, execution_id, f"{prefix}-ready"))
    assert planned["handoff"]["command"] == "STEP IMPLEMENT STEP-001", planned
    return execution_id


def test_out_of_scope_untracked_is_not_cached(root: Path) -> None:
    execution_id = ready_implementation(root, "scope-untracked")
    (root / "src").mkdir(exist_ok=True)
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "outside.txt").write_text("valuable user data\n", encoding="utf-8")
    blocked = proposal(root, execution_id, "scope-untracked-result", "execution_result", {"result": "SUCCESS"})
    assert_error(blocked, "OUT_OF_SCOPE_MUTATION")
    assert (root / "outside.txt").read_text(encoding="utf-8") == "valuable user data\n"
    (root / "outside.txt").unlink()
    completed = proposal(root, execution_id, "scope-untracked-result", "execution_result", {"result": "SUCCESS"})
    assert completed["outcome"] == "SEMANTIC", completed
    assert completed["handoff"]["command"] == "STEP REVIEW STEP-001", completed


def test_out_of_scope_rename_checks_destination(root: Path) -> None:
    (root / "src").mkdir(exist_ok=True)
    (root / "src/allowed.txt").write_text("base\n", encoding="utf-8")
    git(root, "add", "src/allowed.txt")
    git(root, "commit", "-qm", "allowed rename source")
    execution_id = ready_implementation(root, "scope-rename")
    git(root, "mv", "src/allowed.txt", "outside.txt")
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    blocked = proposal(root, execution_id, "scope-rename-result", "execution_result", {"result": "SUCCESS"})
    assert_error(blocked, "OUT_OF_SCOPE_MUTATION")
    assert (root / "outside.txt").is_file()


def test_out_of_scope_symlink_escape(root: Path) -> None:
    execution_id = ready_implementation(root, "scope-symlink")
    (root / "src").mkdir(exist_ok=True)
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    outside_root = Path(tempfile.mkdtemp(prefix="mutation-scope-outside-"))
    link = root / "src/escape"
    if os.name == "nt":
        outside_root.joinpath("escape.txt").write_text("outside\n", encoding="utf-8")
        junction = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside_root)],
            text=True, capture_output=True, check=False,
        )
        assert junction.returncode == 0, junction
    else:
        outside = outside_root / "escape.txt"
        outside.write_text("outside\n", encoding="utf-8")
        link.symlink_to(outside)
    blocked = proposal(root, execution_id, "scope-symlink-result", "execution_result", {"result": "SUCCESS"})
    assert_error(blocked, "OUT_OF_SCOPE_MUTATION")
    assert link.exists()


def test_ready_scope_cannot_be_widened(root: Path) -> None:
    execution_id = ready_implementation(root, "scope-widened")
    task = root / "planning/tasks/STEP-001.md"
    task.write_text(
        task.read_text(encoding="utf-8").replace("mutation_paths:\n  - src", "mutation_paths:\n  - src\n  - outside", 1),
        encoding="utf-8",
    )
    (root / "src").mkdir(exist_ok=True)
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "outside").mkdir()
    (root / "outside/forbidden.txt").write_text("forbidden\n", encoding="utf-8")
    blocked = proposal(root, execution_id, "scope-widened-result", "execution_result", {"result": "SUCCESS"})
    assert_error(blocked, "TASK_CONTRACT_CHANGED")
    assert (root / "outside/forbidden.txt").is_file()


def test_unattended_dirty_snapshot_and_legacy_gate(root: Path) -> None:
    task = root / "planning/tasks/STEP-001.md"
    original = task.read_text(encoding="utf-8")
    task.write_text(original.replace("mutation_paths:\n  - src\n", "", 1), encoding="utf-8")
    legacy = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert_error(legacy, "MUTATION_PATHS_REQUIRED")
    task.write_text(original, encoding="utf-8")
    (root / "dirty.txt").write_text("pre-existing\n", encoding="utf-8")
    dirty = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert_error(dirty, "DIRTY_IMPLEMENTATION_BASELINE")
    context = request(root, "GetProjectContext")
    started = request(root, "StartOrResumeStepRun", {
        "stepId": "STEP-001", "inputSnapshot": context["inputSnapshot"],
    })
    assert started["outcome"] == "SEMANTIC", started


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="control-api-") as tmp:
        root = Path(tmp).resolve()
        fixture(root)
        test_envelope_and_roots(root)
        test_cli_errors(root)
    with tempfile.TemporaryDirectory(prefix="control-api-step-") as tmp:
        root = Path(tmp).resolve()
        fixture(root)
        step_fixture(root)
        test_step_lifecycle_and_receipts(root)
    with tempfile.TemporaryDirectory(prefix="control-api-faults-") as tmp:
        root = Path(tmp).resolve()
        fixture(root)
        test_fault_recovery(root)
        test_terminal_recovery_does_not_use_new_invocation(root)
        test_rejected_receipt_is_evictable(root)
        test_completion_recovery_requires_proposal_proof(root)
        test_foreign_block_before_completion_start(root)
        test_artifact_inode_replacement_is_blocked(root)
        test_artifact_path_escape_is_blocked(root)
        test_git_fast_path_preserves_commit_proof(root)
        test_concurrent_identical_requests(root)
    for point in ("after_reservation", "after_report", "after_writer", "after_child_commit"):
        with tempfile.TemporaryDirectory(prefix=f"control-api-plan-{point}-") as tmp:
            root = Path(tmp).resolve()
            fixture(root)
            step_fixture(root)
            test_planning_review_fault_recovery(root, point)
    with tempfile.TemporaryDirectory(prefix="control-api-step-review-") as tmp:
        root = Path(tmp).resolve()
        fixture(root)
        step_fixture(root)
        test_step_review_fault_recovery(root)
    for scenario in (
        test_foreign_block_after_completion,
        test_foreign_block_intermediate_completion,
        test_active_receipts_are_not_evicted,
        test_rejected_completion_is_not_cached,
        test_review_completion_blocked,
        test_stale_proof_after_legacy_completion,
        test_review_completion_checks_intent_drift,
        test_out_of_scope_untracked_is_not_cached,
        test_out_of_scope_rename_checks_destination,
        test_out_of_scope_symlink_escape,
        test_ready_scope_cannot_be_widened,
        test_unattended_dirty_snapshot_and_legacy_gate,
    ):
        with tempfile.TemporaryDirectory(prefix="control-api-authority-") as tmp:
            root = Path(tmp).resolve()
            fixture(root)
            step_fixture(root)
            scenario(root)
    print("control-api-self-test: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
