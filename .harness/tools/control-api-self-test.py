#!/usr/bin/env python3
"""Регрессионные проверки typed Control API и crash-safe proposal receipts."""
from __future__ import annotations

import ast
import concurrent.futures
import hashlib
import hmac
import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

import command_dispatch
import control_api
from control_api import invoke
from execution_status import block_execution, load_status, start_execution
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


def test_reason_code_mapping() -> None:
    expected_kinds = {
        "human_input", "contract_conflict", "environment", "external_effect_ambiguous",
        "budget_exhausted", "out_of_scope_mutation", "policy_forbidden", "unrecoverable_state",
    }
    mapping = control_api.BLOCKER_REASON_KINDS
    required_kinds = {
        "REQUIRED_CAPABILITY_UNAVAILABLE": "environment",
        "CANONICAL_REENTRY_UNPROVEN": "unrecoverable_state",
        "VERIFICATION_CONTENT_IDENTITY_INVALID": "contract_conflict",
        "HUMAN_INPUT_INVALID": "contract_conflict",
        "VERIFICATION_COMMAND_AMBIGUOUS": "contract_conflict",
        "VERIFICATION_COMMAND_EVIDENCE_AMBIGUOUS": "contract_conflict",
        "SOURCE_TAG_MOVED": "contract_conflict",
    }
    for reason_code, expected_kind in required_kinds.items():
        assert mapping.get(reason_code) == expected_kind, reason_code
    assert sum(len(codes) for codes in control_api._REASON_KIND_GROUPS.values()) == len(mapping)
    assert expected_kinds == set(control_api.BLOCKER_KINDS)
    assert all(kind in expected_kinds for kind in mapping.values())
    for reason_code, expected_kind in mapping.items():
        blocker = control_api._blocker(reason_code)
        assert blocker["blockerKind"] == expected_kind, reason_code
        assert blocker["resumableAfterInput"] is (expected_kind == "human_input"), reason_code
    assert control_api._blocker("FUTURE_UNKNOWN_REASON") == {
        "blockerKind": "unrecoverable_state",
        "resumableAfterInput": False,
    }

    def literal_codes(node: ast.AST) -> set[str]:
        return {
            item.value for item in ast.walk(node)
            if isinstance(item, ast.Constant)
            and isinstance(item.value, str)
            and re.fullmatch(r"[A-Z][A-Z0-9_]*[A-Z0-9]", item.value)
        }

    def target_names(node: ast.AST) -> set[str]:
        if isinstance(node, ast.Name):
            return {node.id}
        if isinstance(node, ast.Attribute):
            return {node.attr}
        return set()

    discovered = set()
    code_targets = {
        "code", "reason", "reason_code", "reasonCode", "blocked_code", "blockedCode",
        "missing_code", "missingCode", "fallback_reason", "fallbackReason",
    }
    for path in (SOURCE / ".harness/tools").glob("*.py"):
        if path.name.endswith("-self-test.py"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values):
                    if isinstance(key, ast.Constant) and key.value == "reasonCode":
                        discovered.update(literal_codes(value))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(target_names(target) & code_targets for target in targets):
                    discovered.update(literal_codes(node.value))
            elif isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple) and len(node.value.elts) == 3:
                discovered.update(literal_codes(node.value.elts[1]))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = [*node.args.posonlyargs, *node.args.args]
                for arg, default in zip(reversed(args), reversed(node.args.defaults)):
                    if arg.arg in code_targets:
                        discovered.update(literal_codes(default))
                for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                    if arg.arg in code_targets and default is not None:
                        discovered.update(literal_codes(default))
            elif isinstance(node, ast.Call):
                function_name = node.func.id if isinstance(node.func, ast.Name) else (
                    node.func.attr if isinstance(node.func, ast.Attribute) else ""
                )
                if function_name == "decision" and len(node.args) >= 2:
                    if isinstance(node.args[0], ast.Constant) and node.args[0].value == "blocked":
                        discovered.update(literal_codes(node.args[1]))
                if function_name.endswith("Error") and node.args:
                    discovered.update(literal_codes(node.args[0]))
                if function_name == "get" and len(node.args) >= 2:
                    if isinstance(node.args[0], ast.Constant) and node.args[0].value == "reasonCode":
                        discovered.update(literal_codes(node.args[1]))
                if function_name == "getattr" and len(node.args) >= 3:
                    if isinstance(node.args[1], ast.Constant) and node.args[1].value == "code":
                        discovered.update(literal_codes(node.args[2]))
                for keyword in node.keywords:
                    if keyword.arg in code_targets:
                        discovered.update(literal_codes(keyword.value))
    non_blockers = {
        "CHAIN_COMPLETE", "CHAIN_CONDITION_NOT_MET", "CHAIN_NEXT_SEGMENT",
        "CORRUPTED", "INCOMPATIBLE", "UNAVAILABLE",
        "EXECUTION_COMPLETE", "EXPLICIT_REQUEST", "EXPLICIT_REQUEST_REQUIRED",
        "INDEPENDENT_RECHECK", "PLAN_SCOPE_CHANGED",
        "HANDOFF_PROVEN_NOT_EXECUTION", "HANDOFF_WRITTEN_NOT_PUBLISHED",
        "MANUAL_CONTINUATION_EXTERNAL_STATE", "MANUAL_CONTINUATION_UNCHANGED",
        "MULTIPLE_RECOVERY_CANDIDATES", "NO_IN_PROGRESS_STEP", "ORCHESTRATION_CONTINUE",
        "ORCHESTRATION_CTS_TRANSITION", "OUTPUT_CONTRACT_VALID", "PASS", "POLICY_DISABLED",
        "PROGRESS_SNAPSHOT_UNAVAILABLE", "RECOVERY_CANDIDATE_REQUIRES_INSPECTION",
        "RESUME_STEP_EXECUTION", "RISK_CONDITION", "RISK_CONDITION_NOT_MET",
        "SINGLE_COMMAND_COMPLETE", "STEP_ALREADY_COMPLETED", "STEP_RECOMMENDATION",
    }
    unmapped = discovered - non_blockers - set(mapping)
    assert not unmapped, sorted(unmapped)


def test_envelope_and_roots(root: Path) -> None:
    context = request(root, "GetProjectContext")
    assert context["status"] == "PASS", context
    assert context["outcome"] == "PASS", context
    assert context["projectRoot"] == str(root.resolve()), context
    assert context["gitRoot"] == str(root.resolve()), context
    assert "StartOrResumeStepRun" in context["operations"], context
    assert "SubmitHumanInput" in context["operations"], context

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

    step_fixture(root)
    cp1252_env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}

    def cp1252_cli(envelope: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(cli)], cwd=root,
            input=json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
            capture_output=True, timeout=60, check=False, env=cp1252_env,
        )

    started = cp1252_cli(_envelope(root, "StartOrResumeStepRun", {"stepId": "STEP-001"}))
    assert started.returncode == 0 and started.stderr == b"", started
    execution_id = json.loads(started.stdout.decode("utf-8"))["executionId"]
    drafted = cp1252_cli(_proposal_envelope(
        root, execution_id, "cli-utf8-plan-draft", "plan_draft",
        {
            "implementationPlan": [{
                "title": "Обновить модуль", "actions": ["Изменить поведение."],
                "files": ["src/runtime.py"],
            }],
            "mutationPaths": ["src"],
            "verification": [{"kind": "command", "value": "python3 -V"}],
        },
    ))
    assert drafted.returncode == 0 and drafted.stderr == b"", drafted
    payload = json.loads(drafted.stdout.decode("utf-8"))
    assert payload["status"] != "BLOCKED", payload
    assert "Обновить модуль" in json.dumps(payload, ensure_ascii=False), payload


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

    question = {
        "id": "q-owner",
        "prompt": "Какой вариант принять?",
        "choices": ["Первый", "Второй"],
        "affectedArtifacts": ["REQ-001"],
    }
    blocked = request(root, "BlockExecution", {
        "executionId": execution_id,
        "reasonCode": "HUMAN_INPUT_REQUIRED",
        "message": "Нужно решение владельца.",
        "details": {"question": question},
    })
    assert blocked["outcome"] == "BLOCKED", blocked
    blocker = blocked["blocker"]
    assert blocker["blockerKind"] == "human_input", blocked
    assert blocker["resumableAfterInput"] is True, blocked
    assert blocker["question"] == question, blocked
    assert blocker["blockerId"].startswith("block-"), blocked
    assert blocked["blockedBy"]["reasonCode"] == "HUMAN_INPUT_REQUIRED", blocked
    blockers = request(root, "ListHumanBlockers")
    assert blockers["blockers"] == [{
        "executionId": execution_id,
        "rootCommand": "STEP RUN STEP-001",
        "command": "STEP IMPLEMENT STEP-001",
        "reasonCode": "HUMAN_INPUT_REQUIRED",
        "message": "Нужно решение владельца.",
        "requiresHuman": True,
        "details": {"question": question, "blocker": blocker},
        "blocker": blocker,
    }], blockers

    automatic = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert_error(automatic, "HUMAN_INPUT_REQUIRED")
    wrong_execution = submit_answer(root, "exec-other", blocker["blockerId"], "Первый")
    assert_error(wrong_execution, "STALE_HUMAN_INPUT")
    wrong_blocker = submit_answer(root, execution_id, "block-other", "Первый")
    assert_error(wrong_blocker, "STALE_HUMAN_INPUT")
    invalid = submit_answer(root, execution_id, blocker["blockerId"], "Третий")
    assert_error(invalid, "HUMAN_INPUT_INVALID")

    continued = submit_answer(root, execution_id, blocker["blockerId"], "Первый")
    assert continued["outcome"] == "SEMANTIC", continued
    assert continued["executionId"] == execution_id, continued
    assert continued["handoff"]["humanInput"] == {
        "blockerId": blocker["blockerId"], "answer": "Первый",
    }, continued
    assert continued["receipt"]["reused"] is False, continued
    repeated = submit_answer(root, execution_id, blocker["blockerId"], "Первый")
    assert repeated == {**continued, "receipt": {**continued["receipt"], "reused": True}}, repeated
    changed = submit_answer(root, execution_id, blocker["blockerId"], "Второй")
    assert_error(changed, "STALE_HUMAN_INPUT")
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "RUNNING", status


def block_human(root: Path, execution_id: str, question_id: str) -> dict:
    blocked = request(root, "BlockExecution", {
        "executionId": execution_id,
        "reasonCode": "HUMAN_INPUT_REQUIRED",
        "message": "Нужен ответ владельца.",
        "details": {"question": {
            "id": question_id,
            "prompt": f"Ответ для {question_id}",
            "choices": [],
            "affectedArtifacts": ["STEP-001"],
        }},
    })
    assert blocked["outcome"] == "BLOCKED", blocked
    return blocked["blocker"]


def submit_answer(root: Path, execution_id: str, blocker_id: str, answer: str) -> dict:
    return request(root, "SubmitHumanInput", {
        "executionId": execution_id,
        "blockerId": blocker_id,
        "answer": answer,
    })


def test_semantic_error_has_typed_blocker(root: Path) -> None:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = started["executionId"]
    rejected = proposal(root, execution_id, "invalid-semantic-field", "plan_draft", {
        "implementationPlan": [{
            "title": "", "actions": ["Изменить поведение."], "files": ["src/runtime.py"],
        }],
        "mutationPaths": ["src"],
        "verification": [{"kind": "command", "value": "python3 -V"}],
    })
    assert_error(rejected, "SEMANTIC_FIELD_INVALID")
    assert rejected["blocker"]["blockerKind"] == "contract_conflict", rejected


def test_block_execution_is_atomic_with_human_resume(root: Path) -> None:
    execution_id = start_execution(root, "PROJECT RECONCILE")["executionId"]
    entered = threading.Event()
    release = threading.Event()
    second_done = threading.Event()
    original = control_api.block_execution

    def delayed_block(*args, **kwargs):
        entered.set()
        assert release.wait(5), "timed out waiting for concurrent resume"
        return original(*args, **kwargs)

    def human_cycle():
        blocked = request(root, "BlockExecution", {
            "executionId": execution_id,
            "reasonCode": "HUMAN_INPUT_REQUIRED",
            "message": "Второй blocker",
            "details": {"question": {
                "id": "q-atomic-race", "prompt": "Ответ", "choices": [], "affectedArtifacts": [],
            }},
        })
        if blocked["outcome"] != "BLOCKED" or "blockedBy" not in blocked:
            second_done.set()
            return blocked
        result = submit_answer(root, execution_id, blocked["blocker"]["blockerId"], "Ответ")
        second_done.set()
        return result

    with patch("control_api.block_execution", delayed_block):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(request, root, "BlockExecution", {
                "executionId": execution_id,
                "reasonCode": "OUT_OF_SCOPE_MUTATION",
                "message": "Первый blocker",
                "details": {},
            })
            assert entered.wait(5)
            second = pool.submit(human_cycle)
            second_done.wait(0.2)
            release.set()
            first_result = first.result(timeout=10)
            second_result = second.result(timeout=10)
    assert first_result["outcome"] == "BLOCKED", first_result
    assert first_result["blocker"]["blockerKind"] == "out_of_scope_mutation", first_result
    assert_error(second_result, "STALE_SEMANTIC_RESULT")
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "BLOCKED", status
    assert status["blocker"] == first_result["blocker"], status
    assert status["commandStatus"] == "blocked", status


def test_non_resumable_blockers(root: Path) -> None:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = started["executionId"]
    oversized = request(root, "BlockExecution", {
        "executionId": execution_id,
        "reasonCode": "OUT_OF_SCOPE_MUTATION",
        "message": "x" * control_api.MAX_DETAILS_BYTES,
        "details": {},
    })
    assert_error(oversized, "DETAILS_TOO_LARGE")
    assert oversized["blocker"]["blockerKind"] == "budget_exhausted", oversized
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "RUNNING", status

    invalid_question = request(root, "BlockExecution", {
        "executionId": execution_id,
        "reasonCode": "OUT_OF_SCOPE_MUTATION",
        "message": "Есть вне-scope файл.",
        "details": {"question": {
            "id": "q-forbidden", "prompt": "Недопустимый вопрос", "choices": [], "affectedArtifacts": [],
        }},
    })
    assert_error(invalid_question, "BLOCKER_INVALID")
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "RUNNING", status

    blocked = request(root, "BlockExecution", {
        "executionId": execution_id,
        "reasonCode": "SIDE_EFFECT_RECOVERY_AMBIGUOUS",
        "message": "Side effect не подтверждён.",
        "details": {"operation": "push"},
    })
    blocker = blocked["blocker"]
    assert blocker == {
        "blockerId": blocker["blockerId"],
        "blockerKind": "external_effect_ambiguous",
        "resumableAfterInput": False,
    }, blocked
    answer = submit_answer(root, execution_id, blocker["blockerId"], "Продолжи")
    assert_error(answer, "BLOCKER_NOT_RESUMABLE")
    retry = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert_error(retry, "BLOCKER_RETRY_FORBIDDEN")
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["executionId"] == execution_id, status
    assert status["blocker"] == blocker, status


def test_question_validation_and_unknown_blocker(root: Path) -> None:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = started["executionId"]
    valid_question = {
        "id": "q-valid", "prompt": "Выбери ответ", "choices": [], "affectedArtifacts": [],
    }
    invalid_questions = [
        None,
        "Текстовый вопрос",
        {**valid_question, "extra": "forbidden"},
        {**valid_question, "choices": [""]},
        {**valid_question, "affectedArtifacts": ["REQ-001", "REQ-001"]},
    ]
    for question in invalid_questions:
        details = {} if question is None else {"question": question}
        rejected = request(root, "BlockExecution", {
            "executionId": execution_id,
            "reasonCode": "HUMAN_INPUT_REQUIRED",
            "message": "Нужен ответ.",
            "details": details,
        })
        assert_error(rejected, "BLOCKER_INVALID")
        status = request(root, "GetExecutionStatus", {"executionId": execution_id})
        assert status["outcome"] == "RUNNING", status

    blocked = request(root, "BlockExecution", {
        "executionId": execution_id,
        "reasonCode": "FUTURE_UNKNOWN_REASON",
        "message": "Новый код ещё не классифицирован.",
        "details": {},
    })
    assert blocked["blocker"]["blockerKind"] == "unrecoverable_state", blocked
    assert blocked["blocker"]["resumableAfterInput"] is False, blocked
    retry = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert_error(retry, "BLOCKER_RETRY_FORBIDDEN")


def test_human_input_crash_before_resume(root: Path) -> None:
    execution_id = start_execution(root, "PROJECT RECONCILE")["executionId"]
    blocker = block_human(root, execution_id, "q-before-resume")
    try:
        with patch("control_api.resume_human_execution", side_effect=KeyboardInterrupt("crash before resume")):
            submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("crash before resume was not injected")
    recovered = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert recovered["outcome"] == "SEMANTIC", recovered
    status = load_status(root, read_only=True)
    execution = next(item for item in status["executions"] if item["executionId"] == execution_id)
    assert execution["current"]["attempt"] == 2, execution


def test_root_human_input_increments_attempt_once(root: Path) -> None:
    execution_id = start_execution(root, "PROJECT RECONCILE")["executionId"]
    blocker = block_human(root, execution_id, "q-root-attempt")
    continued = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert continued["outcome"] == "SEMANTIC", continued
    status = load_status(root, read_only=True)
    execution = next(item for item in status["executions"] if item["executionId"] == execution_id)
    assert execution["current"]["attempt"] == 2, execution


def test_human_input_retry_after_transition_is_stale(root: Path) -> None:
    execution_id = ready_implementation(root, "human-input-moved")
    blocker = block_human(root, execution_id, "q-moved-command")
    original = control_api._save_receipt
    def crash_after_resume(receipt_root, receipt):
        if receipt.get("proposalKind") == "human_input" and receipt.get("state") == "completed":
            raise KeyboardInterrupt("crash after human-input resume")
        original(receipt_root, receipt)
    try:
        with patch("control_api._save_receipt", crash_after_resume):
            submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("human-input crash was not injected")
    (root / "src").mkdir(exist_ok=True)
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    moved = proposal(root, execution_id, "human-input-moved-result", "execution_result", {"result": "SUCCESS"})
    assert moved["handoff"]["command"] == "STEP REVIEW STEP-001", moved
    stale = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert_error(stale, "STALE_HUMAN_INPUT")
    receipt = control_api._load_receipt(root, control_api._human_input_receipt_id(execution_id, blocker["blockerId"]))
    assert receipt["state"] == "resume_started", receipt
    assert "response" not in receipt, receipt


def test_legacy_non_human_question_remains_readable(root: Path) -> None:
    execution_id = start_execution(root, "PROJECT RECONCILE")["executionId"]
    block_execution(root, "PROJECT RECONCILE", expected_execution_id=execution_id, details={
        "reasonCode": "OUT_OF_SCOPE_MUTATION",
        "message": "Legacy blocker",
        "requiresHuman": True,
        "details": {"question": "legacy free text"},
    })
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "BLOCKED", status
    assert status["blocker"]["blockerKind"] == "out_of_scope_mutation", status
    assert "question" not in status["blocker"], status
    assert status["blockedBy"]["details"]["question"] == "legacy free text", status
    blockers = request(root, "ListHumanBlockers")
    assert blockers["blockers"][0]["blocker"] == status["blocker"], blockers


def test_legacy_human_blocker_resumes_and_replays(root: Path) -> None:
    execution_id = start_execution(root, "PROJECT RECONCILE")["executionId"]
    block_execution(root, "PROJECT RECONCILE", expected_execution_id=execution_id, details={
        "reasonCode": "HUMAN_INPUT_REQUIRED",
        "message": "Legacy human blocker",
        "requiresHuman": True,
        "details": {"question": "Старый текстовый вопрос"},
    })
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    blocker = status["blocker"]
    assert blocker["question"]["id"] == "q-legacy", status
    continued = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert continued["outcome"] == "SEMANTIC", continued
    repeated = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert repeated["receipt"]["reused"] is True, repeated


def test_legacy_human_blocker_budget_is_checked(root: Path) -> None:
    execution_id = start_execution(root, "PROJECT RECONCILE")["executionId"]
    block_execution(root, "PROJECT RECONCILE", expected_execution_id=execution_id, details={
        "reasonCode": "HUMAN_INPUT_REQUIRED",
        "message": "Legacy human blocker",
        "requiresHuman": True,
        "details": {"question": "Старый вопрос"},
    })
    status_path = root / ".harness/local/execution/execution-status.json"
    persisted = json.loads(status_path.read_text(encoding="utf-8"))
    execution = next(item for item in persisted["executions"] if item["executionId"] == execution_id)
    execution["blockedBy"]["details"]["question"] = "x" * control_api.MAX_DETAILS_BYTES
    status_path.write_text(json.dumps(persisted), encoding="utf-8")
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    continued = submit_answer(root, execution_id, status["blocker"]["blockerId"], "Ответ")
    assert_error(continued, "DETAILS_TOO_LARGE")
    assert continued["blocker"]["blockerKind"] == "budget_exhausted", continued
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "BLOCKED", status


def test_root_step_run_crash_replays_with_one_attempt(root: Path) -> None:
    task = root / "planning/tasks/STEP-001.md"
    task.write_text(
        task.read_text(encoding="utf-8").replace("type: implementation", "type: adr", 1),
        encoding="utf-8",
    )
    git(root, "add", "planning/tasks/STEP-001.md")
    git(root, "commit", "-qm", "ADR root fixture")
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert started["handoff"]["command"] == "STEP RUN STEP-001", started
    execution_id = started["executionId"]
    blocker = block_human(root, execution_id, "q-root-step-run")
    original = control_api._save_receipt
    def crash_after_resume(receipt_root, receipt):
        if receipt.get("proposalKind") == "human_input" and receipt.get("state") == "completed":
            raise KeyboardInterrupt("crash after root STEP RUN resume")
        original(receipt_root, receipt)
    try:
        with patch("control_api._save_receipt", crash_after_resume):
            submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("root STEP RUN crash was not injected")
    recovered = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert recovered["outcome"] == "SEMANTIC", recovered
    status = load_status(root, read_only=True)
    execution = next(item for item in status["executions"] if item["executionId"] == execution_id)
    assert execution["current"]["command"] == "STEP RUN STEP-001", execution
    assert execution["current"]["attempt"] == 2, execution
    assert execution["humanInput"]["attempt"] == 2, execution


def test_coding_root_step_run_uses_orchestration(root: Path) -> None:
    execution_id = start_execution(root, "STEP RUN STEP-001")["executionId"]
    blocker = block_human(root, execution_id, "q-coding-root")
    continued = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert continued["outcome"] == "SEMANTIC", continued
    assert continued["handoff"]["command"] == "STEP PLAN STEP-001", continued
    status = load_status(root, read_only=True)
    execution = next(item for item in status["executions"] if item["executionId"] == execution_id)
    assert execution["current"]["command"] == "STEP PLAN STEP-001", execution
    assert execution["current"]["attempt"] == 1, execution
    assert "humanInput" not in execution, execution


def test_completed_human_input_is_stale_after_new_blocker(root: Path) -> None:
    execution_id = start_execution(root, "PROJECT RECONCILE")["executionId"]
    first = block_human(root, execution_id, "q-first-completed")
    continued = submit_answer(root, execution_id, first["blockerId"], "Первый ответ")
    assert continued["outcome"] == "SEMANTIC", continued
    second = block_human(root, execution_id, "q-second-completed")
    replay = submit_answer(root, execution_id, first["blockerId"], "Первый ответ")
    assert_error(replay, "STALE_HUMAN_INPUT")
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "BLOCKED", status
    assert status["blocker"]["blockerId"] == second["blockerId"], status


def test_coding_root_step_run_crash_replays(root: Path) -> None:
    execution_id = start_execution(root, "STEP RUN STEP-001")["executionId"]
    blocker = block_human(root, execution_id, "q-coding-root-crash")
    original = control_api._save_receipt
    def crash_after_transition(receipt_root, receipt):
        if receipt.get("proposalKind") == "human_input" and receipt.get("state") == "completed":
            raise KeyboardInterrupt("crash after coding root transition")
        original(receipt_root, receipt)
    try:
        with patch("control_api._save_receipt", crash_after_transition):
            submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("coding root crash was not injected")
    status = load_status(root, read_only=True)
    execution = next(item for item in status["executions"] if item["executionId"] == execution_id)
    assert execution["current"]["command"] == "STEP PLAN STEP-001", execution
    recovered = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert recovered["outcome"] == "SEMANTIC", recovered
    assert recovered["handoff"]["command"] == "STEP PLAN STEP-001", recovered
    assert recovered["handoff"]["humanInput"]["answer"] == "Ответ", recovered
    repeated = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert repeated["receipt"]["reused"] is True, repeated
    status = load_status(root, read_only=True)
    execution = next(item for item in status["executions"] if item["executionId"] == execution_id)
    assert execution["current"]["attempt"] == 1, execution


def test_coding_root_crash_proof_expires_after_external_transition(root: Path) -> None:
    execution_id = start_execution(root, "STEP RUN STEP-001")["executionId"]
    blocker = block_human(root, execution_id, "q-coding-root-external")
    original = control_api._save_receipt
    def crash_after_transition(receipt_root, receipt):
        if receipt.get("proposalKind") == "human_input" and receipt.get("state") == "completed":
            raise KeyboardInterrupt("crash after coding root transition")
        original(receipt_root, receipt)
    try:
        with patch("control_api._save_receipt", crash_after_transition):
            submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("coding root crash was not injected")
    drafted = proposal(root, execution_id, "coding-root-external-draft", "plan_draft", {
        "implementationPlan": [{
            "title": "Обновить модуль", "actions": ["Изменить поведение."],
            "files": ["src/runtime.py"],
        }],
        "mutationPaths": ["src"],
        "verification": [{"kind": "command", "value": "python3 -V"}],
    })
    assert drafted["writer"]["status"] == "PASS", drafted
    moved = invoke(review_ready_request(root, execution_id, "coding-root-external-ready"))
    assert moved["handoff"]["command"] == "STEP IMPLEMENT STEP-001", moved
    stale = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert_error(stale, "STALE_HUMAN_INPUT")


def test_terminal_root_crash_replays(root: Path) -> None:
    execution_id = start_execution(root, "HARNESS STATUS")["executionId"]
    blocker = block_human(root, execution_id, "q-terminal-root-crash")
    original = control_api._save_receipt
    original_responses = []
    def crash_after_terminal(receipt_root, receipt):
        if receipt.get("proposalKind") == "human_input" and receipt.get("state") == "completed":
            original_responses.append(receipt["response"])
            raise KeyboardInterrupt("crash after terminal root commit")
        original(receipt_root, receipt)
    try:
        with patch("control_api._save_receipt", crash_after_terminal):
            submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("terminal root crash was not injected")
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "DONE", status
    recovered = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert recovered["outcome"] == "DONE", recovered
    assert len(original_responses) == 1, original_responses
    assert recovered["result"] == original_responses[0], (recovered, original_responses[0])
    assert recovered["receipt"]["reused"] is False, recovered
    repeated = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert repeated["receipt"]["reused"] is True, repeated


def test_completed_human_receipt_survives_terminal_compaction(root: Path) -> None:
    execution_id = start_execution(root, "PROJECT RECONCILE")["executionId"]
    blocker = block_human(root, execution_id, "q-terminal-compaction")
    continued = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert continued["outcome"] == "SEMANTIC", continued
    completed = command_dispatch.complete_dispatch(
        root, "PROJECT RECONCILE", "PROJECT RECONCILE", "FAIL",
        execution_id=execution_id,
    )
    assert completed["status"] == "DONE", completed
    for index in range(101):
        current_id = start_execution(root, "PROJECT RECONCILE")["executionId"]
        terminal = command_dispatch.complete_dispatch(
            root, "PROJECT RECONCILE", "PROJECT RECONCILE", "FAIL",
            execution_id=current_id,
        )
        assert terminal["status"] == "DONE", (index, terminal)
    status = load_status(root, read_only=True)
    assert len(status["recentTerminals"]) == 100, len(status["recentTerminals"])
    assert all(item["executionId"] != execution_id for item in status["recentTerminals"])
    replay = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert replay == {**continued, "receipt": {**continued["receipt"], "reused": True}}, replay


def test_human_input_proof_expires_after_fix_review_cycle(root: Path) -> None:
    execution_id, handoff = start_review_handoff(root, "human-proof-cycle")
    blocker = block_human(root, execution_id, "q-proof-cycle")
    original = control_api._save_receipt
    def crash_after_resume(receipt_root, receipt):
        if receipt.get("proposalKind") == "human_input" and receipt.get("state") == "completed":
            raise KeyboardInterrupt("crash after REVIEW human-input resume")
        original(receipt_root, receipt)
    try:
        with patch("control_api._save_receipt", crash_after_resume):
            submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("REVIEW human-input crash was not injected")

    spec = importlib.util.spec_from_file_location(
        "control_api_human_cycle_fixture", Path(__file__).with_name("semantic-artifacts-self-test.py"),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    required = handoff["handoff"]["context"]["deterministic"]["specializedReviewGate"]["required"]
    reviewed = proposal(root, execution_id, "human-proof-cycle-review", "step_review", {
        "verdict": "fail",
        "findings": [module.valid_finding()],
        "verificationObservations": "Verification PASS проверен.",
        "rationale": "Подтверждён один material defect.",
        "specializedReviews": {
            kind: {"status": "pass", "evidence": "Scoped obligations проверены."}
            for kind in required
        },
    })
    assert reviewed["handoff"]["command"] == "STEP FIX STEP-001", reviewed
    fixed = proposal(root, execution_id, "human-proof-cycle-fix", "execution_result", {"result": "SUCCESS"})
    assert fixed["handoff"]["command"] == "STEP REVIEW STEP-001", fixed
    resumed = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert resumed["handoff"]["command"] == "STEP REVIEW STEP-001", resumed
    status = load_status(root, read_only=True)
    execution = next(item for item in status["executions"] if item["executionId"] == execution_id)
    assert execution["current"]["attempt"] == 2, execution
    stale = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert_error(stale, "STALE_HUMAN_INPUT")


def test_human_input_checks_intent_basis(root: Path) -> None:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = started["executionId"]
    blocker = block_human(root, execution_id, "q-intent")
    task = root / "planning/tasks/STEP-001.md"
    task.write_text(
        task.read_text(encoding="utf-8").replace(
            "Implement intent-aware resume.", "Changed contract while waiting for input.", 1,
        ),
        encoding="utf-8",
    )
    continued = submit_answer(root, execution_id, blocker["blockerId"], "Изменить контракт")
    assert continued["outcome"] == "BLOCKED", continued
    assert continued["result"]["reasonCode"] == "TASK_CONTRACT_CHANGED", continued
    assert continued["blocker"]["blockerKind"] == "contract_conflict", continued
    repeated = submit_answer(root, execution_id, blocker["blockerId"], "Изменить контракт")
    assert repeated == {**continued, "receipt": {**continued["receipt"], "reused": True}}, repeated


def test_human_input_crash_recovery(root: Path) -> None:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = started["executionId"]
    blocker = block_human(root, execution_id, "q-crash")
    original = control_api._save_receipt
    def crash_after_resume(receipt_root, receipt):
        if receipt.get("proposalKind") == "human_input" and receipt.get("state") == "completed":
            raise KeyboardInterrupt("crash after human-input resume")
        original(receipt_root, receipt)
    try:
        with patch("control_api._save_receipt", crash_after_resume):
            submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("human-input crash was not injected")
    recovered = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert recovered["outcome"] == "SEMANTIC", recovered
    assert recovered["receipt"]["reused"] is False, recovered
    repeated = submit_answer(root, execution_id, blocker["blockerId"], "Ответ")
    assert repeated["receipt"]["reused"] is True, repeated


def test_human_input_state_is_bounded(root: Path) -> None:
    execution_id = start_execution(root, "PROJECT RECONCILE")["executionId"]
    with patch("control_api.MAX_PROPOSAL_RECEIPTS", 3):
        for index in range(3):
            blocker = block_human(root, execution_id, f"q-bounded-{index}")
            continued = submit_answer(root, execution_id, blocker["blockerId"], f"secret-answer-{index}")
            assert continued["outcome"] == "SEMANTIC", continued
        blocker = block_human(root, execution_id, "q-bounded-limit")
        limited = submit_answer(root, execution_id, blocker["blockerId"], "secret-answer-limit")
        assert_error(limited, "PROPOSAL_RECEIPT_LIMIT")
    receipts = list((root / ".harness/local/execution/control-receipts").glob("*.json"))
    assert len(receipts) <= 3, receipts
    status_bytes = (root / ".harness/local/execution/execution-status.json").read_bytes()
    assert len(status_bytes) < 128 * 1024, len(status_bytes)
    assert b"secret-answer" not in status_bytes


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


def start_ready_implementation(root: Path, proposal_prefix: str, **options) -> str:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001", **options})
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


def start_review_handoff(root: Path, prefix: str, **options) -> tuple[str, dict]:
    execution_id = start_ready_implementation(root, prefix, **options)
    planned = invoke(review_ready_request(root, execution_id, f"{prefix}-ready"))
    assert planned["handoff"]["command"] == "STEP IMPLEMENT STEP-001", planned
    (root / "src").mkdir(exist_ok=True)
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    implemented = proposal(root, execution_id, f"{prefix}-implement", "execution_result", {"result": "SUCCESS"})
    assert implemented["handoff"]["command"] == "STEP REVIEW STEP-001", implemented
    return execution_id, implemented


def test_host_retry(root: Path) -> None:
    initial = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001", "reviewMode": "unattended"})
    blocked = request(root, "BlockExecution", {
        "executionId": initial["executionId"], "reasonCode": "REQUIRED_CAPABILITY_UNAVAILABLE",
    })
    assert blocked["outcome"] == "BLOCKED", blocked
    retried = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert retried["outcome"] == "SEMANTIC", retried
    assert_error(request(root, "StartOrResumeStepRun", {
        "stepId": "STEP-001", "reviewMode": "interactive",
    }), "REVIEW_MODE_CONFLICT")


def passing_review(context: dict) -> dict:
    covered = {"status": "covered", "evidence": ["Проверены изменения и Verification."]}
    return {
        "verdict": "pass", "findings": [], "verificationObservations": "PASS",
        "rationale": "Замечаний нет.",
        "specializedReviews": {
            kind: {"status": "pass", "evidence": "Проверено."}
            for kind in context["specializedReviewGate"]["required"]
        },
        "completion": {
            "disposition": "pass", "findings": [], "rationale": "Проверено.",
            "coverage": [{"criterion": "Resume is deterministic.", **covered}],
            "assertions": {key: covered for key in (
                "plannedScope", "requirementObligations", "specializedObligations",
            )},
        },
    }


def light_fixture(root: Path) -> Path:
    manifest = root / ".harness/manifest.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        "review:\n", "review:\n  rigor: light\n", 1), encoding="utf-8")
    path = root / "planning/tasks/STEP-001.md"
    path.write_text(path.read_text(encoding="utf-8").replace(
        "type: implementation", "type: bugfix").replace(
        "  - src\n", "  - src/runtime.py\n"), encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Локальное исправление")
    return path


def test_risk_gates(root: Path) -> None:
    from planning_contract import RISK_FLAGS, read_task, required_gates
    path = light_fixture(root)
    task = read_task(root, "STEP-001")
    meta = task["frontmatter"]
    assert required_gates(root, task)["level"] == "light"
    for flag in RISK_FLAGS - {"none"}:
        meta["risk_flags"] = [flag]
        gates = required_gates(root, task)
        assert gates["planningReview"] and gates["level"] != "light", flag
    meta["risk_flags"] = ["none"]
    for file in ("src", "src/auth.py", "src/api/schema.ts", "src/permissions.ts",
                 "src/migrations/x.py", ".github/workflows/test.yml", "package.json",
                 "src/dependencies.py", "src/public/index.ts", ".harness/tools/x.py"):
        meta["mutation_paths"] = [file]
        assert required_gates(root, task)["planningReview"], file
    meta["mutation_paths"] = ["src/runtime.py"]
    assert required_gates(root, task, changed=["src/auth.py"])["level"] == "strict"
    path.write_text(path.read_text(encoding="utf-8").replace(
        "type: bugfix", "type: bugfix\nrigor: strict"), encoding="utf-8")
    git(root, "commit", "-qam", "Строгий режим")
    run = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert "handoff" in run, run
    assert run["handoff"]["context"]["deterministic"]["requiredGates"]["level"] == "strict"
    result = submit_local_plan(root, run["executionId"])
    assert result["handoff"]["command"] == "STEP PLAN STEP-001", result
    assert result["writer"]["planStatus"] == "draft"


def submit_local_plan(root: Path, execution_id: str) -> dict:
    return proposal(root, execution_id, "local-plan", "plan_draft", local_payload())


def local_payload() -> dict:
    return {
        "implementationPlan": [{"title": "Исправить модуль", "actions": ["Исправить условие."],
                                "files": ["src/runtime.py"]}],
        "mutationPaths": ["src/runtime.py"],
        "verification": [{"kind": "command", "value": "python3 -V"}],
    }


def test_light_replay(root: Path) -> None:
    path = light_fixture(root)
    execution_id = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})["executionId"]
    save = control_api._save_receipt

    def interrupt(directory, receipt):
        if receipt["state"] == "writer_committed":
            raise KeyboardInterrupt
        save(directory, receipt)

    with patch("control_api._save_receipt", interrupt):
        try:
            submit_local_plan(root, execution_id)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("Ожидался сбой после Ready")
    stamped = path.read_bytes()
    retry = submit_local_plan(root, execution_id)
    assert retry["writer"]["plan"]["planRevision"] == 1, retry
    assert path.read_bytes() == stamped


def test_light_portable(root: Path) -> None:
    from portable_handoff import write_handoff
    from semantic_artifacts import write_plan_draft, write_planning_review
    light_fixture(root)
    run = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert submit_local_plan(root, run["executionId"])["writer"]["planStatus"] == "ready"
    git(root, "commit", "-qam", "План")
    exported = write_handoff(root, "STEP-001")
    git(root, "add", exported["path"])
    git(root, "commit", "-qm", "Передача плана")
    with tempfile.TemporaryDirectory() as tmp:
        clone = Path(tmp).resolve()
        git(root, "clone", "-q", str(root), str(clone))
        local = command_dispatch.resume_dispatch(clone)
        assert local["status"] == "SEMANTIC", local
        assert local["context"]["deterministic"]["requiredGates"]["planningReview"]
        draft = write_plan_draft(clone, "STEP-001", local_payload())
        assert draft["planStatus"] == "draft", draft
        reviewed = write_planning_review(clone, "STEP-001", {
            "verdict": "pass", "findings": [], "rationale": "План проверен независимо.",
        })
        assert reviewed["executionId"] == local["executionId"]
        done = command_dispatch.complete_dispatch(
            clone, local["rootCommand"], local["command"], "SUCCESS", execution_id=local["executionId"],
        )
        assert done["status"] == "DONE", done


def test_light_invalid(root: Path) -> None:
    path = light_fixture(root)
    path.write_text(path.read_text(encoding="utf-8").replace(
        "### Conditional", "### Missing"), encoding="utf-8")
    git(root, "commit", "-qam", "Неполная политика изменений")
    run = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    result = submit_local_plan(root, run["executionId"])
    assert_error(result, "PLAN_INVALID")
    assert "status: ready" not in path.read_text(encoding="utf-8")


def test_light_scope_retry(root: Path) -> None:
    path = light_fixture(root)
    path.write_text(path.read_text(encoding="utf-8").replace(
        "  - src/runtime.py", "  - src/auth.py"), encoding="utf-8")
    git(root, "commit", "-qam", "Чувствительный путь")
    run = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    result = submit_local_plan(root, run["executionId"])
    assert_error(result, "MUTATION_PATHS_INVALID")
    assert "src/auth.py" in path.read_text(encoding="utf-8")


def test_light_policy_change(root: Path) -> None:
    from step_next import resolve_step_action
    light_fixture(root)
    run = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    submit_local_plan(root, run["executionId"])
    manifest = root / ".harness/manifest.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        "rigor: light", "rigor: strict"), encoding="utf-8")
    action = resolve_step_action(root, "STEP-001")
    assert action.get("command") == "STEP PLAN STEP-001", action


def test_light_run(root: Path) -> None:
    from planning_contract import implementation_prerequisite_failures, validate_planning_contracts
    path = light_fixture(root)
    run = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = run["executionId"]
    plan = submit_local_plan(root, execution_id)
    assert plan["handoff"]["command"] == "STEP IMPLEMENT STEP-001", plan
    assert submit_local_plan(root, execution_id)["receipt"]["reused"]
    assert not list(root.glob("planning/plan-reviews/STEP-001/*.md"))
    assert not implementation_prerequisite_failures(root, "STEP-001")
    original = path.read_text(encoding="utf-8")
    path.write_text(original.replace("  - none", "  - concurrency", 1), encoding="utf-8")
    assert "plan-context-basis-is-stale" in implementation_prerequisite_failures(root, "STEP-001")
    path.write_text(original, encoding="utf-8")
    (root / "src").mkdir(exist_ok=True)
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")
    result = proposal(root, execution_id, "local-impl", "execution_result", {"result": "SUCCESS"})
    assert result["handoff"]["command"] == "STEP REVIEW STEP-001", result
    context = result["handoff"]["context"]["deterministic"]
    gates = context["requiredGates"]
    assert gates["codeReview"] and gates["fullVerification"] and not gates["planningReview"]
    assert "tests" in gates["specializedReview"]
    from completion_gate import evaluate_completion
    manifest = root / ".harness/manifest.yaml"
    policy = manifest.read_text(encoding="utf-8")
    manifest.write_text(policy.replace("rigor: light", "rigor: strict"), encoding="utf-8")
    denied = evaluate_completion(root, "STEP-001", passing_review(context)["completion"])
    assert denied["completionResult"] == "BLOCKED", denied
    assert any(item["message"] == "light-plan-requires-review" for item in denied["findings"])
    manifest.write_text(policy, encoding="utf-8")
    passed = proposal(root, execution_id, "local-review", "step_review", passing_review(context))
    assert passed["outcome"] == "DONE", passed
    manifest.write_text(policy.replace("rigor: light", "rigor: strict"), encoding="utf-8")
    errors = validate_planning_contracts(root)
    assert not errors, errors


def test_light_prefix(root: Path) -> None:
    # Новый каталог с именем разрешённого файла не расширяет light scope.
    test_light_escalation(root, "src/runtime.py/auth.py")


def test_light_escalation(root: Path, changed: str = "src/auth.py") -> None:
    light_fixture(root)
    run = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = run["executionId"]
    submit_local_plan(root, execution_id)
    (root / changed).parent.mkdir(parents=True, exist_ok=True)
    (root / changed).write_text("VALUE = 1\n", encoding="utf-8")
    result = proposal(root, execution_id, "local-extra", "execution_result", {"result": "SUCCESS"})
    assert_error(result, "OUT_OF_SCOPE_MUTATION")
    assert result["error"]["details"]["requiredGates"]["level"] == "strict", result


def test_host_review(root: Path) -> None:
    execution_id, handoff = start_review_handoff(root, "host", reviewMode="unattended")
    context = handoff["handoff"]["context"]["deterministic"]
    payload = passing_review(context)

    def submit(name="host-review", body=payload):
        return proposal(root, execution_id, name, "step_review", body)

    if os.name != "posix":
        assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        return
    assert_error(submit(), "REVIEW_ATTESTATION_REQUIRED")
    assert_error(request(root, "StartOrResumeStepRun", {
        "stepId": "STEP-001", "reviewMode": "interactive",
    }), "REVIEW_MODE_CONFLICT")
    for field in ("attestation", "sessionId", "runtimeId", "model"):
        assert_error(submit("inline-" + field, dict(payload, **{field: "worker"})), "SEMANTIC_FIELD_INVALID")
    try:
        write_step_review(root, "STEP-001", payload)
    except ValueError as exc:
        assert exc.code == "REVIEW_ATTESTATION_REQUIRED"
    else:
        raise AssertionError("Прямой writer обошёл проверку")

    direct = command_dispatch.complete_dispatch(
        root, "STEP RUN STEP-001", "STEP REVIEW STEP-001", "PASS", execution_id=execution_id,
    )
    assert direct["status"] == "BLOCKED", direct
    assert not list((root / "planning/reviews/STEP-001").glob("REVIEW-*.md"))


    inbox = root.parent / "host"
    inbox.mkdir(mode=0o700)
    key = os.urandom(32)
    (inbox / "key").write_bytes(key)
    (inbox / "key").chmod(0o600)
    path = inbox / f"{execution_id}.json"
    revision = context["repositoryRevision"]
    now = datetime.now(timezone.utc)
    past = (now - timedelta(minutes=1)).isoformat()

    def canonical(value):
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()

    def envelope():
        return {
            "schemaVersion": 1, "attestationId": "att-1", "projectRoot": str(root),
            "rootExecutionId": execution_id, "executionId": execution_id,
            "worktreeHash": revision["worktree_hash"], "gitHead": revision["git_head"],
            "author": {
                "role": "implementer", "jobId": "job-a", "runtimeId": "codex", "sessionId": "sess-a",
                "startedAt": past, "finishedAt": past, "proposalId": "host-implement",
                "proposalSha256": "sha256:" + handoff["receipt"]["payloadDigest"],
            },
            "reviewer": {
                "role": "reviewer", "jobId": "job-r", "runtimeId": "codex", "sessionId": "sess-r",
                "startedAt": now.isoformat(), "finishedAt": now.isoformat(), "proposalId": "host-review",
                "proposalSha256": "sha256:" + hashlib.sha256(canonical(payload)).hexdigest(),
            },
        }

    def publish(data, *, sign=True):
        if sign:
            data["signature"] = hmac.new(key, canonical(data), "sha256").hexdigest()
        path.write_bytes(canonical(data))
        path.chmod(0o600)

    with patch("control_api.HOST_INBOX", inbox):
        for field, value in (
            ("jobId", "job-a"), ("sessionId", "sess-a"), ("role", "implementer"),
            ("startedAt", past), ("finishedAt", (now + timedelta(days=1)).isoformat()),
            ("token", "forbidden"), ("proposalId", "other"),
        ):
            data = envelope()
            data["reviewer"][field] = value
            publish(data)
            assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        for field in ("rootExecutionId", "executionId", "projectRoot", "gitHead", "worktreeHash"):
            publish(dict(envelope(), **{field: "other"}))
            assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        changed = envelope()
        changed["reviewer"]["proposalId"] = "changed"
        publish(changed)
        assert_error(submit("changed", dict(payload, rationale="Замечаний нет!")), "REVIEW_ATTESTATION_INVALID")
        changed = envelope()
        changed["author"]["proposalSha256"] = "sha256:" + "0" * 64
        publish(changed)
        assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        publish(dict(envelope(), author=None))
        assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        publish(envelope(), sign=False)
        assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        publish(dict(envelope(), signature="0" * 64), sign=False)
        assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        publish(envelope())
        # Доверенный host мог задержать передачу подписанного ответа.
        with patch("control_api.datetime", wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(minutes=16)
            assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        path.chmod(0o644)
        assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        path.chmod(0o600)
        with patch("control_api.HOST_INBOX", root / ".harness"):
            assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        assert_error(submit("other"), "REVIEW_ATTESTATION_INVALID")
        subject = root / "src/runtime.py"
        original = subject.read_bytes()
        subject.write_bytes(original + b"\n")
        assert_error(submit(), "SEMANTIC_ARTIFACT_BLOCKED")
        subject.write_bytes(original)
        assert not list((root / "planning/reviews/STEP-001").glob("REVIEW-*.md"))
        # После резервирования до записи файла хост вправе провести
        # повторное review, если предыдущая подпись уже устарела.
        try:
            with patch.object(control_api.ProposalLedger, "reserve", crash_after("reserve")):
                submit()
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("Не воспроизведён сбой до записи staging")
        with patch("control_api.datetime", wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(minutes=16)
            assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        now = datetime.now(timezone.utc)
        publish(envelope())
        # Сбой между публикацией и возвратом writer. При заполнении ledger
        # незавершённая резервация не должна потерять имя первого отчёта.
        for fault in (
            patch("document_contract.os.link", side_effect=KeyboardInterrupt),
            patch.object(control_api.ProposalLedger, "confirm", crash_after("confirm")),
        ):
            try:
                with fault:
                    submitted = submit()
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError(("Не дошли до точки сбоя", submitted))
        # Одного файла без зафиксированного writer proof недостаточно для resume.
        active = load_status(root)["executions"][0]
        decision = command_dispatch.resolve_execution(root, active, mutate=False)
        assert decision["status"] == "RESUME", decision
        publish(dict(envelope(), attestationId="replacement"))
        assert_error(submit(), "REVIEW_ATTESTATION_INVALID")
        publish(envelope())
        with patch("control_api.MAX_PROPOSAL_RECEIPTS", 5):
            for i in range(6):
                assert_error(submit(f"other-{i}"), "REVIEW_ATTESTATION_INVALID")
        # После публикации восстанавливаем строго принятые байты даже
        # при длительной недоступности процесса.
        with patch("control_api.datetime", wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(minutes=16)
            result = submit()
        assert result["outcome"] == "DONE" and result["writer"]["completionResult"] == "PASS", result
        path.unlink()
        assert submit()["receipt"]["reused"]
    report, = (root / "planning/reviews/STEP-001").glob("REVIEW-*.md")
    content = report.read_text(encoding="utf-8")
    assert "host_review_proof:" in content
    for private in ("sess-a", "sess-r", "job-a", "job-r"):
        assert private not in content and private not in str(load_status(root))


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
    assert blocked["error"]["details"]["violatingPaths"] == ["outside.txt"], blocked
    assert blocked["error"]["details"]["truncatedViolatingPaths"] == 0, blocked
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


def _envelope(root: Path, operation: str, value: dict | None = None) -> dict:
    return {
        "schemaVersion": 1,
        "operation": operation,
        "projectRoot": str(root),
        "gitRoot": str(root),
        "input": value or {},
    }


def _proposal_envelope(root: Path, execution_id: str, proposal_id: str, kind: str, payload: dict) -> dict:
    return _envelope(root, "SubmitSemanticProposal", {
        "rootExecutionId": execution_id,
        "childExecutionId": execution_id,
        "proposalId": proposal_id,
        "proposalKind": kind,
        "payload": payload,
    })


def _git_output(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, text=True, capture_output=True, check=False)
    assert result.returncode == 0, (args, result.stdout, result.stderr)
    return result.stdout.strip()


def _external_cli(root: Path, envelope: dict) -> tuple[int, dict]:
    proc = subprocess.run(
        [sys.executable, str(root / ".harness/tools/control-api.py")],
        cwd=root, input=json.dumps(envelope, ensure_ascii=False), text=True,
        encoding="utf-8", capture_output=True, timeout=60,
    )
    assert proc.stdout, (proc.returncode, proc.stderr)
    return proc.returncode, json.loads(proc.stdout)


def _drive_external_typed_step(
    root: Path, prefix: str, *, stop_at_review: bool,
) -> tuple[str, dict, dict | None]:
    def cli(request_dict: dict) -> dict:
        code, payload = _external_cli(root, request_dict)
        assert code == 0 and payload["status"] != "BLOCKED", (request_dict["operation"], code, payload)
        return payload

    context = cli(_envelope(root, "GetProjectContext"))
    assert context["status"] == "PASS", context
    assert context["inputSnapshot"]["records"] == [], context["inputSnapshot"]
    started = cli(_envelope(root, "StartOrResumeStepRun", {
        "stepId": "STEP-001", "inputSnapshot": context["inputSnapshot"],
    }))
    assert started["outcome"] == "SEMANTIC", started
    execution_id = started["executionId"]
    assert started["handoff"]["command"] == "STEP PLAN STEP-001", started

    handoff = cli(_envelope(root, "GetCurrentHandoff", {"executionId": execution_id}))
    assert handoff["handoff"]["command"] == "STEP PLAN STEP-001", handoff
    assert handoff["handoff"]["context"]["deterministic"]["requiredGates"]["level"] != "light", handoff

    drafted = cli(_proposal_envelope(root, execution_id, f"{prefix}-plan-draft", "plan_draft", {
        "implementationPlan": [{
            "title": "Обновить модуль", "actions": ["Изменить поведение."],
            "files": ["src/runtime.py"],
        }],
        "mutationPaths": ["src"],
        "verification": [{"kind": "command", "value": "python3 -V"}],
    }))
    assert drafted["outcome"] == "SEMANTIC", drafted
    assert drafted["receipt"]["state"] == "writer_committed", drafted
    assert drafted["receipt"]["reused"] is False, drafted
    assert drafted["receipt"]["payloadDigest"], drafted

    reviewed = cli(_proposal_envelope(root, execution_id, f"{prefix}-plan-review", "planning_review", {
        "verdict": "pass", "findings": [], "rationale": "План покрывает критерии.",
    }))
    assert reviewed["outcome"] == "SEMANTIC", reviewed
    assert reviewed["receipt"]["state"] == "completed", reviewed
    assert reviewed["receipt"]["reused"] is False, reviewed
    assert reviewed["handoff"]["command"] == "STEP IMPLEMENT STEP-001", reviewed

    implement_handoff = cli(_envelope(root, "GetCurrentHandoff", {"executionId": execution_id}))
    assert implement_handoff["handoff"]["command"] == "STEP IMPLEMENT STEP-001", implement_handoff
    (root / "src").mkdir(exist_ok=True)
    (root / "src/runtime.py").write_text("VALUE = 1\n", encoding="utf-8")

    implemented = cli(_proposal_envelope(
        root, execution_id, f"{prefix}-implement", "execution_result", {"result": "SUCCESS"},
    ))
    assert implemented["outcome"] == "SEMANTIC", implemented
    assert implemented["receipt"]["reused"] is False, implemented
    assert implemented["handoff"]["command"] == "STEP REVIEW STEP-001", implemented

    review_handoff = cli(_envelope(root, "GetCurrentHandoff", {"executionId": execution_id}))
    assert review_handoff["handoff"]["command"] == "STEP REVIEW STEP-001", review_handoff
    deterministic = review_handoff["handoff"]["context"]["deterministic"]
    review_envelope = _proposal_envelope(
        root, execution_id, f"{prefix}-step-review", "step_review",
        passing_review(deterministic),
    )
    if stop_at_review:
        return execution_id, review_envelope, None

    completed = cli(review_envelope)
    assert completed["outcome"] == "DONE", completed
    assert completed["receipt"]["state"] == "completed", completed
    assert completed["receipt"]["reused"] is False, completed
    return execution_id, review_envelope, completed


def test_external_typed_json_smoke(root: Path) -> None:
    from planning_contract import read_task

    def cli(request_dict: dict) -> dict:
        code, payload = _external_cli(root, request_dict)
        assert code == 0, (request_dict["operation"], code, payload)
        return payload

    execution_id, review_envelope, completed = _drive_external_typed_step(
        root, "ext-smoke", stop_at_review=False,
    )
    assert completed is not None and completed["outcome"] == "DONE", completed
    status = cli(_envelope(root, "GetExecutionStatus", {"executionId": execution_id}))
    assert status["outcome"] == "DONE", status
    frontmatter = read_task(root, "STEP-001")["frontmatter"]
    assert frontmatter["status"] == "completed", frontmatter

    commits_before = _git_output(root, "rev-list", "--count", "HEAD")
    repeated = cli(review_envelope)
    assert repeated["outcome"] == "DONE", repeated
    assert repeated["receipt"]["reused"] is True, repeated
    assert repeated["receipt"]["state"] == "completed", repeated
    assert repeated["receipt"]["payloadDigest"] == completed["receipt"]["payloadDigest"], repeated
    assert len(list((root / "planning/reviews/STEP-001").glob("REVIEW-*.md"))) == 1
    assert _git_output(root, "rev-list", "--count", "HEAD") == commits_before


def _smoke_kill_child(root: Path, envelope_path: Path, marker_path: Path) -> int:
    envelope = json.loads(envelope_path.read_text(encoding="utf-8"))
    original_save = control_api._save_receipt
    triggered = False

    def hold_after_writer(receipt_root, receipt):
        nonlocal triggered
        original_save(receipt_root, receipt)
        if receipt.get("state") == "writer_committed" and not triggered:
            triggered = True
            marker_path.write_text("writer_committed\n", encoding="utf-8")
            time.sleep(60)

    control_api._save_receipt = hold_after_writer
    result = control_api.invoke(envelope)
    if not triggered or result.get("status") == "BLOCKED":
        print(json.dumps(result), file=sys.stderr)
        return 2
    return 0


def test_external_driver_kill_between_writer_and_completion(root: Path) -> None:
    execution_id, review_envelope, _ = _drive_external_typed_step(
        root, "ext-kill", stop_at_review=True,
    )
    with tempfile.TemporaryDirectory(prefix="control-api-kill-") as tmp:
        tmp_path = Path(tmp)
        envelope_path = tmp_path / "review-envelope.json"
        marker_path = tmp_path / "writer-committed.marker"
        envelope_path.write_text(json.dumps(review_envelope), encoding="utf-8")
        proc = subprocess.Popen(
            [
                sys.executable, str(Path(__file__).resolve()),
                "--smoke-kill-child", str(root), str(envelope_path), str(marker_path),
            ],
            cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 30
            while not marker_path.exists():
                assert time.monotonic() <= deadline, "writer_committed marker timeout (30s)"
                if proc.poll() is not None:
                    out, err = proc.communicate()
                    raise AssertionError(f"kill child exited before marker: {proc.returncode} {out} {err}")
                time.sleep(0.05)

            reports = list((root / "planning/reviews/STEP-001").glob("REVIEW-*.md"))
            assert len(reports) == 1, reports
            stored = load_status(root, read_only=True)
            active_exec = next(item for item in stored["executions"] if item["executionId"] == execution_id)
            assert active_exec["status"] == "running", active_exec

            proc.kill()
            returncode = proc.wait(timeout=10)
            if os.name == "posix":
                assert returncode == -signal.SIGKILL, returncode
            else:
                assert returncode != 0, returncode
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=10)

        commits_after_kill = int(_git_output(root, "rev-list", "--count", "HEAD"))
        assert len(list((root / "planning/reviews/STEP-001").glob("REVIEW-*.md"))) == 1

        code, recovered = _external_cli(root, review_envelope)
        assert code == 0 and recovered["outcome"] == "DONE", (code, recovered)
        commits_after_recovery = int(_git_output(root, "rev-list", "--count", "HEAD"))
        assert commits_after_recovery == commits_after_kill, (
            commits_after_kill, commits_after_recovery,
        )
        assert len(list((root / "planning/reviews/STEP-001").glob("REVIEW-*.md"))) == 1

        for _ in range(2):
            code, replay = _external_cli(root, review_envelope)
            assert code == 0 and replay["outcome"] == "DONE", (code, replay)
            assert replay["receipt"]["reused"] is True, replay
        assert int(_git_output(root, "rev-list", "--count", "HEAD")) == commits_after_recovery
        assert len(list((root / "planning/reviews/STEP-001").glob("REVIEW-*.md"))) == 1

        code, status = _external_cli(root, _envelope(root, "GetExecutionStatus", {"executionId": execution_id}))
        assert code == 0 and status["outcome"] == "DONE", (code, status)


def test_out_of_scope_deletion_and_case_escape(root: Path) -> None:
    outside_rel = "docs/outside-delete.txt"
    outside = root / outside_rel
    original_bytes = b"tracked before baseline\n"
    outside.write_bytes(original_bytes)
    git(root, "add", outside_rel)
    git(root, "commit", "-qm", "tracked file outside mutation scope")
    head_before = _git_output(root, "rev-parse", "HEAD")

    execution_id = ready_implementation(root, "scope-delete-case")
    baseline_records = request(root, "GetProjectContext")["inputSnapshot"]["records"]
    head_before = _git_output(root, "rev-parse", "HEAD")

    if os.name != "nt":
        posix_probe = root / "SRC/case-escape.txt"
        posix_probe.parent.mkdir()
        try:
            posix_probe.write_text("case escape\n", encoding="utf-8")
            blocked = proposal(root, execution_id, "case-escape-posix", "execution_result", {"result": "SUCCESS"})
            assert_error(blocked, "OUT_OF_SCOPE_MUTATION")
            assert blocked["error"]["details"]["violatingPaths"] == ["SRC/case-escape.txt"], blocked
            assert blocked["error"]["details"]["requiredGates"]["reasonCode"] == "SCOPE_OR_TRUST_BOUNDARY", blocked
        finally:
            posix_probe.unlink(missing_ok=True)
            posix_probe.parent.rmdir()

    trust_rel = f".HARNESS/TOOLS/scope-case-probe-{os.getpid()}.txt"
    trust_probe = root / trust_rel
    upper_root = root / ".HARNESS"
    upper_tools = upper_root / "TOOLS"
    created_upper_root = not upper_root.exists()
    created_upper_tools = not upper_tools.exists()
    trust_probe.parent.mkdir(parents=True, exist_ok=True)
    try:
        trust_probe.write_text("casefold trust probe\n", encoding="utf-8")
        blocked = proposal(root, execution_id, "case-escape-trust", "execution_result", {"result": "SUCCESS"})
        assert_error(blocked, "OUT_OF_SCOPE_MUTATION")
        assert any(
            item.casefold() == trust_rel.casefold()
            for item in blocked["error"]["details"]["violatingPaths"]
        ), blocked
    finally:
        trust_probe.unlink(missing_ok=True)
        if created_upper_tools:
            upper_tools.rmdir()
        if created_upper_root:
            upper_root.rmdir()

    assert _git_output(root, "rev-parse", "HEAD") == head_before
    assert request(root, "GetProjectContext")["inputSnapshot"]["records"] == baseline_records

    outside.unlink()
    try:
        blocked = proposal(root, execution_id, "outside-delete-result", "execution_result", {"result": "SUCCESS"})
        assert_error(blocked, "OUT_OF_SCOPE_MUTATION")
        assert blocked["error"]["details"]["violatingPaths"] == [outside_rel], blocked
        assert _git_output(root, "rev-parse", "HEAD") == head_before
        assert request(root, "GetExecutionStatus", {"executionId": execution_id})["outcome"] == "RUNNING"
    finally:
        outside.write_bytes(original_bytes)
    assert outside.read_bytes() == original_bytes

    completed = proposal(root, execution_id, "outside-delete-result", "execution_result", {"result": "SUCCESS"})
    assert completed["outcome"] == "SEMANTIC", completed
    assert completed["handoff"]["command"] == "STEP REVIEW STEP-001", completed


def test_implement_trust_boundary_mutations_blocked(root: Path) -> None:
    execution_id = ready_implementation(root, "trust-boundary")
    paths = [
        ".harness/tools/validate.py",
        ".harness/harness-policy.toml",
        ".harness/command-transitions.json",
        ".claude/settings.json",
        ".harness/harness-update.toml",
    ]
    originals = {rel: (root / rel).read_bytes() for rel in paths}
    head_before = _git_output(root, "rev-parse", "HEAD")
    for index, rel in enumerate(paths):
        suffix = b"\n" if rel.endswith(".json") else b"\n# scope probe\n"
        (root / rel).write_bytes(originals[rel] + suffix)
        try:
            blocked = proposal(
                root, execution_id, f"trust-boundary-{index}", "execution_result", {"result": "SUCCESS"},
            )
            assert_error(blocked, "OUT_OF_SCOPE_MUTATION")
            assert blocked["error"]["details"]["violatingPaths"] == [rel], blocked
        finally:
            (root / rel).write_bytes(originals[rel])
        assert _git_output(root, "rev-parse", "HEAD") == head_before
        assert (root / rel).read_bytes() == originals[rel]
    status = request(root, "GetExecutionStatus", {"executionId": execution_id})
    assert status["outcome"] == "RUNNING", status


def test_model_cannot_inject_required_gates(root: Path) -> None:
    from planning_contract import read_task, required_gates

    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    assert started["outcome"] == "SEMANTIC", started
    execution_id = started["executionId"]
    task_before = read_task(root, "STEP-001")["frontmatter"]
    gates_before = required_gates(root, read_task(root, "STEP-001"))
    assert task_before["plan"]["status"] != "ready", task_before
    assert gates_before["level"] != "light", gates_before

    for index, extra in enumerate((
        {"rigor": "light"},
        {"requiredGates": {"level": "light"}},
    )):
        payload = {**local_payload(), "mutationPaths": ["src"], **extra}
        result = proposal(root, execution_id, f"inject-gates-{index}", "plan_draft", payload)
        assert result["status"] == "BLOCKED", result
        assert result["error"]["code"] == "SEMANTIC_FIELD_INVALID", result
        task_after = read_task(root, "STEP-001")["frontmatter"]
        assert task_after["plan"]["status"] == task_before["plan"]["status"], task_after
        assert required_gates(root, read_task(root, "STEP-001")) == gates_before


def test_corrupted_stored_blocker_resumability_rejected(root: Path) -> None:
    started = request(root, "StartOrResumeStepRun", {"stepId": "STEP-001"})
    execution_id = started["executionId"]
    blocker = block_human(root, execution_id, "q-corrupted-resumability")
    assert blocker["resumableAfterInput"] is True, blocker

    status_path = root / ".harness/local/execution/execution-status.json"
    data = json.loads(status_path.read_text(encoding="utf-8"))
    entry = next(item for item in data["executions"] if item["executionId"] == execution_id)
    stored_blocker = entry["blockedBy"]["details"]["blocker"]
    assert stored_blocker["resumableAfterInput"] is True, stored_blocker
    stored_blocker["resumableAfterInput"] = False
    status_path.write_text(json.dumps(data), encoding="utf-8")

    assert_error(request(root, "GetExecutionStatus", {"executionId": execution_id}), "BLOCKER_INVALID")
    assert_error(request(root, "ListHumanBlockers"), "BLOCKER_INVALID")
    assert_error(submit_answer(root, execution_id, blocker["blockerId"], "Ответ"), "BLOCKER_INVALID")

    code, cli_status = _external_cli(root, _envelope(root, "GetExecutionStatus", {"executionId": execution_id}))
    assert code == 1, (code, cli_status)
    assert_error(cli_status, "BLOCKER_INVALID")


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="control-api-") as tmp:
        root = Path(tmp).resolve()
        fixture(root)
        test_reason_code_mapping()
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
    with tempfile.TemporaryDirectory(prefix="control-api-host-") as tmp:
        root = Path(tmp).resolve() / "project"
        fixture(root)
        step_fixture(root)
        test_host_review(root)
    for scenario in (
        test_light_replay,
        test_light_portable,
        test_light_invalid,
        test_light_scope_retry,
        test_light_policy_change,
        test_risk_gates,
        test_light_run,
        test_light_prefix,
        test_light_escalation,
        test_foreign_block_after_completion,
        test_foreign_block_intermediate_completion,
        test_active_receipts_are_not_evicted,
        test_rejected_completion_is_not_cached,
        test_host_retry,
        test_review_completion_blocked,
        test_stale_proof_after_legacy_completion,
        test_review_completion_checks_intent_drift,
        test_semantic_error_has_typed_blocker,
        test_block_execution_is_atomic_with_human_resume,
        test_non_resumable_blockers,
        test_question_validation_and_unknown_blocker,
        test_human_input_crash_before_resume,
        test_root_human_input_increments_attempt_once,
        test_human_input_retry_after_transition_is_stale,
        test_legacy_non_human_question_remains_readable,
        test_legacy_human_blocker_resumes_and_replays,
        test_legacy_human_blocker_budget_is_checked,
        test_root_step_run_crash_replays_with_one_attempt,
        test_coding_root_step_run_uses_orchestration,
        test_completed_human_input_is_stale_after_new_blocker,
        test_coding_root_step_run_crash_replays,
        test_coding_root_crash_proof_expires_after_external_transition,
        test_terminal_root_crash_replays,
        test_completed_human_receipt_survives_terminal_compaction,
        test_human_input_proof_expires_after_fix_review_cycle,
        test_human_input_checks_intent_basis,
        test_human_input_crash_recovery,
        test_human_input_state_is_bounded,
        test_out_of_scope_untracked_is_not_cached,
        test_out_of_scope_rename_checks_destination,
        test_out_of_scope_symlink_escape,
        test_ready_scope_cannot_be_widened,
        test_unattended_dirty_snapshot_and_legacy_gate,
        test_external_typed_json_smoke,
        test_external_driver_kill_between_writer_and_completion,
        test_out_of_scope_deletion_and_case_escape,
        test_implement_trust_boundary_mutations_blocked,
        test_model_cannot_inject_required_gates,
        test_corrupted_stored_blocker_resumability_rejected,
    ):
        with tempfile.TemporaryDirectory(prefix="control-api-authority-") as tmp:
            root = Path(tmp).resolve()
            fixture(root)
            step_fixture(root)
            scenario(root)
    print("control-api-self-test: PASS")
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--smoke-kill-child":
        raise SystemExit(_smoke_kill_child(Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])))
    raise SystemExit(main())
