#!/usr/bin/env python3
"""Deterministic writers for semantic PLAN/REVIEW model outputs.

LLM отвечает только за semantic payload. Этот модуль владеет:
- STEP Markdown/frontmatter mutation для plan draft;
- planning fingerprints и Ready stamp;
- exact repository revision и specialized review gate metadata;
- immutable report timestamp/name/frontmatter;
- canonical Markdown rendering и post-write validation.
"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import hashlib
from typing import Any

from completion_gate import CompletionGateError, evaluate_completion, finalize_step_completion
from execution_groups import (
    ExecutionGroupError,
    execution_groups_to_storage,
    normalize_execution_groups,
    normalize_step_mutation_paths,
)
from document_contract import (
    atomic_write_text,
    create_durable_report,
    markdown_headings,
    render_document,
)
from execution_status import (
    active_execution_for_command,
    execution_state_lock,
    execution_state_mutation,
    implementation_baseline_for_step,
    record_review_report,
    plan_info,
    review_expectation_for_step,
    stamp_plan,
)
from harness_config import max_plan_review_cycles, planning_review_directory, review_directory
from planning_contract import (
    required_gates,
    dependency_completion_basis,
    generated_verification_status,
    plan_content_hash,
    planning_context_basis,
    output_declaration_issues,
    mutation_scope_issues,
    planning_review_reports,
    read_task,
    validate_planning_review_report,
)
from review_contract import (
    CATEGORIES,
    SEVERITIES,
    repository_revision,
    validate_review_report,
)
from review_findings import (
    FINDING_CONTRACT_VERSION,
    FindingContractError,
    normalize_finding,
    render_machine_findings,
)
from review_gates import required_reviewers
from fix_delta import review_scope, enforce_findings, clear_scope, FixDeltaError
from fix_delta_completion import validate_fix_delta_coverage_reuse
from verification import (
    VerificationError,
    render_verification_entries,
    validate_verification_entries,
    verification_subject_content_hash,
)


class SemanticArtifactError(ValueError):
    """Invalid semantic payload with bounded retryable field diagnostics."""

    def __init__(
        self, message: str, *, code: str | None = None,
        field_errors: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code or "SEMANTIC_ARTIFACT_BLOCKED"
        supplied = field_errors or []
        self.field_errors = supplied[:8]
        self.truncated_field_errors = max(0, len(supplied) - len(self.field_errors))


def _invalid(
    field: str, expected: str, *, message: str | None = None,
    code: str = "SEMANTIC_FIELD_INVALID",
) -> SemanticArtifactError:
    return SemanticArtifactError(
        message or f"{field} must be {expected}", code=code,
        field_errors=[{
            "code": code, "field": field, "expected": expected,
            "retryableWithCorrection": True,
        }],
    )


def _require_object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise _invalid(label, "object")
    return value


def _exact_keys(value: dict[str, Any], allowed: set[str], label: str) -> None:
    unexpected = sorted(set(value) - allowed)
    if unexpected:
        raise _invalid(
            label, "supported keys: " + ", ".join(sorted(allowed)),
            message=f"{label} has unsupported keys: " + ", ".join(unexpected),
        )


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(label, "non-empty string")
    return value.strip()


def _single_line(value: Any, label: str) -> str:
    result = _text(value, label)
    if "\n" in result or "\r" in result:
        raise _invalid(label, "single line")
    return result


def _string_array(value: Any, label: str, *, required: bool = False) -> list[str]:
    if value is None and not required:
        return []
    if not isinstance(value, list):
        raise _invalid(label, "array")
    result = [
        _single_line(item, f"{label}[{index}]")
        for index, item in enumerate(value)
    ]
    if required and not result:
        raise _invalid(label, "non-empty array")
    return result


def _implementation_plan(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise _invalid("implementationPlan", "non-empty array")
    steps: list[dict[str, Any]] = []
    allowed = {"title", "actions", "files", "tests", "risks"}
    for index, raw in enumerate(value, 1):
        item = _require_object(raw, f"implementationPlan[{index}]")
        _exact_keys(item, allowed, f"implementationPlan[{index}]")
        steps.append(
            {
                "title": _single_line(
                    item.get("title"),
                    f"implementationPlan[{index}].title",
                ),
                "actions": _string_array(
                    item.get("actions"),
                    f"implementationPlan[{index}].actions",
                    required=True,
                ),
                "files": _string_array(
                    item.get("files"),
                    f"implementationPlan[{index}].files",
                ),
                "tests": _string_array(
                    item.get("tests"),
                    f"implementationPlan[{index}].tests",
                ),
                "risks": _string_array(
                    item.get("risks"),
                    f"implementationPlan[{index}].risks",
                ),
            }
        )
    return steps


def _render_implementation_plan(steps: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for index, item in enumerate(steps, 1):
        lines.extend([f"### {index}. {item['title']}", ""])
        for action in item["actions"]:
            lines.append(f"- {action}")
        for label, key in (
            ("Files", "files"),
            ("Tests", "tests"),
            ("Risks", "risks"),
        ):
            values = item[key]
            if values:
                lines.extend(["", f"**{label}:**"])
                lines.extend(f"- {value}" for value in values)
        lines.append("")
    return "\n".join(lines).strip()


def _review_verification_basis(root: Path, step_id: str) -> str:
    """Hash canonical Verification/Evidence snapshot without interpreting prose."""
    task = read_task(root, step_id)
    payload = {
        "verification": task["sections"].get("Verification", ""),
        "evidence": task["sections"].get("Evidence", ""),
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _replace_h2_section(body: str, title: str, value: str) -> str:
    """Replace one real H2 section while preserving all other body bytes semantically."""
    normalized = body.replace("\r\n", "\n")
    lines = normalized.split("\n")
    headings = [
        (index, heading)
        for index, level, heading in markdown_headings(normalized)
        if level == 2
    ]
    matches = [index for index, heading in headings if heading == title]
    if len(matches) != 1:
        raise SemanticArtifactError(
            f"expected exactly one ## {title} section, found {len(matches)}"
        )
    start = matches[0]
    following = [index for index, _ in headings if index > start]
    end = min(following) if following else len(lines)
    replacement = [f"## {title}", "", value.strip(), ""]
    return "\n".join(lines[:start] + replacement + lines[end:]).strip()


def _ready_result(step_id: str, plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "stepId": step_id,
        "planStatus": "ready",
        "planRevision": plan["revision"],
        "planBasis": plan["context_basis"],
        "planContentHash": plan["content_hash"],
        "planContextComponents": plan.get("context_components", []),
        "planningReview": plan["reviewed_report"],
    }


def write_plan_draft(root: Path, step_id: str, payload: Any) -> dict[str, Any]:
    """Persist semantic plan/Verification payload without letting model edit metadata."""
    data = _require_object(payload, "plan payload")
    _exact_keys(data, {"implementationPlan", "verification", "executionGroups", "mutationPaths"}, "plan payload")
    implementation_steps = _implementation_plan(data.get("implementationPlan"))
    implementation_plan = _render_implementation_plan(implementation_steps)
    try:
        mutation_paths = normalize_step_mutation_paths(data.get("mutationPaths"), "mutationPaths")
        execution_groups = normalize_execution_groups(
            data.get("executionGroups"), len(implementation_steps),
            step_mutation_paths=mutation_paths,
        )
    except ExecutionGroupError as exc:
        raise SemanticArtifactError(str(exc), code="MUTATION_PATHS_INVALID") from exc
    try:
        verification = validate_verification_entries(data.get("verification"))
    except VerificationError as exc:
        raise SemanticArtifactError(
            str(exc), code=exc.code,
            field_errors=[{
                "code": exc.code,
                "field": exc.field or "verification",
                "expected": exc.expected or "valid verification entries",
                "retryableWithCorrection": True,
            }],
        ) from exc
    verification_text = render_verification_entries(verification)

    task = read_task(root, step_id)
    issues = output_declaration_issues(root, task, planned_files=[path for item in implementation_steps for path in item["files"]])
    if issues:
        raise SemanticArtifactError("OUTPUT_DECLARATIONS_REQUIRED: " + "; ".join(issues))
    meta = deepcopy(task["frontmatter"])
    plan = meta.get("plan")
    if not isinstance(plan, dict):
        raise SemanticArtifactError("STEP frontmatter.plan must be an object")
    revision = plan.get("revision", 0)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise SemanticArtifactError("STEP plan.revision must be a non-negative integer")

    body = _replace_h2_section(task["body"], "Verification", verification_text)
    body = _replace_h2_section(body, "Implementation plan", implementation_plan)
    meta["plan"] = {
        "status": "draft",
        "revision": revision,
        "context_basis": None,
        "content_hash": None,
        "reviewed_report": None,
        "planned_at": None,
        "execution_groups": execution_groups_to_storage(execution_groups),
        "context_components": [],
    }
    meta["mutation_paths"] = mutation_paths
    scope_task = deepcopy(task)
    scope_task["frontmatter"] = meta
    scope_task["sections"]["Implementation plan"] = implementation_plan
    scope_issues = mutation_scope_issues(root, scope_task, required=True)
    if scope_issues:
        raise SemanticArtifactError(
            "MUTATION_PATHS_INVALID: " + "; ".join(scope_issues),
            code="MUTATION_PATHS_INVALID",
        )
    recovered = False
    gates = required_gates(root, scope_task)
    if not gates["planningReview"]:
        # Иначе повтор того же draft уже увидит подменённый scope как исходный.
        if set(task["frontmatter"].get("mutation_paths") or []) != set(mutation_paths):
            raise SemanticArtifactError(
                "Light PLAN requires the original STEP mutation_paths",
                code="MUTATION_PATHS_INVALID",
            )
        files = {path for step in implementation_steps for path in step["files"]}
        execution = active_execution_for_command(root, f"STEP PLAN {step_id}")
        if not execution or "portablePlanProofBefore" in execution["current"]["context"]:
            gates.update(level="standard", reasonCode="INDEPENDENT_RECHECK", planningReview=True)
        elif files != set(mutation_paths):
            gates.update(level="standard", reasonCode="PLAN_SCOPE_CHANGED", planningReview=True)
        elif (plan.get("rigor") == "light" and plan.get("status") == "ready"
              and execution["current"]["context"].get("intentBasis", {}).get("planRevision") == revision - 1):
            # Сбой после Ready, до сохранения квитанции Control API. Не создаём
            # вторую ревизию и не принимаем другой draft за прежний результат.
            if (task["body"].strip() != body.strip()
                    or plan.get("execution_groups") != meta["plan"]["execution_groups"]
                    or not plan_info(root, step_id)["ready"]):
                raise SemanticArtifactError("Ready plan differs from retry", code="PLAN_BASIS_STALE")
            recovered = True
    if not recovered:
        atomic_write_text(task["path"], render_document(meta, body))

    ready = {}
    if not gates["planningReview"]:
        try:
            stamp = _ready_result(step_id, plan) if recovered else stamp_plan(root, step_id, light=True)
            ready = {"plan": stamp, "completionResult": "SUCCESS"}
        except ValueError as exc:
            raise SemanticArtifactError(str(exc), code="PLAN_INVALID") from exc
    return {
        **ready,
        "requiredGates": gates,
        "schemaVersion": 1,
        "status": "PASS",
        "stepId": step_id,
        "planStatus": "ready" if ready else "draft",
        "contextBasis": planning_context_basis(root, step_id),
        "planContentHash": plan_content_hash(root, step_id),
        "implementationPlan": implementation_steps,
        "executionGroups": execution_groups,
        "mutationPaths": mutation_paths,
        "verification": verification,
    }


def _planning_payload(payload: Any) -> tuple[str, list[str], str]:
    data = _require_object(payload, "planning review payload")
    _exact_keys(data, {"verdict", "findings", "rationale"}, "planning review payload")
    verdict = data.get("verdict")
    if verdict not in {"pass", "blocked"}:
        raise _invalid(
            "verdict", "pass or blocked",
            message="planning review verdict must be pass or blocked",
        )
    raw_findings = data.get("findings")
    if not isinstance(raw_findings, list):
        raise _invalid(
            "findings", "array", message="planning review findings must be an array",
        )
    findings = [_text(item, f"findings[{index}]") for index, item in enumerate(raw_findings)]
    if verdict == "pass" and findings:
        raise _invalid(
            "findings", "empty array for PASS planning review",
            message="PASS planning review must have no findings",
        )
    if verdict == "blocked" and not findings:
        raise _invalid(
            "findings", "non-empty array for BLOCKED planning review",
            message="BLOCKED planning review requires findings",
        )
    rationale = _text(data.get("rationale"), "rationale")
    return verdict, findings, rationale


def write_planning_review(
    root: Path, step_id: str, payload: Any, *, ledger: Any = None,
) -> dict[str, Any]:
    """Create one execution-bound planning review and stamp matching PASS plan."""
    verdict, findings, rationale = _planning_payload(payload)

    # Budget belongs to one active STEP PLAN execution episode. Immutable reports
    # keep execution_id as durable provenance; historical episodes never consume
    # budget of a new explicit PLAN.
    with execution_state_lock(root):
        recovered = ledger.recover() if ledger is not None else None
        recovered_path = recovered[0].resolve() if recovered is not None else None
        execution = active_execution_for_command(root, f"STEP PLAN {step_id}")
        if execution is None:
            raise SemanticArtifactError(
                f"planning review requires an active STEP PLAN {step_id} execution; "
                "start it through harness-dispatch.py"
            )
        execution_id = str(execution["executionId"])
        existing_reports = [
            item
            for item in planning_review_reports(root, step_id)
            if item["document"]["frontmatter"].get("execution_id") == execution_id
        ]
        recovering = recovered_path is not None and any(
            item["path"].resolve() == recovered_path for item in existing_reports
        )
        max_rounds = max_plan_review_cycles(root)
        if not recovering and len(existing_reports) >= max_rounds:
            return {
                "schemaVersion": 1,
                "status": "BLOCKED",
                "completionResult": "BLOCKED",
                "reasonCode": "PLAN_REVIEW_LIMIT_REACHED",
                "stepId": step_id,
                "executionId": execution_id,
                "planReviewCycles": len(existing_reports),
                "maxPlanReviewCycles": max_rounds,
                "findings": findings,
                "message": (
                    "planning-review cycle limit reached for the current STEP PLAN "
                    "execution; stop automatic replanning and handoff to the user"
                ),
            }

        task = read_task(root, step_id)
        if verdict == "pass":
            issues = output_declaration_issues(root, task)
            if issues:
                raise SemanticArtifactError("OUTPUT_DECLARATIONS_REQUIRED: " + "; ".join(issues))
        plan = task["frontmatter"].get("plan")
        if not isinstance(plan, dict) or plan.get("status") not in (
            {"draft", "ready"} if recovering else {"draft"}
        ):
            raise SemanticArtifactError("planning review requires plan.status=draft")

        basis = planning_context_basis(root, step_id)
        plan_hash = plan_content_hash(root, step_id)
        directory = planning_review_directory(root) / step_id

        def content_factory(created_at: str) -> str:
            display = created_at.replace("T", " ")[:16]
            frontmatter = {
                "schema": 1,
                "kind": "planning_review",
                "step_id": step_id,
                "execution_id": execution_id,
                "verdict": verdict,
                "reviewer_role": "reviewer",
                "finding_count": len(findings),
                "context_basis": basis,
                "plan_content_hash": plan_hash,
                "created_at": created_at,
            }
            findings_text = (
                "\n".join(f"- {item}" for item in findings)
                if findings
                else "- Material semantic contradictions не обнаружены."
            )
            body = f"""# Planning Review {step_id} — {display}

## Scope checked

- STEP contract
- Semantic dependency contracts
- Linked REQ/Accepted ADR/Open Questions
- Architecture refs
- Proposed Implementation plan
- Verification feasibility

## Findings

{findings_text}

## Verdict rationale

{rationale}
"""
            return render_document(frontmatter, body)

        path, _created_at = create_durable_report(
            "PLAN-REVIEW-",
            directory=directory,
            content_factory=content_factory,
            ledger=ledger,
        )
        errors = validate_planning_review_report(
            root, path, expected_step_id=step_id
        )
        if errors:
            path.unlink(missing_ok=True)
            raise SemanticArtifactError(
                "generated planning review failed canonical validation: " + "; ".join(errors)
            )

        result: dict[str, Any] = {
            "schemaVersion": 1,
            "status": "PASS" if verdict == "pass" else "BLOCKED",
            "completionResult": "SUCCESS" if verdict == "pass" else "BLOCKED",
            "stepId": step_id,
            "executionId": execution_id,
            "planReviewCycles": len(existing_reports) if recovering else len(existing_reports) + 1,
            "maxPlanReviewCycles": max_rounds,
            "verdict": verdict,
            "report": path.resolve().relative_to(root.resolve()).as_posix(),
            "contextBasis": basis,
            "planContentHash": plan_hash,
        }
        if verdict == "pass":
            try:
                report_rel = path.resolve().relative_to(root.resolve()).as_posix()
                if recovering and plan.get("status") == "ready":
                    if plan.get("reviewed_report") != report_rel:
                        raise SemanticArtifactError(
                            "recovered planning review does not match the Ready plan"
                        )
                    result["plan"] = _ready_result(step_id, plan)
                else:
                    result["plan"] = stamp_plan(root, step_id)
            except (OSError, ValueError) as exc:
                result["status"] = "BLOCKED"
                result["completionResult"] = "BLOCKED"
                result["reasonCode"] = "PLAN_STAMP_BLOCKED"
                result["message"] = str(exc)
        return result

def _finding(value: Any, index: int) -> dict[str, Any]:
    """Нормализовать semantic finding в Review Contract v3.

    Durable finding проходит evidence gate в review_findings.py: inferred risk
    обязан содержать подтверждённые preconditions/verification, а invalidated
    hypothesis не может попасть в immutable report.
    """
    try:
        return normalize_finding(value, index)
    except FindingContractError as exc:
        code = exc.code
        raise SemanticArtifactError(
            str(exc),
            code=code,
            field_errors=[{
                "code": code,
                "field": exc.field or f"findings[{index}]",
                "expected": exc.expected or "valid Review Contract v3 finding",
                "retryableWithCorrection": True,
            }],
        ) from exc

def _specialized_payload(value: Any) -> dict[str, dict[str, str]]:
    if value is None:
        return {}
    data = _require_object(value, "specializedReviews")
    _exact_keys(data, {"security", "tests"}, "specializedReviews")
    result: dict[str, dict[str, str]] = {}
    for kind, raw in data.items():
        item = _require_object(raw, f"specializedReviews.{kind}")
        _exact_keys(item, {"status", "evidence"}, f"specializedReviews.{kind}")
        status = item.get("status")
        if status not in {"pass", "fail", "blocked"}:
            raise _invalid(
                f"specializedReviews.{kind}.status", "pass|fail|blocked",
            )
        result[kind] = {
            "status": status,
            "evidence": _text(
                item.get("evidence"), f"specializedReviews.{kind}.evidence"
            ),
        }
    return result


def _step_review_payload(payload: Any) -> dict[str, Any]:
    data = _require_object(payload, "step review payload")
    _exact_keys(
        data,
        {"verdict", "findings", "verificationObservations", "rationale", "specializedReviews", "completion", "fixDeltaCausality"},
        "step review payload",
    )
    verdict = data.get("verdict")
    if verdict not in {"pass", "fail", "blocked"}:
        raise _invalid(
            "verdict", "pass|fail|blocked",
            message="step review verdict must be pass|fail|blocked",
        )
    raw = data.get("findings")
    if not isinstance(raw, list):
        raise _invalid(
            "findings", "array", message="step review findings must be an array",
        )
    findings: list[dict[str, Any]] = []
    field_errors: list[dict[str, Any]] = []
    for index, item in enumerate(raw, 1):
        try:
            findings.append(_finding(item, index))
        except SemanticArtifactError as exc:
            field_errors.extend(exc.field_errors)
    if field_errors:
        raise SemanticArtifactError(
            "findings payload requires correction",
            code="FINDING_CONTRACT_INVALID",
            field_errors=field_errors,
        )
    if verdict == "pass" and findings:
        raise _invalid(
            "findings", "empty array for PASS step review",
            message="PASS step review must have no findings",
        )
    if verdict == "fail":
        if not findings:
            raise _invalid(
                "findings", "non-empty array for FAIL step review",
                message="FAIL step review requires findings",
            )
        if any(item["category"] == "contract" for item in findings):
            raise _invalid(
                "findings", "no contract findings for FAIL",
                message="FAIL cannot contain contract findings",
            )
        if not any(item["category"] in {"implementation", "evidence"} for item in findings):
            raise _invalid(
                "findings", "implementation or evidence finding for FAIL",
                message="FAIL requires implementation/evidence finding",
            )
    if verdict == "blocked":
        if not findings:
            raise _invalid(
                "findings", "non-empty array for BLOCKED step review",
                message="BLOCKED step review requires findings",
            )
        if not any(item["category"] in {"contract", "evidence"} for item in findings):
            raise _invalid(
                "findings", "contract or evidence finding for BLOCKED",
                message="BLOCKED requires contract/evidence finding",
            )
    return {
        "verdict": verdict,
        "findings": findings,
        "fixDeltaCausality": data.get("fixDeltaCausality"),
        "verificationObservations": _text(
            data.get("verificationObservations"), "verificationObservations"
        ),
        "rationale": _text(data.get("rationale"), "rationale"),
        "specializedReviews": _specialized_payload(data.get("specializedReviews")),
        "completion": data.get("completion"),
    }


def _specialized_meta(
    gate: dict[str, Any], supplied: dict[str, dict[str, str]]
) -> dict[str, Any]:
    required = set(gate["required"])
    missing = sorted(required - set(supplied))
    if missing:
        raise SemanticArtifactError(
            "required specialized review results are missing: " + ", ".join(missing)
        )
    meta: dict[str, Any] = {
        "gate_basis": gate["basis"],
        "required": sorted(required),
        "implementation_baseline": gate.get("implementationBaseline"),
        "surface_mode": gate.get("surfaceMode"),
        "changed_paths_hash": gate.get("changedPathsHash"),
        "baseline_status": gate.get("baselineStatus"),
        "baseline_reason": gate.get("baselineReason"),
    }
    for kind in ("security", "tests"):
        if kind in supplied:
            meta[kind] = supplied[kind]["status"]
            meta[f"{kind}_evidence"] = supplied[kind]["evidence"]
            meta[f"{kind}_reason"] = None
        else:
            meta[kind] = "not_required"
            meta[f"{kind}_evidence"] = None
            reasons = gate.get("reasons", {}).get(kind, [])
            meta[f"{kind}_reason"] = (
                "; ".join(reasons)
                if reasons
                else "not selected by deterministic review gate"
            )
    return meta


def _validate_specialized_verdict(
    verdict: str, specialized: dict[str, Any]
) -> None:
    statuses = [specialized["security"], specialized["tests"]]
    if "blocked" in statuses and verdict != "blocked":
        raise SemanticArtifactError(
            "specialized reviewer BLOCKED requires overall blocked verdict"
        )
    if verdict == "pass" and "fail" in statuses:
        raise SemanticArtifactError(
            "PASS cannot ignore specialized reviewer FAIL"
        )


def _render_findings(findings: list[dict[str, Any]]) -> str:
    if not findings:
        return "Material findings отсутствуют."
    chunks: list[str] = []
    for item in findings:
        location = item["location"]["path"]
        if item["location"].get("line") is not None:
            location += f":{item['location']['line']}"
        scenario = item["scenario"]
        evidence_basis = item["evidenceBasis"]
        verification = evidence_basis["verification"]
        chunks.extend(
            [
                f"### {item['id']} — {item['title']}",
                "",
                f"**Severity:** {item['severity']}",
                f"**Category:** {item['category']}",
                f"**Location:** {location}",
                f"**Scenario:** Given {scenario['given']} / When {scenario['when']} / Then {scenario['then']}",
                f"**Expected:** {item['expected']}",
                f"**Observed:** {item['observed']}",
                f"**Impact:** {item['impact']}",
                f"**Evidence kind:** {evidence_basis['kind']}",
                f"**Evidence source:** {evidence_basis['source']}",
                f"**Verification method:** {verification['method']}",
                f"**Verification result:** {verification['result']}",
                f"**Fix direction:** {item['repair']['direction']}",
                f"**Fingerprint:** {item['fingerprint']}",
                "",
            ]
        )
        if evidence_basis["preconditions"]:
            chunks.append("**Confirmed preconditions:**")
            chunks.extend(f"- {value}" for value in evidence_basis["preconditions"])
            chunks.append("")
        alternatives = item["repair"]["admissibleAlternatives"]
        if alternatives:
            chunks.append("**Admissible alternatives:**")
            chunks.extend(f"- {value}" for value in alternatives)
            chunks.append("")
        if item["constraints"]:
            chunks.append("**Constraints:**")
            chunks.extend(f"- {value}" for value in item["constraints"])
            chunks.append("")
        if item["evidence"]:
            chunks.append("**Evidence:**")
            chunks.extend(f"- {value}" for value in item["evidence"])
            chunks.append("")
    return "\n".join(chunks).strip()

@execution_state_mutation
def write_step_review(
    root: Path, step_id: str, payload: Any, *, ledger: Any = None,
) -> dict[str, Any]:
    """Create one validated immutable implementation review for exact revision."""
    data = _step_review_payload(payload)
    try:
        fix_scope = review_scope(root, step_id)
        causality = data.get("fixDeltaCausality")
        if causality is not None and (
            not isinstance(causality, dict)
            or any(not isinstance(k, str) for k in causality)
        ):
            raise FixDeltaError("fixDeltaCausality must be an object keyed by finding fingerprint")
        enforce_findings(fix_scope, data["findings"], causality)
    except (FixDeltaError, ValueError, OSError) as exc:
        raise SemanticArtifactError("FIX delta review invalid: " + str(exc)) from exc
    baseline = implementation_baseline_for_step(root, step_id)
    baseline_sha = (
        baseline.get("gitHead")
        if isinstance(baseline, dict)
        else None
    )
    gate = required_reviewers(
        root,
        step_id,
        implementation_baseline=baseline_sha,
    )
    revision = repository_revision(root)
    subject_content_hash = verification_subject_content_hash(root, step_id)
    try:
        expectation = review_expectation_for_step(root, step_id)
    except ValueError as exc:
        raise SemanticArtifactError(
            "STEP REVIEW expectation is ambiguous or missing: " + str(exc)
        ) from exc

    # Verdict принимается только внутри active STEP REVIEW, чья expectation
    # зафиксирована dispatcher-ом до semantic handoff. Без неё writer не может
    # доказать, что reviewer видел именно текущую revision (#112).
    if expectation is None:
        raise SemanticArtifactError(
            f"STEP REVIEW verdict requires an active STEP REVIEW {step_id} "
            "execution with stamped expectation; start it through harness-dispatch.py"
        )
    expected_revision = expectation.get("repositoryRevision")
    expected_gate_basis = expectation.get("gateBasis")
    if revision != expected_revision:
        raise SemanticArtifactError(
            "STEP REVIEW repository revision changed after semantic handoff"
        )
    if gate["basis"] != expected_gate_basis:
        raise SemanticArtifactError(
            "STEP REVIEW gate basis changed after semantic handoff"
        )

    proof = None
    if expectation.get("reviewMode") == "unattended":
        if ledger is None:
            raise SemanticArtifactError(
                "Для unattended REVIEW требуется Control API и подтверждение хоста",
                code="REVIEW_ATTESTATION_REQUIRED",
            )
        proof = ledger.review_proof(expectation, payload)
    specialized = _specialized_meta(gate, data["specializedReviews"])
    _validate_specialized_verdict(data["verdict"], specialized)
    convergence: dict[str, Any] | None = None
    if data["verdict"] == "pass":
        try:
            # In FIX delta the delegated reviewer does not re-open all AC.
            # The parent/root agent composes the ordinary full Completion
            # Contract. Any reuse references to unchanged criteria must prove
            # the exact previous full REVIEW and current post-FIX Verification.
            reuse = validate_fix_delta_coverage_reuse(
                root, step_id, data.get("completion"), fix_scope,
            )
            convergence = evaluate_completion(root, step_id, data.get("completion"))
            if reuse is not None and convergence["completionResult"] == "PASS":
                convergence["coverageReuseProof"] = reuse
        except CompletionGateError as exc:
            raise SemanticArtifactError(str(exc)) from exc
    directory = review_directory(root) / step_id
    dependency_basis = dependency_completion_basis(root, step_id)

    def content_factory(created_at: str) -> str:
        display = created_at.replace("T", " ")[:16]
        frontmatter = {
            "schema": 1,
            "kind": "step_review",
            "finding_contract": FINDING_CONTRACT_VERSION,
            "step_id": step_id,
            "verdict": data["verdict"],
            "reviewer_role": "reviewer",
            "created_at": created_at,
            "reviewed_revision": revision,
            "reviewed_subject_content_hash": subject_content_hash,
            "contract_basis": planning_context_basis(root, step_id),
            "verification_basis": _review_verification_basis(root, step_id),
            "verification_status": generated_verification_status(read_task(root, step_id)),
            "specialized_reviews": specialized,
        }
        if proof:
            frontmatter["host_review_proof"] = proof
        if dependency_basis is not None:
            frontmatter["dependency_completion_basis"] = dependency_basis
        if convergence is not None:
            frontmatter["completion_contract"] = 1
            frontmatter["completion_result"] = str(
                convergence["completionResult"]
            ).lower()
        completion_section = (
            "\n## Completion convergence\n\n```json\n"
            + json.dumps(
                convergence,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n```\n"
            if convergence is not None
            else ""
        )
        scope_label = (
            "FIX delta only: " + fix_scope["sourceReport"]
            if fix_scope.get("mode") == "fix_delta"
            else "Initial full implementation review"
        )
        fix_delta_section = ""
        if fix_scope.get("mode") == "fix_delta":
            durable_delta = {
                "schemaVersion": 1,
                "mode": "fix_delta",
                "sourceReport": fix_scope["sourceReport"],
                "beforeTree": fix_scope["beforeTree"],
                "afterTree": fix_scope["afterTree"],
                "changedPaths": fix_scope["changedPaths"],
                "previousFingerprints": fix_scope["previousFingerprints"],
                "fixDeltaCausality": data.get("fixDeltaCausality") or {},
            }
            fix_delta_section = (
                "\n## FIX delta provenance\n\n```json\n"
                + json.dumps(durable_delta, sort_keys=True, ensure_ascii=False, indent=2)
                + "\n```\n"
            )
        body = f"""# STEP REVIEW {step_id} — {display}

## Scope checked

- {scope_label}
- Task contract
- REQ/ADR/OQ/architecture refs
- Implementation plan
- Diff/current code
- Tests/verification

## Findings

{_render_findings(data["findings"])}

## Machine-readable findings

```json
{render_machine_findings(data["findings"])}
```

## Verification observations

{data["verificationObservations"]}

## Verdict rationale

{data["rationale"]}
{completion_section}{fix_delta_section}"""
        return render_document(frontmatter, body)

    path, _created_at = create_durable_report(
        "REVIEW-",
        directory=directory,
        content_factory=content_factory,
        ledger=ledger,
    )
    errors = validate_review_report(
        root,
        path,
        require_current_revision=True,
        expected_step_id=step_id,
    )
    if errors:
        path.unlink(missing_ok=True)
        raise SemanticArtifactError(
            "generated STEP review failed canonical validation: " + "; ".join(errors)
        )
    report_rel = path.resolve().relative_to(root.resolve()).as_posix()
    try:
        provenance_recorded = record_review_report(
            root,
            step_id,
            {
                "path": report_rel,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "verdict": data["verdict"],
                "reviewedRevision": revision,
                "gateBasis": gate["basis"],
                **({"hostProof": proof, "completionResult": (
                    convergence["completionResult"] if convergence else data["verdict"].upper()
                )} if proof else {}),
            },
        )
    except (OSError, ValueError):
        provenance_recorded = False
    if proof and not provenance_recorded:
        raise SemanticArtifactError("Не удалось сохранить подтверждение REVIEW")
    clear_scope(root, step_id)
    result = {
        "schemaVersion": 1,
        "reviewContractVersion": FINDING_CONTRACT_VERSION,
        "status": data["verdict"].upper(),
        "provenanceRecorded": provenance_recorded,
        "completionResult": data["verdict"].upper(),
        "stepId": step_id,
        "verdict": data["verdict"],
        "report": path.resolve().relative_to(root.resolve()).as_posix(),
        "reviewedRevision": revision,
        "specializedReviewGate": {
            "basis": gate["basis"],
            "required": gate["required"],
            "surfaceMode": gate["surfaceMode"],
            "implementationBaseline": gate["implementationBaseline"],
            "changedPathsHash": gate["changedPathsHash"],
        },
    }
    if convergence is not None:
        result["completionGate"] = convergence
        result["completionResult"] = convergence["completionResult"]
        if convergence["completionResult"] == "PASS":
            completion = finalize_step_completion(root, step_id)
            result["stepCompletion"] = completion
            if not completion.get("completed"):
                result["completionResult"] = "BLOCKED"
                result["reasonCode"] = completion.get(
                    "reasonCode",
                    "STEP_COMPLETION_PROOF_INCOMPLETE",
                )
        else:
            result["reasonCode"] = convergence.get("reasonCode")
    return result


__all__ = [
    "SemanticArtifactError",
    "write_plan_draft",
    "write_planning_review",
    "write_step_review",
]
