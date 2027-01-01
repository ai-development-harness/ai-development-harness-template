#!/usr/bin/env python3
"""Versioned typed Control API над существующими Core engines."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from typing import Any

from command_dispatch import _semantic_handoff, _terminal, complete_dispatch, resume_dispatch, route_command, start_dispatch
from execution_status import _resolve_terminal, block_execution, execution_state_lock, load_status
from operational_reports import write_operational_report
from semantic_artifacts import write_plan_draft, write_planning_review, write_step_review
from planning_contract import mutation_scope_issues, read_task
from review_contract import mutation_snapshot_is_dirty, worktree_mutation_snapshot


SCHEMA_VERSION = 1
MAX_DETAILS_BYTES = 16 * 1024
PROPOSAL_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
MAX_PROPOSAL_RECEIPTS = 128
OPERATIONS = (
    "GetProjectContext",
    "StartOrResumeStepRun",
    "GetExecutionStatus",
    "GetCurrentHandoff",
    "SubmitSemanticProposal",
    "BlockExecution",
    "ListHumanBlockers",
)
PROPOSAL_KINDS = (
    "execution_result",
    "plan_draft",
    "planning_review",
    "step_review",
    "audit_report",
    "release_report",
    "skill_search_report",
)


class ControlApiError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        category: str = "validation",
        retryable: bool = False,
        requires_human: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.category = category
        self.retryable = retryable
        self.requires_human = requires_human
        self.details = details


def _compact_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def _error(
    operation: str | None,
    code: str,
    message: str,
    *,
    category: str = "validation",
    retryable: bool = False,
    requires_human: bool = False,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {
        "code": code,
        "category": category,
        "message": message[:2048],
        "retryable": retryable,
        "requiresHuman": requires_human,
    }
    if details is not None and len(_compact_json(details)) <= MAX_DETAILS_BYTES:
        error["details"] = details
    return {
        "schemaVersion": SCHEMA_VERSION,
        "operation": operation,
        "status": "BLOCKED",
        "outcome": "BLOCKED",
        "executionId": None,
        "error": error,
    }


def _success(operation: str, status: str, **values: Any) -> dict[str, Any]:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "operation": operation,
        "status": status,
        "outcome": status,
        "executionId": values.pop("executionId", None),
        **values,
    }


def _resolve_roots(project_root: Any, git_root: Any) -> Path:
    if not isinstance(project_root, str) or not project_root or not Path(project_root).is_absolute():
        raise ControlApiError("INVALID_PROJECT_ROOT", "projectRoot must be an absolute path")
    if not isinstance(git_root, str) or not git_root or not Path(git_root).is_absolute():
        raise ControlApiError("INVALID_GIT_ROOT", "gitRoot must be an absolute path")
    try:
        project = Path(project_root).resolve(strict=True)
        git = Path(git_root).resolve(strict=True)
    except OSError as exc:
        raise ControlApiError("PROJECT_ROOT_UNAVAILABLE", str(exc), category="io", retryable=True) from exc
    if not project.is_dir() or not git.is_dir():
        raise ControlApiError("INVALID_PROJECT_ROOT", "projectRoot and gitRoot must be directories")
    if not project.is_relative_to(git):
        raise ControlApiError(
            "PROJECT_ROOT_ESCAPE",
            "projectRoot resolves outside gitRoot",
            category="security",
        )
    if project != git:
        raise ControlApiError(
            "UNSUPPORTED_MULTI_PROJECT_CONTEXT",
            "schema v1 supports only projectRoot == gitRoot",
            category="compatibility",
        )
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=project,
            text=True,
            capture_output=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ControlApiError("GIT_ROOT_UNAVAILABLE", str(exc), category="io", retryable=True) from exc
    if proc.returncode != 0:
        raise ControlApiError("GIT_ROOT_MISMATCH", "projectRoot is not inside a Git worktree")
    actual = Path(proc.stdout.strip()).resolve()
    if actual != project:
        raise ControlApiError(
            "GIT_ROOT_MISMATCH",
            f"declared gitRoot {project} differs from actual Git root {actual}",
            category="state",
        )
    return project


def _execution(root: Path, execution_id: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(execution_id, str) or not execution_id:
        raise ControlApiError("EXECUTION_ID_REQUIRED", "executionId from the exact handoff is required")
    status = load_status(root)
    for item in [*status.get("executions", []), *status.get("recentTerminals", [])]:
        if item.get("executionId") == execution_id:
            return ("active" if item in status.get("executions", []) else "terminal"), item
    raise ControlApiError("EXECUTION_NOT_FOUND", f"execution not found: {execution_id}", category="state")


def _execution_view(kind: str, execution: dict[str, Any]) -> dict[str, Any]:
    current = execution.get("current") if isinstance(execution.get("current"), dict) else {}
    status = execution.get("status")
    outcome = "RUNNING" if kind == "active" and status == "running" else (
        "BLOCKED" if status == "blocked" else "DONE"
    )
    return {
        "executionId": execution.get("executionId"),
        "rootExecutionId": execution.get("executionId"),
        "childExecutionId": execution.get("executionId"),
        "rootCommand": execution.get("rootCommand"),
        "command": current.get("command"),
        "commandStatus": current.get("status"),
        "result": current.get("result"),
        "executionStatus": status,
        "outcome": outcome,
        "updatedAt": execution.get("updatedAt"),
        "blockedBy": execution.get("blockedBy"),
    }


def _get_project_context(root: Path) -> dict[str, Any]:
    status = load_status(root, read_only=True)
    executions = [
        _execution_view("active", item)
        for item in status.get("executions", [])
        if item.get("status") in {"running", "blocked"}
    ]
    return _success(
        "GetProjectContext",
        "PASS",
        projectRoot=str(root),
        gitRoot=str(root),
        operations=list(OPERATIONS),
        proposalKinds=list(PROPOSAL_KINDS),
        inputSnapshot=worktree_mutation_snapshot(root),
        executions=executions,
    )


def _get_execution_status(root: Path, value: dict[str, Any]) -> dict[str, Any]:
    kind, execution = _execution(root, value.get("executionId") or value.get("rootExecutionId"))
    view = _execution_view(kind, execution)
    return _success("GetExecutionStatus", str(view["outcome"]), **view)


def start_command(root: Path, raw_command: str, **options: Any) -> dict[str, Any]:
    return start_dispatch(root, raw_command, **options)


def complete_command(
    root: Path,
    root_command: str,
    command: str,
    result: str,
    *,
    execution_id: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return complete_dispatch(
        root, root_command, command, result,
        execution_id=execution_id, details=details,
    )


def _dispatch_result(operation: str, response: dict[str, Any]) -> dict[str, Any]:
    status = str(response.get("status") or "BLOCKED")
    values: dict[str, Any] = {"executionId": response.get("executionId")}
    if status == "SEMANTIC":
        values["handoff"] = response
    else:
        values["result"] = response
    return _success(operation, status, **values)


def _start_step_run(root: Path, value: dict[str, Any]) -> dict[str, Any]:
    step_id = value.get("stepId")
    if not isinstance(step_id, str) or re.fullmatch(r"STEP-\d{3,}", step_id) is None:
        raise ControlApiError("STEP_ID_INVALID", "stepId must be STEP-NNN")
    scope_issues = mutation_scope_issues(root, read_task(root, step_id), required=True)
    if scope_issues:
        raise ControlApiError(
            "MUTATION_PATHS_REQUIRED",
            "; ".join(scope_issues)[:2048],
            category="conflict",
            requires_human=True,
            details={"remediation": f"Подтверди mutation_paths через STEP PLAN {step_id} и повтори unattended RUN"},
        )
    status = load_status(root, read_only=True)
    resuming = any(
        item.get("rootCommand") == f"STEP RUN {step_id}" and item.get("status") == "running"
        for item in status.get("executions", [])
    )
    snapshot = worktree_mutation_snapshot(root)
    if not resuming and mutation_snapshot_is_dirty(snapshot) and value.get("inputSnapshot") != snapshot:
        raise ControlApiError(
            "DIRTY_IMPLEMENTATION_BASELINE",
            "Unattended RUN requires an exact inputSnapshot for a pre-existing dirty worktree",
            category="conflict",
            requires_human=True,
            details={"remediation": "Получи inputSnapshot через GetProjectContext, проверь его и передай в StartOrResumeStepRun"},
        )
    return _dispatch_result("StartOrResumeStepRun", start_command(root, f"STEP RUN {step_id}"))


def _current_handoff(root: Path, value: dict[str, Any]) -> dict[str, Any]:
    kind, execution = _execution(root, value.get("executionId") or value.get("rootExecutionId"))
    if kind != "active" or execution.get("status") != "running":
        raise ControlApiError("STALE_SEMANTIC_RESULT", "execution is not running", category="conflict")
    current = execution.get("current") if isinstance(execution.get("current"), dict) else {}
    command = str(current.get("command") or "")
    if current.get("status") != "running" or command == execution.get("rootCommand"):
        response = resume_dispatch(root, str(execution["rootCommand"]))
    else:
        response = _semantic_handoff(root, execution, command)
    return _dispatch_result("GetCurrentHandoff", response)


def _receipt_path(root: Path, proposal_id: str) -> Path:
    return root / ".harness/local/execution/control-receipts" / f"{proposal_id}.json"


def _save_receipt(root: Path, receipt: dict[str, Any]) -> None:
    path = _receipt_path(root, str(receipt["proposalId"]))
    if path.parent.is_symlink() or path.is_symlink():
        raise ControlApiError("PROPOSAL_RECEIPT_INVALID", "receipt path must not contain symlinks", category="security")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        files = list(path.parent.glob("*.json"))
        if len(files) >= MAX_PROPOSAL_RECEIPTS:
            status = load_status(root, read_only=True)
            active_execution_ids = {
                item.get("executionId") for item in status.get("executions", [])
            }
            completed = []
            for candidate in files:
                try:
                    value = json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if (
                    value.get("executionId") not in active_execution_ids
                    or value.get("state") == "accepted"
                ):
                    completed.append(candidate)
            completed.sort(key=lambda item: item.stat().st_mtime_ns)
            while len(files) >= MAX_PROPOSAL_RECEIPTS and completed:
                victim = completed.pop(0)
                victim.unlink()
                files.remove(victim)
            if len(files) >= MAX_PROPOSAL_RECEIPTS:
                raise ControlApiError(
                    "PROPOSAL_RECEIPT_LIMIT",
                    "too many unfinished proposal receipts; resume or block their executions",
                    category="state",
                    requires_human=True,
                )
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(receipt, fh, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _load_receipt(root: Path, proposal_id: str) -> dict[str, Any] | None:
    path = _receipt_path(root, proposal_id)
    if not path.exists():
        return None
    if path.is_symlink() or not path.is_file():
        raise ControlApiError("PROPOSAL_RECEIPT_INVALID", "proposal receipt is not a regular file", category="security")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ControlApiError("PROPOSAL_RECEIPT_INVALID", str(exc), category="state") from exc
    if not isinstance(value, dict) or value.get("proposalId") != proposal_id:
        raise ControlApiError("PROPOSAL_RECEIPT_INVALID", "proposal receipt identity mismatch", category="state")
    return value


def _proposal_digest(value: dict[str, Any]) -> str:
    return hashlib.sha256(_compact_json({
        "rootExecutionId": value.get("rootExecutionId"),
        "childExecutionId": value.get("childExecutionId"),
        "proposalKind": value.get("proposalKind"),
        "payload": value.get("payload"),
    })).hexdigest()


def _completion_proof_matches(execution: dict[str, Any], receipt: dict[str, Any]) -> bool:
    proof = execution.get("controlProposal")
    return (
        isinstance(proof, dict)
        and proof.get("proposalId") == receipt.get("proposalId")
        and proof.get("payloadDigest") == receipt.get("payloadDigest")
        and proof.get("command") == receipt.get("command")
    )


def _proposal_error(
    receipt: dict[str, Any],
    code: str,
    message: str,
    *,
    retryable: bool,
) -> dict[str, Any]:
    response = _error(
        "SubmitSemanticProposal", code, message,
        category="state", retryable=retryable,
    )
    response["executionId"] = receipt.get("executionId")
    response["receipt"] = {
        "proposalId": receipt["proposalId"],
        "payloadDigest": receipt["payloadDigest"],
        "state": receipt["state"],
        "reused": False,
    }
    return response


class ProposalLedger:
    def __init__(self, root: Path, receipt: dict[str, Any]) -> None:
        self.root = root
        self.receipt = receipt

    def _relative(self, path: Path) -> str:
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError as exc:
            raise ControlApiError("PROPOSAL_ARTIFACT_INVALID", "artifact path escapes projectRoot", category="security") from exc

    def reserve(self, path: Path, staging: Path, digest: str) -> None:
        if self.receipt.get("artifact") is not None:
            raise ControlApiError("PROPOSAL_ARTIFACT_INVALID", "proposal already has an artifact reservation", category="state")
        match = re.search(r"(\d{8}T\d{6}Z)\.md$", path.name)
        if match is None:
            raise ControlApiError("PROPOSAL_ARTIFACT_INVALID", "artifact name has no canonical timestamp", category="state")
        created_at = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        self.receipt["artifact"] = {
            "path": self._relative(path),
            "staging": self._relative(staging),
            "sha256": digest,
            "createdAt": created_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
        _save_receipt(self.root, self.receipt)

    def confirm(self, path: Path, stat: os.stat_result) -> None:
        artifact = self.receipt.get("artifact")
        if not isinstance(artifact, dict) or artifact.get("path") != self._relative(path):
            raise ControlApiError("PROPOSAL_ARTIFACT_INVALID", "confirmed artifact has no reservation", category="state")
        artifact["inode"] = [stat.st_dev, stat.st_ino]
        _save_receipt(self.root, self.receipt)

    def release(self, path: Path) -> None:
        artifact = self.receipt.get("artifact")
        if isinstance(artifact, dict) and artifact.get("path") == self._relative(path):
            self.receipt.pop("artifact", None)
            _save_receipt(self.root, self.receipt)

    def _stored_path(self, value: Any) -> Path:
        if not isinstance(value, str) or not value:
            raise ControlApiError("PROPOSAL_ARTIFACT_INVALID", "artifact path is empty", category="state")
        raw = Path(value)
        if raw.is_absolute() or ".." in raw.parts:
            raise ControlApiError("PROPOSAL_ARTIFACT_INVALID", "artifact path escapes projectRoot", category="security")
        path = self.root / raw
        try:
            path.parent.resolve().relative_to(self.root)
        except ValueError as exc:
            raise ControlApiError("PROPOSAL_ARTIFACT_INVALID", "artifact parent escapes projectRoot", category="security") from exc
        return path

    def _read_digest(self, path: Path, expected: str) -> bytes:
        if path.is_symlink() or not path.is_file():
            raise ControlApiError("PROPOSAL_ARTIFACT_CHANGED", "artifact is not a regular file", category="security")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != expected:
            raise ControlApiError("PROPOSAL_ARTIFACT_CHANGED", "artifact bytes differ from reservation", category="conflict")
        return content

    def recover(self) -> tuple[Path, str] | None:
        artifact = self.receipt.get("artifact")
        if not isinstance(artifact, dict):
            return None
        path = self._stored_path(artifact.get("path"))
        staging = self._stored_path(artifact.get("staging"))
        digest = str(artifact["sha256"])
        if path.exists() or path.is_symlink():
            self._read_digest(path, digest)
            stat = path.stat()
            expected_inode = artifact.get("inode")
            if expected_inode is not None and [stat.st_dev, stat.st_ino] != expected_inode:
                raise ControlApiError(
                    "PROPOSAL_ARTIFACT_CHANGED",
                    "artifact inode differs from the confirmed publication",
                    category="conflict",
                )
            if staging.exists() or staging.is_symlink():
                if staging.is_symlink() or not staging.is_file() or not staging.samefile(path):
                    raise ControlApiError("PROPOSAL_ARTIFACT_CHANGED", "staging identity differs from published artifact", category="conflict")
                staging.unlink()
            self.confirm(path, path.stat())
            return path, str(artifact["createdAt"])
        if staging.exists() or staging.is_symlink():
            self._read_digest(staging, digest)
            try:
                os.link(staging, path)
            except FileExistsError:
                return self.recover()
            self.confirm(path, path.stat())
            staging.unlink()
            return path, str(artifact["createdAt"])
        self.release(path)
        return None


def _proposal_response(
    receipt: dict[str, Any],
    raw_response: dict[str, Any],
    *,
    reused: bool,
) -> dict[str, Any]:
    response = _dispatch_result("SubmitSemanticProposal", raw_response)
    if receipt.get("writer") is not None:
        response["writer"] = receipt["writer"]
    response["receipt"] = {
        "proposalId": receipt["proposalId"],
        "payloadDigest": receipt["payloadDigest"],
        "state": receipt["state"],
        "reused": reused,
    }
    return response


def _writer_for(
    kind: str,
    route: dict[str, Any],
    execution_id: str,
    payload: Any,
    ledger: ProposalLedger,
) -> Any:
    domain = route.get("domain")
    operation = route.get("operation")
    target = route.get("target")
    if kind == "plan_draft" and (domain, operation) == ("STEP", "PLAN"):
        return lambda: write_plan_draft(route["root"], target, payload)
    if kind == "planning_review" and (domain, operation) == ("STEP", "PLAN"):
        return lambda: write_planning_review(route["root"], target, payload, ledger=ledger)
    if kind == "step_review" and (domain, operation) == ("STEP", "REVIEW"):
        return lambda: write_step_review(route["root"], target, payload, ledger=ledger)
    operational = {
        "audit_report": "audit",
        "release_report": "release_check",
        "skill_search_report": "skill_search",
    }
    expected = {
        ("PROJECT", "RECONCILE"): "audit",
        ("STEP", "AUDIT"): "audit",
        ("RELEASE", "CHECK"): "release_check",
        ("SKILL", "FIND"): "skill_search",
    }.get((domain, operation))
    if kind in operational and operational[kind] == expected:
        return lambda: write_operational_report(
            route["root"], operational[kind], payload, execution_id=execution_id,
            ledger=ledger,
        )
    raise ControlApiError(
        "COMMAND_NOT_CURRENT",
        f"proposalKind {kind} does not match current command {route.get('command')}",
        category="conflict",
    )


def _submit_proposal(root: Path, value: dict[str, Any]) -> dict[str, Any]:
    proposal_id = value.get("proposalId")
    kind = value.get("proposalKind")
    payload = value.get("payload")
    if not isinstance(proposal_id, str) or PROPOSAL_ID_RE.fullmatch(proposal_id) is None:
        raise ControlApiError("PROPOSAL_ID_INVALID", "proposalId has an invalid format")
    if kind not in PROPOSAL_KINDS:
        raise ControlApiError("PROPOSAL_KIND_INVALID", f"unsupported proposalKind: {kind!r}")
    if not isinstance(payload, dict):
        raise ControlApiError("PROPOSAL_PAYLOAD_INVALID", "payload must be an object")
    execution_id = value.get("childExecutionId") or value.get("executionId")
    if value.get("rootExecutionId") != execution_id:
        raise ControlApiError("EXECUTION_ID_MISMATCH", "rootExecutionId and childExecutionId must identify the handoff")
    digest = _proposal_digest(value)

    with execution_state_lock(root):
        receipt = _load_receipt(root, proposal_id)
        if receipt is not None:
            if receipt.get("payloadDigest") != digest:
                raise ControlApiError(
                    "PROPOSAL_ID_COLLISION",
                    "proposalId was already used with different canonical payload bytes",
                    category="conflict",
                )
            if isinstance(receipt.get("response"), dict):
                return _proposal_response(receipt, receipt["response"], reused=True)
        try:
            execution_kind, execution = _execution(root, execution_id)
        except ControlApiError as exc:
            if exc.code != "EXECUTION_NOT_FOUND":
                raise
            raise ControlApiError(
                "STALE_SEMANTIC_RESULT",
                "executionId does not belong to a current or recent handoff",
                category="conflict",
            ) from exc
        if receipt is None:
            receipt = {
                "schemaVersion": 1,
                "proposalId": proposal_id,
                "payloadDigest": digest,
                "executionId": execution_id,
                "proposalKind": kind,
                "state": "accepted",
            }
            _save_receipt(root, receipt)

        current = execution.get("current") if isinstance(execution.get("current"), dict) else {}
        current_command = str(current.get("command") or "")
        completion_moved = (
            execution_kind != "active"
            or execution.get("status") != "running"
            or current.get("status") != "running"
            or current_command != receipt.get("command")
        )
        if receipt.get("state") == "completion_started" and completion_moved:
            if not _completion_proof_matches(execution, receipt):
                raise ControlApiError(
                    "STALE_SEMANTIC_RESULT",
                    "execution changed without a completion proof for this proposal",
                    category="conflict",
                )
            proof = execution["controlProposal"]
            own_blocked = (
                execution.get("status") == "blocked"
                and proof.get("result") == "BLOCKED"
                and current_command == receipt.get("command")
                and current.get("result") == "BLOCKED"
            )
            if execution.get("status") == "blocked" and not own_blocked:
                raise ControlApiError(
                    "STALE_SEMANTIC_RESULT",
                    "execution was blocked after this proposal completion",
                    category="conflict",
                )
            if execution_kind == "active" and execution.get("status") == "running" and current.get("status") == "running":
                if current_command == execution.get("rootCommand"):
                    raw = resume_dispatch(root, str(execution["rootCommand"]))
                else:
                    raw = _semantic_handoff(root, execution, current_command)
            elif execution.get("status") == "complete" or own_blocked:
                raw = _terminal(root, execution, _resolve_terminal(execution))
            elif (
                execution.get("status") == "running"
                and current.get("status") == "complete"
            ):
                raw = resume_dispatch(root, str(execution["rootCommand"]))
            else:
                raise ControlApiError(
                    "STALE_SEMANTIC_RESULT",
                    "execution no longer exposes the completed proposal handoff",
                    category="conflict",
                )
            receipt["state"] = "completed"
            receipt["response"] = raw
            _save_receipt(root, receipt)
            return _proposal_response(receipt, raw, reused=False)
        if (
            receipt.get("state") != "completion_started"
            and (
                execution_kind != "active"
                or execution.get("status") != "running"
                or current.get("status") != "running"
            )
        ):
            raise ControlApiError("STALE_SEMANTIC_RESULT", "execution is not running", category="conflict")
        route = route_command(root, current_command or str(execution.get("rootCommand")))
        route["root"] = root
        if receipt.get("command") is None:
            receipt["command"] = route["command"]
            _save_receipt(root, receipt)
        elif receipt["command"] != route["command"] and receipt.get("response") is None:
            raise ControlApiError("COMMAND_NOT_CURRENT", "proposal belongs to another child command", category="conflict")

        if kind == "execution_result":
            if (route.get("domain"), route.get("operation")) not in {
                ("STEP", "IMPLEMENT"),
                ("STEP", "FIX"),
                ("STEP", "RUN"),
                ("GIT", "COMMIT"),
                ("GIT", "PUSH"),
                ("GIT", "PR"),
            }:
                raise ControlApiError(
                    "CANONICAL_WRITER_REQUIRED",
                    f"{route['command']} requires its canonical writer proposalKind",
                    category="conflict",
                )
            if set(payload) - {"result", "details"} or payload.get("result") not in {"SUCCESS", "PASS", "FAIL", "BLOCKED"}:
                raise ControlApiError("PROPOSAL_PAYLOAD_INVALID", "execution_result requires result and optional details")
            completion_result = payload["result"]
            details = payload.get("details")
            if details is not None and not isinstance(details, dict):
                raise ControlApiError("PROPOSAL_PAYLOAD_INVALID", "details must be an object")
            details = {
                **(details or {}),
                "controlProposal": {"proposalId": proposal_id, "payloadDigest": digest},
            }
        else:
            if receipt.get("writer") is None:
                writer = _writer_for(
                    kind, route, str(execution_id), payload,
                    ProposalLedger(root, receipt),
                )
                receipt["writer"] = writer()
                receipt["state"] = "writer_committed"
                _save_receipt(root, receipt)
            completion_result = receipt["writer"].get("completionResult")
            details = {"controlProposal": {"proposalId": proposal_id, "payloadDigest": digest}}
            if completion_result is None:
                raw = _semantic_handoff(root, execution, str(receipt["command"]))
                receipt["response"] = raw
                _save_receipt(root, receipt)
                return _proposal_response(receipt, raw, reused=False)

        previous_state = str(receipt["state"])
        receipt["state"] = "completion_started"
        _save_receipt(root, receipt)
        raw = complete_dispatch(
            root,
            str(execution["rootCommand"]),
            str(receipt["command"]),
            str(completion_result),
            execution_id=str(execution_id),
            details=details,
        )
        _, completed_execution = _execution(root, execution_id)
        completed_current = completed_execution.get("current") if isinstance(completed_execution.get("current"), dict) else {}
        proven = _completion_proof_matches(completed_execution, receipt)
        if raw.get("status") == "SEMANTIC" and not proven and completed_current.get("command") == receipt["command"]:
            receipt["state"] = previous_state
            receipt["response"] = raw
            _save_receipt(root, receipt)
            return _proposal_response(receipt, raw, reused=False)
        if not proven:
            receipt["state"] = previous_state
            receipt.pop("response", None)
            _save_receipt(root, receipt)
            if raw.get("status") == "BLOCKED":
                return _proposal_error(
                    receipt,
                    str(raw.get("reasonCode") or "EXECUTION_COMPLETE_BLOCKED"),
                    str(raw.get("message") or "completion was rejected without a state commit"),
                    retryable=True,
                )
            return _proposal_error(
                receipt,
                "COMPLETION_PROOF_MISSING",
                "dispatcher returned without a completion proof for this proposal",
                retryable=True,
            )
        receipt["state"] = "completed"
        receipt["response"] = raw
        _save_receipt(root, receipt)
        return _proposal_response(receipt, raw, reused=False)


def _block_execution(root: Path, value: dict[str, Any]) -> dict[str, Any]:
    details = value.get("details")
    if details is not None and not isinstance(details, dict):
        raise ControlApiError("DETAILS_INVALID", "details must be an object")
    if details is not None and len(_compact_json(details)) > MAX_DETAILS_BYTES:
        raise ControlApiError("DETAILS_TOO_LARGE", f"details exceed {MAX_DETAILS_BYTES} UTF-8 JSON bytes")
    execution_id = value.get("executionId") or value.get("childExecutionId")
    kind, execution = _execution(root, execution_id)
    if kind != "active" or execution.get("status") != "running":
        raise ControlApiError("STALE_SEMANTIC_RESULT", "execution is not running", category="conflict")
    command = value.get("command") or execution.get("current", {}).get("command")
    reason_code = value.get("reasonCode", "HUMAN_INPUT_REQUIRED")
    message = value.get("message", "Human input is required")
    if not isinstance(reason_code, str) or not reason_code or not isinstance(message, str) or not message:
        raise ControlApiError("BLOCKER_INVALID", "reasonCode and message must be non-empty strings")
    blocked = block_execution(
        root,
        str(execution["rootCommand"]),
        command=command,
        expected_execution_id=str(execution_id),
        details={
            "reasonCode": reason_code,
            "message": message,
            "requiresHuman": True,
            "details": details or {},
        },
    )
    return _success("BlockExecution", "BLOCKED", **_execution_view("active", blocked))


def _list_human_blockers(root: Path) -> dict[str, Any]:
    status = load_status(root, read_only=True)
    blockers = []
    for execution in status.get("executions", []):
        if execution.get("status") != "blocked":
            continue
        current = execution.get("current") if isinstance(execution.get("current"), dict) else {}
        blocked_by = execution.get("blockedBy") if isinstance(execution.get("blockedBy"), dict) else {}
        details = blocked_by.get("details") if isinstance(blocked_by.get("details"), dict) else {}
        reason = blocked_by.get("reasonCode") or "EXECUTION_BLOCKED"
        blockers.append({
            "executionId": execution.get("executionId"),
            "rootCommand": execution.get("rootCommand"),
            "command": current.get("command"),
            "reasonCode": reason,
            "message": blocked_by.get("message"),
            "requiresHuman": True,
            "details": details,
        })
    return _success("ListHumanBlockers", "PASS", blockers=blockers)


def invoke(request: Any) -> dict[str, Any]:
    operation = request.get("operation") if isinstance(request, dict) else None
    try:
        if not isinstance(request, dict):
            raise ControlApiError("INVALID_REQUEST", "request must be a JSON object")
        if request.get("schemaVersion") != SCHEMA_VERSION:
            raise ControlApiError("UNSUPPORTED_SCHEMA_VERSION", "schemaVersion must be 1", category="compatibility")
        if operation not in OPERATIONS:
            raise ControlApiError("UNKNOWN_OPERATION", f"unsupported operation: {operation!r}")
        root = _resolve_roots(request.get("projectRoot"), request.get("gitRoot"))
        value = request.get("input")
        if not isinstance(value, dict):
            raise ControlApiError("INVALID_INPUT", "input must be a JSON object")
        if operation == "GetProjectContext":
            return _get_project_context(root)
        if operation == "StartOrResumeStepRun":
            return _start_step_run(root, value)
        if operation == "GetExecutionStatus":
            return _get_execution_status(root, value)
        if operation == "GetCurrentHandoff":
            return _current_handoff(root, value)
        if operation == "SubmitSemanticProposal":
            return _submit_proposal(root, value)
        if operation == "BlockExecution":
            return _block_execution(root, value)
        if operation == "ListHumanBlockers":
            return _list_human_blockers(root)
        raise ControlApiError("OPERATION_NOT_IMPLEMENTED", f"{operation} is not implemented", category="compatibility")
    except ControlApiError as exc:
        return _error(
            operation if isinstance(operation, str) else None,
            exc.code,
            str(exc),
            category=exc.category,
            retryable=exc.retryable,
            requires_human=exc.requires_human,
            details=exc.details,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return _error(
            operation if isinstance(operation, str) else None,
            getattr(exc, "code", "OPERATION_BLOCKED"),
            str(exc),
            category="io" if isinstance(exc, OSError) else "state",
            retryable=isinstance(exc, OSError),
        )
    except Exception:
        return _error(
            operation if isinstance(operation, str) else None,
            "INTERNAL_ERROR",
            "internal Control API failure",
            category="internal",
        )
