#!/usr/bin/env python3
"""Versioned typed Control API над существующими Core engines."""
from __future__ import annotations

import hashlib
import hmac
import stat
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any

from command_dispatch import _dispatch_running, _semantic_handoff, _terminal, complete_dispatch, resume_dispatch, route_command, start_dispatch
from execution_status import (
    HumanInputResumeError,
    _resolve_terminal,
    block_execution,
    execution_state_lock,
    load_status,
    resume_human_execution,
)
from document_contract import parse_utc_timestamp
from side_effect_recovery import _secret_key_paths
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
    "SubmitHumanInput",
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
BLOCKER_KINDS = (
    "human_input",
    "contract_conflict",
    "environment",
    "external_effect_ambiguous",
    "budget_exhausted",
    "out_of_scope_mutation",
    "policy_forbidden",
    "unrecoverable_state",
)
_REASON_KIND_GROUPS = {
    "human_input": {
        "DIRTY_IMPLEMENTATION_BASELINE",
        "HUMAN_INPUT_REQUIRED",
        "MULTIPLE_RESUMABLE_EXECUTIONS",
        "NO_RESUMABLE_EXECUTION",
        "PORTABLE_CANDIDATES_AMBIGUOUS",
    },
    "contract_conflict": {
        "ACTIVE_EXECUTION_NOT_FOUND",
        "AMBIGUOUS_CTS_TRANSITION",
        "ARCHITECTURE_BASIS_CHANGED",
        "BASELINE_MISMATCH",
        "BLOCKER_INVALID",
        "CHAIN_NOT_ALLOWED",
        "COMMAND_BLOCKED",
        "COMMAND_NOT_CURRENT",
        "COMPLETED_STEP_RECOVERY_CONFLICT",
        "COMPLETION_CONTRACT_BLOCKED",
        "COMPLETION_PAYLOAD_MISSING",
        "COMPLETION_PRECHECK_BLOCKED",
        "CONTEXT_TARGET_MISSING",
        "CURRENT_COMMAND_MISSING",
        "DETACHED_HEAD",
        "DETAILS_INVALID",
        "DETERMINISTIC_RESULT_INVALID",
        "DOMAIN_MISMATCH",
        "EMPTY_CHAIN",
        "EMPTY_COMMAND",
        "EMPTY_SEGMENT",
        "EXECUTION_ID_MISMATCH",
        "EXECUTION_ID_REQUIRED",
        "EXECUTION_START_BLOCKED",
        "EXECUTION_STATE_BLOCKED",
        "FIX_BASELINE_BLOCKED",
        "FIX_DELTA_BLOCKED",
        "GIT_ROOT_MISMATCH",
        "HANDOFF_BRANCH_CHANGED",
        "HANDOFF_CHECK_BLOCKED",
        "HANDOFF_COLLISION",
        "HANDOFF_CONTRACT_STALE",
        "HANDOFF_HEAD_CHANGED",
        "HANDOFF_NOT_FOUND",
        "HANDOFF_NOT_PUBLISHED",
        "HANDOFF_OUTDATED",
        "HANDOFF_SCHEMA_INVALID",
        "HANDOFF_SOURCE_UNREACHABLE",
        "HANDOFF_STEP_CHANGED",
        "HANDOFF_UPSTREAM_DIVERGED",
        "HANDOFF_WORKTREE_MISMATCH",
        "HEAD_NOT_FULLY_PUBLISHED",
        "HEAD_NOT_PUBLISHED",
        "HUMAN_INPUT_INVALID",
        "IMPLEMENTATION_BASELINE_INVALID",
        "IMPLEMENTATION_BASELINE_MISSING",
        "INTENT_BASIS_INVALID",
        "INTENT_BASIS_MISSING",
        "INTENT_BASIS_SCHEMA_UNSUPPORTED",
        "INTENT_BASIS_STALE",
        "INTENT_BASIS_UNAVAILABLE",
        "INVALID_BRANCH_NAME",
        "INVALID_BRANCH_SLUG",
        "INVALID_CHAIN",
        "INVALID_COMMAND",
        "INVALID_COMMIT_TYPE",
        "INVALID_GIT_POLICY",
        "INVALID_GIT_ROOT",
        "INVALID_INPUT",
        "INVALID_INPUT_SYNTAX",
        "INVALID_JSON",
        "INVALID_PR_STATE",
        "INVALID_PROJECT_ROOT",
        "INVALID_REQUEST",
        "INVALID_RELEASE_TAG",
        "INVALID_SELECTION",
        "INVALID_STEP_ID",
        "INVALID_TARGET_SYNTAX",
        "INVALID_TRANSITION_TABLE",
        "INVALID_UPDATE_GRAPH",
        "INVALID_UPDATE_LOCK",
        "INVALID_UPDATE_POLICY",
        "INTEGRITY_VALIDATION_FAILED",
        "LATE_DEFECT_UNPROVEN",
        "LEGACY_ADOPTION_REQUIRED",
        "MANUAL_CONTINUATION_INPUTS_CHANGED",
        "MARKER_DRIFT",
        "MERGE_CONFLICT",
        "MISSING_DOMAIN",
        "MISSING_INPUT",
        "MISSING_TARGET",
        "MUTATION_PATHS_INVALID",
        "MUTATION_PATHS_REQUIRED",
        "MUTATION_SCOPE_UNAVAILABLE",
        "NEW_MANAGED_PATH_COLLISION",
        "NO_COMMITS",
        "NO_EXECUTABLE_STEP",
        "NO_UPDATE_PATH",
        "OPERATIONAL_REPORT_CHANGED",
        "OPERATIONAL_REPORT_CONTEXT_STALE",
        "OPERATIONAL_REPORT_IDENTITY_MISMATCH",
        "OPERATIONAL_REPORT_INVALID",
        "OPERATIONAL_REPORT_MISSING",
        "OPERATIONAL_REPORT_PATH_INVALID",
        "OPERATIONAL_REPORT_SCOPE_MISMATCH",
        "OPERATIONAL_REPORT_UNPROVEN",
        "OUTPUT_CONTRACT_INVALID",
        "OUTPUT_DECLARATIONS_REQUIRED",
        "OWNERSHIP_CLASS_CHANGE",
        "OWNERSHIP_OVERLAP",
        "PLAN_BASIS_STALE",
        "PLAN_INVALID",
        "PLAN_NOT_READY",
        "PLAN_PROOF_UNAVAILABLE",
        "PLAN_REVIEW_PROOF_MISSING",
        "PLAN_STAMP_BLOCKED",
        "PORTABLE_HANDOFF_CHANGED",
        "PORTABLE_HANDOFF_UNPROVEN",
        "PORTABLE_PLAN_RECHECK_REQUIRED",
        "PORTABLE_PLAN_UNPROVEN",
        "PORTABLE_PREVIEW_BLOCKED",
        "PORTABLE_REPLAN_REQUIRED",
        "PR_ALREADY_EXISTS",
        "PR_BASE_MISSING",
        "PR_BODY_INVALID",
        "PR_BODY_REQUIRED",
        "PR_FINISH_INVALID_RETURN_BRANCH",
        "PR_HEAD_MISMATCH",
        "PR_HEAD_SHA_MISMATCH",
        "PR_INPUT_MISSING",
        "PR_NOT_MERGED",
        "PR_QUERY_INVALID",
        "PR_STATE_BASE_MISMATCH",
        "PR_STATE_CONFLICT",
        "PR_STATE_HEAD_MISMATCH",
        "PR_STATE_NUMBER_MISMATCH",
        "PR_TEMPLATE_MISSING",
        "PR_TITLE_INVALID",
        "PR_TITLE_REQUIRED",
        "PROJECT_NOT_INITIALIZED",
        "PROJECT_STATUS_INTEGRITY_FAILED",
        "PROJECT_STATUS_PROJECTION_FAILED",
        "PROJECT_STATUS_STEP_LIST_FAILED",
        "PROPOSAL_ID_COLLISION",
        "PROPOSAL_ID_INVALID",
        "PROPOSAL_KIND_INVALID",
        "PROPOSAL_PAYLOAD_INVALID",
        "RECOVERED_COMMAND_BLOCKED",
        "RECOVERY_CONFLICT",
        "REMOTE_AHEAD",
        "REPOSITORY_RECOVERY_UNPROVEN",
        "REPOSITORY_STATE_INVALID",
        "RETURN_BRANCH_DIVERGED",
        "RETURN_BRANCH_LOCAL_AHEAD",
        "RETURN_BRANCH_MISSING",
        "RETURN_BRANCH_REMOTE_MISSING",
        "REVIEW_EXPECTATION_INVALID",
        "RUNTIME_PRECONDITION_FAILED",
        "SEMANTIC_ARTIFACT_BLOCKED",
        "SEMANTIC_FIELD_INVALID",
        "SELECTED_VERIFICATION_ERROR",
        "SOURCE_REF_MISSING",
        "SOURCE_TAG_MISSING",
        "SOURCE_TAG_MOVED",
        "STEP_ACTION_BLOCKED",
        "STEP_ACTION_STATE_INVALID",
        "STEP_ADD_BASELINE_MISSING",
        "STEP_ADD_RESULT_MISSING",
        "STEP_COMPLETION_PROOF_ERROR",
        "STEP_COMPLETION_PROOF_FAILED",
        "STEP_COMPLETION_PROOF_INCOMPLETE",
        "STEP_COMPLETION_PROJECTION_FAILED",
        "STEP_CONTEXT_BLOCKED",
        "STEP_CONTRACT_INVALID",
        "STEP_DOCUMENT_UNAVAILABLE",
        "STEP_DOCUMENT_UNSAFE",
        "STEP_ID_INVALID",
        "STEP_ID_MISMATCH",
        "STEP_INDEX_INVALID",
        "STEP_NEXT_EXECUTION_STATE_INVALID",
        "STEP_NEXT_STATE_INVALID",
        "STEP_NOT_IN_PROGRESS",
        "STEP_NOT_TRACKED",
        "STEP_REFERENCES_UNPROVEN",
        "STEP_RUN_ACTION_BLOCKED",
        "STEP_RUN_CHILD_MISSING",
        "STEP_RUN_STATE_INVALID",
        "STEP_TARGET_MISSING",
        "SUBJECT_CHANGED",
        "SYNC_DIVERGED",
        "SYNC_LOCAL_AHEAD",
        "TARGET_MISMATCH",
        "TASK_CONTRACT_CHANGED",
        "UNCONFIGURED_COMMAND",
        "UNEXPECTED_ARGUMENTS",
        "UNKNOWN_DOMAIN",
        "UNKNOWN_OPERATION",
        "UNSUPPORTED_DETERMINISTIC_HANDLER",
        "UNSUPPORTED_HARNESS_RELEASE",
        "UNSUPPORTED_MANAGED_MODE",
        "UNSUPPORTED_MULTI_PROJECT_CONTEXT",
        "UNSUPPORTED_SCHEMA_VERSION",
        "UPDATE_POLICY_TOPOLOGY_CHANGE",
        "VERIFICATION_BASELINE_CHANGED",
        "VERIFICATION_BLOCKED",
        "VERIFICATION_COMMAND_AMBIGUOUS",
        "VERIFICATION_COMMAND_EVIDENCE_AMBIGUOUS",
        "VERIFICATION_COMMAND_NOT_CONFIGURED",
        "VERIFICATION_COMMAND_NOT_PASS",
        "VERIFICATION_CONTENT_IDENTITY_INVALID",
        "VERIFICATION_CONTEXT_STALE",
        "VERIFICATION_CONTRACT_INVALID",
        "VERIFICATION_EXACT_COMMAND_NOT_EXECUTED",
        "VERIFICATION_CONTRACT_STALE",
        "VERIFICATION_DEPENDENCY_UNPROVEN",
        "VERIFICATION_EVIDENCE_MISSING",
        "VERIFICATION_EVIDENCE_STALE",
        "VERIFICATION_FRESHNESS_UNKNOWN",
        "VERIFICATION_INPUTS_STALE",
        "VERIFICATION_NOT_PASS",
        "VERIFICATION_PROOF_INVALID",
        "VERIFICATION_PROOF_MISMATCH",
        "VERIFICATION_PROOF_MISSING",
        "VERIFICATION_REQUIRES_DISPATCH",
        "VERIFICATION_STEP_TARGET_MISSING",
        "VERIFICATION_SUBJECT_STALE",
        "ACCEPTANCE_COVERAGE_INCOMPLETE",
        "ACCEPTANCE_COVERAGE_INVALID",
        "AGGREGATE_COMMAND_RESULTS_INCOMPLETE",
        "ARTIFACT_MATRIX_FAILED",
        "BASELINE_LOCK_INVALID",
        "CANARY_BASELINE_NOT_PREVIOUS_STABLE",
        "CANDIDATE_GRAPH_INVALID",
        "CANDIDATE_METADATA_INVALID",
        "CANDIDATE_METADATA_MISSING",
        "CANDIDATE_NOT_RELEASE_PREPARED",
        "CANDIDATE_POLICY_INVALID",
        "CANDIDATE_TAG_COLLISION",
        "CHECK_DEPENDENCY_CYCLE",
        "CHECK_DEPENDENCY_INVALID",
        "CHECK_ID_INVALID_OR_DUPLICATED",
        "CHECK_MAP_EMPTY",
        "CHECK_SCHEMA_INVALID",
        "COMMAND_COVERAGE_INCOMPLETE",
        "COMMAND_COVERAGE_INVALID",
        "COMMIT_INPUT_REQUIRED",
        "COMMIT_MESSAGE_INVALID",
        "COMMIT_MESSAGE_MISSING",
        "COMPOSITE_ACCEPTANCE_INCOMPLETE",
        "COMPOSITE_ACCEPTANCE_INVALID",
        "COMPOSITE_COMMAND_INVALID",
        "COMPOSITE_DEPENDENCIES_INVALID",
        "COMPOSITE_DEPENDENCY_CYCLE",
        "COMPOSITE_DEPENDENCY_INVALID",
        "COMPOSITE_EVIDENCE_INCOMPLETE",
        "COMPOSITE_GROUPS_REQUIRED",
        "COMPOSITE_GROUP_ID_INVALID",
        "COMPOSITE_GROUP_SCHEMA_INVALID",
        "COMPOSITE_GROUP_UNPROVEN",
        "COMPOSITE_REUSABLE_INVALID",
        "CONTRACT_UNPROVEN",
        "CORRECTIVE_LINK_MISSING",
        "CORRECTIVE_OBSERVATION_REQUIRES_FULL",
        "CORRECTIVE_REUSE_SCHEMA_INVALID",
        "CORRECTIVE_SOURCE_INVALID",
        "DEPENDENCY_LIST_INVALID",
        "FINDING_CONTRACT_INVALID",
        "FINDING_EVIDENCE_INCOMPLETE",
        "FULL_BASELINE_MISSING",
        "HARNESS_VALIDATION_FAILED",
        "HIGH_RISK_ACTIVE_FIX_REQUIRED",
        "HIGH_RISK_ACTIVE_STEP_REQUIRED",
        "HIGH_RISK_BASELINE_EXPIRED",
        "HIGH_RISK_CAPTURE_PRODUCER_MISMATCH",
        "HIGH_RISK_EXTERNAL_STATE_UNDECLARED",
        "HIGH_RISK_FAIL_REVIEW_UNPROVEN",
        "HIGH_RISK_FINDING_GROUP_UNMAPPED",
        "HIGH_RISK_FINDING_UNMAPPED",
        "HIGH_RISK_FIX_PRODUCER_MISMATCH",
        "HIGH_RISK_FULL_PROOF_INVALID",
        "HIGH_RISK_FULL_PROOF_REQUIRED",
        "HIGH_RISK_MAX_AGE_INVALID",
        "HIGH_RISK_OBLIGATIONS_INCOMPLETE",
        "HIGH_RISK_OBLIGATIONS_INVALID",
        "HIGH_RISK_PLANNING_REVIEW_REQUIRED",
        "HIGH_RISK_POLICY_SCHEMA_INVALID",
        "IMPACT_MAP_INVALID_JSON",
        "IMPACT_MAP_NOT_CONFIGURED",
        "IMPACT_MAP_SCHEMA_INVALID",
        "INFRASTRUCTURE_INVALID",
        "INPUT_PATTERNS_INVALID",
        "INVALID_CORRECTIVE_PLAN_REVIEW",
        "INVALID_CORRECTIVE_REVIEW_HISTORY",
        "INVALID_EXECUTION_ID",
        "LATEST_OLDER_THAN_CURRENT",
        "MANUAL_CONTINUATION_COMMAND_COVERAGE_INVALID",
        "MANUAL_CONTINUATION_EXECUTION_REQUIRED",
        "MANUAL_CONTINUATION_EXPIRED",
        "MANUAL_CONTINUATION_POLICY_INVALID",
        "MANUAL_CONTINUATION_POLICY_REQUIRED",
        "MANUAL_CONTINUATION_PRODUCER_MISMATCH",
        "MANUAL_CONTINUATION_STATE_CHANGED",
        "NEW_REVIEW_INVALID",
        "NEW_SOURCE_OBSERVATION_REQUIRES_FULL",
        "OBSERVATION_CHECK_UNKNOWN",
        "OPERATIONAL_REPORT_ALREADY_RECORDED",
        "OPERATIONAL_REPORT_CONTEXT_INVALID",
        "OPERATIONAL_REPORT_EXECUTION_STALE",
        "OWNER_NOT_RUNNING",
        "POST_UPDATE_GATE_FAILED",
        "PREVIOUS_STABLE_NOT_FOUND",
        "PR_RETURN_BRANCH_MISSING",
        "PR_SNAPSHOT_STALE",
        "REPORT_ALREADY_RECORDED",
        "REPORT_COMMAND_MISMATCH",
        "REPORT_EXECUTION_CONTEXT_INVALID",
        "REPORT_EXECUTION_STALE",
        "REPORT_KIND_UNSUPPORTED",
        "REPORT_PAYLOAD_INVALID",
        "REPORT_PLACEHOLDER",
        "REPORT_QUERY_MISMATCH",
        "REPORT_SCOPE_MISMATCH",
        "REPORT_TARGET_MISMATCH",
        "REPORT_TEMPLATE_INVALID",
        "REPORT_TEMPLATE_MISMATCH",
        "REPORT_VALIDATION_FAILED",
        "REPOSITORY_NOT_PUBLISHABLE",
        "REQUIRED_BRANCH_EXISTS",
        "REQUIRED_BRANCH_UNRESOLVED",
        "REUSABLE_MUST_BE_BOOLEAN",
        "REVISION_MISMATCH",
        "REVISION_MISSING",
        "RISK_REQUIRES_FULL",
        "SCHEMA_CHECK_FAILED",
        "SOURCE_BASELINE_NOT_PINNED",
        "SOURCE_CHECKPOINT_PROVENANCE_MISMATCH",
        "SOURCE_EVIDENCE_UNPROVEN",
        "SOURCE_RISK_REQUIRES_FULL",
        "STEP_MAP_MISSING",
        "STEP_MAP_SCHEMA_INVALID",
    },
    "environment": {
        "BINARY_MANAGED_PATH",
        "CLEANUP_UNAVAILABLE",
        "CONFIG_OR_IO_ERROR",
        "EVIDENCE_WRITE_FAILED",
        "EXECUTABLE_NOT_FOUND",
        "FETCH_FAILED",
        "GIT_ERROR",
        "GIT_PROOF_UNAVAILABLE",
        "GIT_ROOT_UNAVAILABLE",
        "GIT_UNAVAILABLE",
        "HANDOFF_WRITE_BLOCKED",
        "HARNESS_VALIDATOR_MISSING",
        "LOCAL_GIT_ERROR",
        "LOCK_ALREADY_EXISTS",
        "NON_UTF8_MANAGED_PATH",
        "PR_PROVIDER_FAILED",
        "PR_PROVIDER_INVALID_JSON",
        "PR_PROVIDER_TOOL_MISMATCH",
        "PR_PROVIDER_UNSUPPORTED",
        "PR_REPO_UNRESOLVED",
        "PROJECT_ROOT_UNAVAILABLE",
        "PROVIDER_API_UNAVAILABLE",
        "PROVIDER_AUTH_QUERY_FAILED",
        "PROVIDER_AUTH_REJECTED",
        "PROVIDER_AUTH_REQUIRED",
        "PROVIDER_CLI_EXEC_FAILED",
        "PROVIDER_CLI_NOT_FOUND",
        "PROVIDER_LOGIN_AMBIGUOUS",
        "REMOTE_MISSING",
        "SIDE_EFFECT_RECOVERY_PROBE_FAILED",
        "SKILL_MISSING",
        "SOURCE_GIT_ERROR",
        "SOURCE_PATH_MISSING",
        "SOURCE_TREE_ERROR",
        "SOURCE_UNAVAILABLE",
        "UPDATE_IN_PROGRESS",
        "UPDATE_JOURNAL_PENDING",
        "UPDATER_RELOAD_REQUIRED",
        "GIT_HEAD_UNAVAILABLE",
        "MANUAL_CONTINUATION_CHECKPOINT_UNAVAILABLE",
        "MINIMUM_LANE_REQUIRES_PYTHON_3_11",
        "SUBPROCESS_FAILED",
        "UNSUPPORTED_PYTHON",
        "WINDOWS_LANE_REQUIRES_WINDOWS",
        "UX_QUERY_FAILED",
        "VALIDATION_PREFLIGHT_ERROR",
        "VERIFICATION_RUNTIME_BLOCKED",
        "VERIFICATION_UNAVAILABLE",
        "BASELINE_CLONE_FAILED",
        "DELETE_UNAVAILABLE",
        "LOCK_FILE",
        "PR_MAINTENANCE_CAPABILITY_UNAVAILABLE",
        "REFERENCES_UNAVAILABLE",
        "REPORT_TEMPLATE_MISSING",
        "REQUIRED_CAPABILITY_UNAVAILABLE",
        "SIDE_EFFECT_CHECKPOINT_WRITE_FAILED",
        "SOURCE_MIRROR_FAILED",
        "TASK_DIRECTORY_UNAVAILABLE",
    },
    "external_effect_ambiguous": {
        "BRANCH_POSTCONDITION_FAILED",
        "COMMAND_INTERRUPTED",
        "COMMIT_POSTCONDITION_FAILED",
        "HANDOFF_PUBLICATION_MIXED",
        "MUTATION_FAILED",
        "ORCHESTRATION_ROOT_INTERRUPTED",
        "POSTCONDITION_FAILED",
        "PR_AMBIGUOUS",
        "PR_FINISH_POSTCONDITION_FAILED",
        "PR_POSTCONDITION_FAILED",
        "PUSH_POSTCONDITION_FAILED",
        "SIDE_EFFECT_RECOVERY_AMBIGUOUS",
        "SYNC_POSTCONDITION_FAILED",
        "PRIMARY_UPGRADE_WAS_NOOP",
        "RELOAD_DID_NOT_ADVANCE",
        "REPEATED_APPLY_NOT_NO_UPDATE",
        "SCHEMA_RECONCILE_FAILED",
        "SCHEMA_RECONCILE_INCOMPLETE",
        "TARGET_NOT_REACHED",
        "UPDATE_DID_NOT_ADVANCE",
        "UPDATE_FAILED",
        "UPDATE_STATE_MISMATCH",
    },
    "budget_exhausted": {
        "DETAILS_TOO_LARGE",
        "EXECUTION_CYCLE",
        "EXECUTION_DRIFT",
        "EXECUTION_STAGNATION",
        "FIX_REVIEW_LIMIT_REACHED",
        "GIT_TIMEOUT",
        "GIT_STATUS_TIMEOUT",
        "TIMEOUT",
        "HARNESS_VALIDATION_TIMEOUT",
        "MUTATION_TIMEOUT",
        "NO_PROGRESS",
        "PLAN_REVIEW_LIMIT_REACHED",
        "PR_PROVIDER_TIMEOUT",
        "PROPOSAL_RECEIPT_LIMIT",
        "REGRESSION",
        "REPEATED_FINDINGS",
        "REQUEST_TOO_LARGE",
        "RELOAD_LIMIT_EXCEEDED",
        "REPORT_CANDIDATES_EXCEEDED",
    },
    "out_of_scope_mutation": {
        "COMMIT_INPUT_CHANGED",
        "DIRTY_WORKTREE_PUSH_BLOCKED",
        "LOCAL_HARNESS_MODIFICATION",
        "MANAGED_PATH_COLLISION",
        "OUT_OF_SCOPE_MUTATION",
        "PR_BODY_CHANGED",
        "PR_TITLE_CHANGED",
        "PUSH_INPUT_CHANGED",
        "SELECTED_COMMAND_MUTATED_REPOSITORY",
        "SYNC_DIRTY_WORKTREE",
        "UNTRACKED_MANAGED_COLLISION",
        "VALIDATION_MUTATED_REPOSITORY",
        "VERIFICATION_MUTATED_REFS",
        "VERIFICATION_MUTATED_REPOSITORY",
        "WORKTREE_DIRTY",
        "ADOPTION_BASELINE_DRIFT",
        "CANDIDATE_CHANGED",
        "CHECKOUT_NOT_CLEAN",
        "COMMIT_MESSAGE_CHANGED",
        "CORRECTIVE_CHECK_CONTRACT_CHANGED",
        "CURRENT_RELEASE_DRIFT",
        "HISTORICAL_REVIEW_CHANGED",
        "HOST_CHECKOUT_MUTATED",
        "INCREMENTAL_BASELINE_CHANGED",
        "INCREMENTAL_SELECTION_CHANGED",
        "PROJECT_OWNED_STATE_CHANGED",
        "PR_FINISH_DIRTY_WORKTREE",
        "REPEATED_APPLY_MUTATED_PROJECT",
        "REPORT_SOURCE_CHANGED",
        "SOURCE_LOCAL_PROOF_CHANGED",
        "SOURCE_VERIFICATION_POLICY_CHANGED",
    },
    "policy_forbidden": {
        "REVIEW_MODE_CONFLICT",
        "REVIEW_ATTESTATION_REQUIRED",
        "REVIEW_ATTESTATION_INVALID",
        "BLOCKER_NOT_RESUMABLE",
        "BLOCKER_RETRY_FORBIDDEN",
        "CANONICAL_WRITER_REQUIRED",
        "COMMIT_MESSAGE_PATH_BLOCKED",
        "EMPTY_COMMIT_BLOCKED",
        "MODE_PHASE_NOT_APPLICABLE",
        "PORTABLE_COMMAND_NOT_ALLOWED",
        "PORTABLE_LOCAL_HISTORY_PRESENT",
        "PR_DRAFT_UNSUPPORTED",
        "PR_INPUT_PATH_BLOCKED",
        "PR_TEMPLATE_ESCAPE",
        "PROJECT_ROOT_ESCAPE",
        "PROTECTED_BRANCH_COMMIT_BLOCKED",
        "PROTECTED_BRANCH_PUSH_BLOCKED",
        "PROTECTED_BRANCH_REQUIRES_NEW_BRANCH",
        "STEP_UNSAFE",
        "TASK_DIRECTORY_UNSAFE",
        "TRACKED_ONLY_NEW_FILES",
        "UNSAFE_LOCAL_PATH",
        "UNSAFE_MUTATION_PLAN",
        "UNSAFE_PATH",
        "UNSAFE_SOURCE_PATH",
        "HANDOFF_PATH_UNSAFE",
        "HIGH_RISK_CAPTURE_PROOF_SYMLINK",
        "IMPACT_MAP_MISSING_OR_SYMLINK",
        "INPUT_PATTERN_UNSAFE",
        "MANUAL_CONTINUATION_SYMLINK",
        "REPORT_DIRECTORY_UNSAFE",
        "REPORT_SECTION_UNSAFE",
        "UNSAFE_FILE_TYPE",
        "UNSAFE_LINK",
        "UNSAFE_PARENT",
    },
    "unrecoverable_state": {
        "CANONICAL_REENTRY_UNPROVEN",
        "COMPLETION_PROOF_MISSING",
        "DISPATCH_BLOCKED",
        "EXECUTION_BLOCKED",
        "EXECUTION_COMPLETE_BLOCKED",
        "EXECUTION_NOT_FOUND",
        "EXECUTION_STATE_CORRUPTED",
        "EXECUTION_STATE_INCOMPATIBLE",
        "EXECUTION_STATE_UNAVAILABLE",
        "INTERNAL_ERROR",
        "NEXT_DISPATCH_BLOCKED",
        "NOT_SEMANTIC",
        "OPERATION_BLOCKED",
        "OPERATION_NOT_IMPLEMENTED",
        "ORCHESTRATION_DISPATCH_BLOCKED",
        "PR_MAINTENANCE_BLOCKED",
        "PROPOSAL_ARTIFACT_CHANGED",
        "PROPOSAL_ARTIFACT_INVALID",
        "PROPOSAL_RECEIPT_INVALID",
        "REFLECTION_BLOCKED",
        "RESUME_DISPATCH_BLOCKED",
        "ROUTE_BLOCKED",
        "SIDE_EFFECT_CHECKPOINT_INVALID",
        "STALE_HUMAN_INPUT",
        "STALE_SEMANTIC_RESULT",
        "UPDATE_JOURNAL_INVALID",
        "UPDATE_RESULT_INVALID",
        "CURRENT_HARNESS_INVALID",
        "FULL_BASELINE_CORRUPT",
        "FULL_BASELINE_INVALID",
        "GIT_TREE_ENTRY_INVALID",
        "INVALID_STAGE_RESULT",
        "MANUAL_CONTINUATION_CHECKPOINT_INVALID",
        "MANUAL_CONTINUATION_EXECUTION_AMBIGUOUS",
        "MANUAL_CONTINUATION_RESULTS_INVALID",
        "REPORT_EXECUTION_AMBIGUOUS",
        "SOURCE_CACHE_INVALID",
        "UNKNOWN_OWNER",
        "UNKNOWN_UPDATE_RESULT",
    },
}
BLOCKER_REASON_KINDS = {
    reason_code: kind
    for kind, reason_codes in _REASON_KIND_GROUPS.items()
    for reason_code in reason_codes
}


def _blocker(reason_code: Any) -> dict[str, Any]:
    kind = BLOCKER_REASON_KINDS.get(str(reason_code or "EXECUTION_BLOCKED"), "unrecoverable_state")
    return {
        "blockerKind": kind,
        "resumableAfterInput": kind == "human_input",
    }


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
        blocker: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.category = category
        self.retryable = retryable
        self.requires_human = requires_human
        self.details = details
        self.blocker = blocker


def _compact_json(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def _validated_question(value: Any, kind: str, *, required: bool) -> dict[str, Any] | None:
    if value is None:
        if required:
            raise ControlApiError("BLOCKER_INVALID", "human_input requires a structured question")
        return None
    if kind != "human_input" or not isinstance(value, dict):
        raise ControlApiError("BLOCKER_INVALID", "question is allowed only as an object for human_input")
    if set(value) != {"id", "prompt", "choices", "affectedArtifacts"}:
        raise ControlApiError("BLOCKER_INVALID", "question must contain exactly id, prompt, choices and affectedArtifacts")
    question_id = value.get("id")
    prompt = value.get("prompt")
    choices = value.get("choices")
    artifacts = value.get("affectedArtifacts")
    if not isinstance(question_id, str) or PROPOSAL_ID_RE.fullmatch(question_id) is None:
        raise ControlApiError("BLOCKER_INVALID", "question.id has an invalid format")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ControlApiError("BLOCKER_INVALID", "question.prompt must be a non-empty string")
    if (
        not isinstance(choices, list)
        or any(not isinstance(item, str) or not item.strip() for item in choices)
        or len(set(choices)) != len(choices)
    ):
        raise ControlApiError("BLOCKER_INVALID", "question.choices must be a unique string array")
    if (
        not isinstance(artifacts, list)
        or any(not isinstance(item, str) or not item.strip() for item in artifacts)
        or len(set(artifacts)) != len(artifacts)
    ):
        raise ControlApiError("BLOCKER_INVALID", "question.affectedArtifacts must be a unique string array")
    return {
        "id": question_id,
        "prompt": prompt,
        "choices": list(choices),
        "affectedArtifacts": list(artifacts),
    }


def _execution_blocker(
    execution: dict[str, Any],
    *,
    reason_code: str | None = None,
    question: dict[str, Any] | None = None,
) -> dict[str, Any]:
    blocked_by = execution.get("blockedBy") if isinstance(execution.get("blockedBy"), dict) else {}
    details = blocked_by.get("details") if isinstance(blocked_by.get("details"), dict) else {}
    stored = details.get("blocker") if isinstance(details.get("blocker"), dict) else {}
    reason = reason_code or str(blocked_by.get("reasonCode") or "EXECUTION_BLOCKED")
    base = _blocker(reason)
    kind = str(base["blockerKind"])
    if question is None:
        raw_question = stored.get("question")
        if raw_question is None and kind == "human_input" and isinstance(details.get("question"), str):
            raw_question = {
                "id": "q-legacy",
                "prompt": details["question"],
                "choices": [],
                "affectedArtifacts": [],
            }
        question = _validated_question(raw_question, kind, required=False)
    current = execution.get("current") if isinstance(execution.get("current"), dict) else {}
    identity = _compact_json({
        "executionId": execution.get("executionId"),
        "command": current.get("command"),
        "attempt": current.get("attempt", 1),
        "reasonCode": reason,
    })
    blocker_id = "block-" + hashlib.sha256(identity).hexdigest()[:24]
    if stored:
        if (
            stored.get("blockerId") != blocker_id
            or stored.get("blockerKind") != kind
            or stored.get("resumableAfterInput") is not (kind == "human_input")
        ):
            raise ControlApiError("BLOCKER_INVALID", "stored blocker identity or kind is invalid", category="state")
    return {
        "blockerId": blocker_id,
        **base,
        **({"question": question} if question is not None else {}),
    }


def _error(
    operation: str | None,
    code: str,
    message: str,
    *,
    category: str = "validation",
    retryable: bool = False,
    requires_human: bool = False,
    details: dict[str, Any] | None = None,
    blocker: dict[str, Any] | None = None,
) -> dict[str, Any]:
    normalized_blocker = blocker or _blocker(code)
    error: dict[str, Any] = {
        "code": code,
        "category": category,
        "message": message[:2048],
        "retryable": retryable,
        "requiresHuman": requires_human,
        "blocker": normalized_blocker,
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
        "blocker": normalized_blocker,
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
    view = {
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
    if status == "blocked":
        view["blocker"] = _execution_blocker(execution)
    return view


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
    if status == "BLOCKED":
        blocker = response.get("blocker") or _blocker(response.get("reasonCode"))
        response["blocker"] = blocker
        values["blocker"] = blocker
    if status == "SEMANTIC":
        values["handoff"] = response
    else:
        values["result"] = response
    return _success(operation, status, **values)


def _start_step_run(root: Path, value: dict[str, Any]) -> dict[str, Any]:
    step_id = value.get("stepId")
    if not isinstance(step_id, str) or re.fullmatch(r"STEP-\d{3,}", step_id) is None:
        raise ControlApiError("STEP_ID_INVALID", "stepId must be STEP-NNN")
    mode = value.get("reviewMode", "interactive")
    if mode not in ("interactive", "unattended"):
        raise ControlApiError("INVALID_INPUT", "reviewMode must be interactive or unattended")
    scope_issues = mutation_scope_issues(root, read_task(root, step_id), required=True)
    if scope_issues:
        raise ControlApiError(
            "MUTATION_PATHS_REQUIRED",
            "; ".join(scope_issues)[:2048],
            category="conflict",
            requires_human=True,
            details={"remediation": f"Подтверди mutation_paths через STEP PLAN {step_id} и повтори unattended RUN"},
        )
    with execution_state_lock(root):
        status = load_status(root, read_only=True)
        blocked = next((
            item for item in status.get("executions", [])
            if item.get("rootCommand") == f"STEP RUN {step_id}" and item.get("status") == "blocked"
        ), None)
        if blocked is not None:
            blocker = _execution_blocker(blocked)
            kind = blocker["blockerKind"]
            if kind == "human_input":
                raise ControlApiError(
                    "HUMAN_INPUT_REQUIRED",
                    "execution requires SubmitHumanInput for its exact blockerId",
                    category="conflict",
                    requires_human=True,
                    details={"blocker": blocker},
                    blocker=blocker,
                )
            if kind in {"external_effect_ambiguous", "policy_forbidden", "unrecoverable_state"}:
                raise ControlApiError(
                    "BLOCKER_RETRY_FORBIDDEN",
                    f"automatic retry is forbidden for {kind}",
                    category="conflict",
                    details={"blocker": blocker},
                    blocker=blocker,
                )
        resuming = next((
            item for item in status.get("executions", [])
            if item.get("rootCommand") == f"STEP RUN {step_id}" and item.get("status") == "running"
        ), None)
        previous = resuming or blocked
        if previous:
            previous_mode = previous.get("reviewMode", "interactive")
            mode = value.get("reviewMode", previous_mode)
            if mode != previous_mode and (resuming or previous_mode == "unattended"):
                raise ControlApiError("REVIEW_MODE_CONFLICT", "Нельзя менять режим активного RUN или ослаблять его при retry")
        snapshot = worktree_mutation_snapshot(root)
        if not resuming and mutation_snapshot_is_dirty(snapshot) and value.get("inputSnapshot") != snapshot:
            raise ControlApiError(
                "DIRTY_IMPLEMENTATION_BASELINE",
                "Unattended RUN requires an exact inputSnapshot for a pre-existing dirty worktree",
                category="conflict",
                requires_human=True,
                details={"remediation": "Получи inputSnapshot через GetProjectContext, проверь его и передай в StartOrResumeStepRun"},
            )
        return _dispatch_result("StartOrResumeStepRun", start_command(root, f"STEP RUN {step_id}", review_mode=mode))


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
                    or (value.get("state") == "accepted" and not value.get("artifact"))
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
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = _error(
        "SubmitSemanticProposal", code, message,
        category="state", retryable=retryable, details=details,
    )
    response["executionId"] = receipt.get("executionId")
    response["receipt"] = {
        "proposalId": receipt["proposalId"],
        "payloadDigest": receipt["payloadDigest"],
        "state": receipt["state"],
        "reused": False,
    }
    return response


# Адрес канала задаёт доверенная установка, никогда request, HOME или workspace.
HOST_INBOX = Path("/run/ai-development-harness")


def _host_file(name: str, limit: int) -> bytes:
    fd = os.open(HOST_INBOX / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("Небезопасный файл подтверждения")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Превышен размер подтверждения")
        return data


def _host_pair(root: Path, execution_id: str) -> dict[str, Any]:
    if os.name != "posix" or not re.fullmatch(r"exec-[a-f0-9]{32}", execution_id):
        raise ValueError("Локальный канал недоступен")
    if HOST_INBOX.resolve() != HOST_INBOX or HOST_INBOX.is_relative_to(root):
        raise ValueError("Канал внутри проекта или через symlink")
    info = HOST_INBOX.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Небезопасный каталог подтверждений")
    key = _host_file("key", 32)
    data = json.loads(_host_file(f"{execution_id}.json", MAX_DETAILS_BYTES))
    if len(key) != 32 or not isinstance(data, dict) or _secret_key_paths(data):
        raise ValueError("Некорректный формат подтверждения")
    signature = data.pop("signature", None)
    if not isinstance(signature, str) or not hmac.compare_digest(
        hmac.new(key, _compact_json(data), "sha256").hexdigest(), signature,
    ):
        raise ValueError("Нет действительной подписи")
    return data


def _review_proof(
    root: Path, expectation: dict[str, Any], receipt: dict[str, Any], payload: dict[str, Any],
) -> str:
    """Одна подпись связывает обе сессии, принятый IMPLEMENT/FIX и точные байты REVIEW."""
    invalid = ControlApiError(
        "REVIEW_ATTESTATION_INVALID", "Не подтверждено происхождение независимого REVIEW", category="security",
    )
    execution_id = expectation["executionId"]
    try:
        pair = _host_pair(root, execution_id)
        proof = "sha256:" + hashlib.sha256(_compact_json(pair)).hexdigest()
        author = pair.pop("author")
        reviewer = pair.pop("reviewer")
        committed = expectation["authorCommit"]
        proposal = expectation["authorProposal"]
        revision = expectation["repositoryRevision"]
        for job in (author, reviewer):
            for field in ("jobId", "sessionId", "runtimeId"):
                if not PROPOSAL_ID_RE.fullmatch(job[field]):
                    raise invalid
            if set(job) != {"jobId", "sessionId", "runtimeId", "role", "startedAt", "finishedAt",
                            "proposalId", "proposalSha256"}:
                raise invalid
        if (receipt["executionId"] != execution_id or not PROPOSAL_ID_RE.fullmatch(pair["attestationId"])
                or type(pair["schemaVersion"]) is not int or pair != {
                    "schemaVersion": 1, "attestationId": pair["attestationId"], "projectRoot": str(root),
                    "executionId": execution_id, "rootExecutionId": execution_id,
                    "worktreeHash": revision["worktree_hash"], "gitHead": revision["git_head"],
                } or committed["revision"] != revision):
            raise invalid
        if (author["role"] != "implementer" or reviewer["role"] != "reviewer"
                or author["jobId"] == reviewer["jobId"] or author["sessionId"] == reviewer["sessionId"]
                or author["proposalId"] != proposal["proposalId"]
                or author["proposalSha256"] != "sha256:" + proposal["payloadDigest"]
                or reviewer["proposalId"] != receipt["proposalId"]
                or reviewer["proposalSha256"] != "sha256:" + hashlib.sha256(_compact_json(payload)).hexdigest()):
            raise invalid
        now = datetime.now(timezone.utc)
        finished = parse_utc_timestamp(reviewer["finishedAt"])
        if not (parse_utc_timestamp(author["startedAt"]) <= parse_utc_timestamp(author["finishedAt"])
                <= parse_utc_timestamp(committed["committedAt"]) < parse_utc_timestamp(reviewer["startedAt"])
                <= finished <= now):
            raise invalid
        # Свежесть проверяется при первом принятии. При восстановлении
        # уже записанных байтов обязателен тот же подписанный proof.
        if receipt.get("artifact"):
            if receipt.get("hostProof") != proof:
                raise invalid
        elif now - finished > timedelta(minutes=15):
            raise invalid
    except FileNotFoundError as exc:
        raise ControlApiError(
            "REVIEW_ATTESTATION_REQUIRED", "Требуется подтверждение хоста для независимого REVIEW", category="security",
        ) from exc
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
        raise invalid from exc
    return proof


class ProposalLedger:
    def __init__(self, root: Path, receipt: dict[str, Any]) -> None:
        self.root = root
        self.receipt = receipt

    def review_proof(self, expectation: dict[str, Any], payload: dict[str, Any]) -> str:
        artifact = self.receipt.get("artifact")
        if artifact:
            path = self._stored_path(artifact["path"])
            staging = self._stored_path(artifact["staging"])
            # До первой записи байтов резервацию можно повторить с новой
            # сессией. Подтверждённая публикация не создаётся заново.
            if not os.path.lexists(path) and not os.path.lexists(staging):
                if "inode" in artifact:
                    raise ControlApiError("PROPOSAL_ARTIFACT_CHANGED", "Опубликованный REVIEW отсутствует")
                self.release(path)
        proof = _review_proof(self.root, expectation, self.receipt, payload)
        self.receipt["hostProof"] = proof
        # При сбое до или после os.link временный файл не должен менять
        # stamped revision и состав обязательных reviewers при повторе.
        self.staging_directory = _receipt_path(self.root, self.receipt["proposalId"]).parent
        return proof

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
                raw_details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
                details = {
                    key: raw_details[key]
                    for key in ("requiredGates", "violatingPaths", "truncatedViolatingPaths")
                    if key in raw_details
                }
                return _proposal_error(
                    receipt,
                    str(raw.get("reasonCode") or "EXECUTION_COMPLETE_BLOCKED"),
                    str(raw.get("message") or "completion was rejected without a state commit"),
                    retryable=True,
                    details=details or None,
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
    with execution_state_lock(root):
        return _block_execution_locked(root, value)


def _block_execution_locked(root: Path, value: dict[str, Any]) -> dict[str, Any]:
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
    blocker_kind = _blocker(reason_code)["blockerKind"]
    question = _validated_question(
        (details or {}).get("question"),
        str(blocker_kind),
        required=blocker_kind == "human_input",
    )
    blocker = _execution_blocker(execution, reason_code=reason_code, question=question)
    normalized_details = dict(details or {})
    if question is not None:
        normalized_details["question"] = question
    normalized_details["blocker"] = blocker
    if len(_compact_json(normalized_details)) > MAX_DETAILS_BYTES:
        raise ControlApiError("DETAILS_TOO_LARGE", f"details exceed {MAX_DETAILS_BYTES} UTF-8 JSON bytes")
    blocked_by = {
        "reasonCode": reason_code,
        "message": message,
        "requiresHuman": True,
        "details": normalized_details,
    }
    if len(_compact_json(blocked_by)) > MAX_DETAILS_BYTES:
        raise ControlApiError("DETAILS_TOO_LARGE", f"blockedBy exceeds {MAX_DETAILS_BYTES} UTF-8 JSON bytes")
    blocked = block_execution(
        root,
        str(execution["rootCommand"]),
        command=command,
        expected_execution_id=str(execution_id),
        details=blocked_by,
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
            "requiresHuman": blocked_by.get("requiresHuman") is not False,
            "details": details,
            "blocker": _execution_blocker(execution),
        })
    return _success("ListHumanBlockers", "PASS", blockers=blockers)


def _human_input_receipt_id(execution_id: str, blocker_id: str) -> str:
    identity = _compact_json({"executionId": execution_id, "blockerId": blocker_id})
    return "human-input-" + hashlib.sha256(identity).hexdigest()[:32]


def _human_input_response(receipt: dict[str, Any], raw: dict[str, Any], *, reused: bool) -> dict[str, Any]:
    response = _dispatch_result("SubmitHumanInput", raw)
    response["receipt"] = {
        "proposalId": receipt["proposalId"],
        "payloadDigest": receipt["payloadDigest"],
        "state": receipt["state"],
        "reused": reused,
    }
    return response


def _human_input_handoff(root: Path, execution: dict[str, Any], blocker_id: str, answer: str) -> dict[str, Any]:
    current = execution.get("current") if isinstance(execution.get("current"), dict) else {}
    if execution.get("status") == "running":
        command = str(current.get("command") or "")
        if command == execution.get("rootCommand"):
            raw = _dispatch_running(root, execution, command)
        else:
            raw = _semantic_handoff(root, execution, command)
        raw["humanInput"] = {"blockerId": blocker_id, "answer": answer}
        return raw
    if execution.get("status") == "complete":
        transition = execution.get("humanInputTransition") if isinstance(execution.get("humanInputTransition"), dict) else {}
        terminal_result = transition.get("result")
        if not isinstance(terminal_result, dict):
            raise ControlApiError("STALE_HUMAN_INPUT", "terminal outcome is missing from human-input proof", category="conflict")
        raw = _terminal(root, execution, _resolve_terminal(execution), result=terminal_result)
        raw["humanInput"] = {"blockerId": blocker_id, "answer": answer}
        return raw
    blocked_by = execution.get("blockedBy") if isinstance(execution.get("blockedBy"), dict) else {}
    return {
        "schemaVersion": SCHEMA_VERSION,
        "status": "BLOCKED",
        "executionId": execution.get("executionId"),
        "rootCommand": execution.get("rootCommand"),
        "command": current.get("command"),
        "reasonCode": blocked_by.get("reasonCode") or "EXECUTION_BLOCKED",
        "blockedBy": blocked_by,
        "blocker": _execution_blocker(execution),
    }


def _submit_human_input(root: Path, value: dict[str, Any]) -> dict[str, Any]:
    execution_id = value.get("executionId")
    blocker_id = value.get("blockerId")
    answer = value.get("answer")
    if (
        not isinstance(execution_id, str) or not execution_id
        or not isinstance(blocker_id, str) or PROPOSAL_ID_RE.fullmatch(blocker_id) is None
        or not isinstance(answer, str) or not answer.strip()
    ):
        raise ControlApiError("HUMAN_INPUT_INVALID", "executionId, blockerId and a non-empty string answer are required")
    payload = {"executionId": execution_id, "blockerId": blocker_id, "answer": answer}
    if len(_compact_json(payload)) > MAX_DETAILS_BYTES:
        raise ControlApiError("DETAILS_TOO_LARGE", f"human input exceeds {MAX_DETAILS_BYTES} UTF-8 JSON bytes")
    digest = hashlib.sha256(_compact_json(payload)).hexdigest()
    receipt_id = _human_input_receipt_id(execution_id, blocker_id)
    with execution_state_lock(root):
        receipt = _load_receipt(root, receipt_id)
        if receipt is not None:
            if (
                receipt.get("proposalKind") != "human_input"
                or receipt.get("executionId") != execution_id
                or receipt.get("blockerId") != blocker_id
                or receipt.get("payloadDigest") != digest
            ):
                raise ControlApiError("STALE_HUMAN_INPUT", "blocker was already answered with different input", category="conflict")
        try:
            kind, execution = _execution(root, execution_id)
        except ControlApiError as exc:
            if (
                exc.code == "EXECUTION_NOT_FOUND"
                and receipt is not None
                and isinstance(receipt.get("response"), dict)
            ):
                return _human_input_response(receipt, receipt["response"], reused=True)
            raise ControlApiError("STALE_HUMAN_INPUT", "executionId is stale or unknown", category="conflict") from exc
        if receipt is not None and isinstance(receipt.get("response"), dict):
            if kind == "active" and execution.get("status") == "blocked":
                current = execution.get("current") if isinstance(execution.get("current"), dict) else {}
                proof = execution.get("humanInput") if isinstance(execution.get("humanInput"), dict) else {}
                blocked_by = execution.get("blockedBy") if isinstance(execution.get("blockedBy"), dict) else {}
                guard_replay = (
                    receipt["response"].get("status") == "BLOCKED"
                    and proof.get("receiptId") == receipt_id
                    and proof.get("blockerId") == blocker_id
                    and proof.get("answerDigest") == digest
                    and proof.get("command") == current.get("command")
                    and proof.get("attempt") == current.get("attempt")
                    and proof.get("guardReasonCode") == blocked_by.get("reasonCode")
                )
                if _execution_blocker(execution)["blockerId"] != blocker_id and not guard_replay:
                    raise ControlApiError("STALE_HUMAN_INPUT", "blocker changed after the cached response", category="conflict")
            return _human_input_response(receipt, receipt["response"], reused=True)
        if receipt is not None and receipt.get("state") == "resume_started":
            owns_original_blocker = False
            if kind == "active" and execution.get("status") == "blocked":
                owns_original_blocker = _execution_blocker(execution)["blockerId"] == blocker_id
            if not owns_original_blocker:
                current = execution.get("current") if isinstance(execution.get("current"), dict) else {}
                proof = execution.get("humanInput") if isinstance(execution.get("humanInput"), dict) else {}
                proof_matches = (
                    proof.get("receiptId") == receipt_id
                    and proof.get("blockerId") == blocker_id
                    and proof.get("answerDigest") == digest
                    and proof.get("command") == current.get("command")
                    and proof.get("attempt") == current.get("attempt")
                )
                transition = execution.get("humanInputTransition") if isinstance(execution.get("humanInputTransition"), dict) else {}
                transition_matches = (
                    transition.get("receiptId") == receipt_id
                    and transition.get("blockerId") == blocker_id
                    and transition.get("answerDigest") == digest
                    and receipt.get("rootHandoff") is True
                    and transition.get("fromCommand") == receipt.get("command")
                    and transition.get("fromAttempt") == receipt.get("resumeAttempt")
                    and transition.get("toCommand") == current.get("command")
                    and (
                        transition.get("terminal") is True
                        or transition.get("toAttempt") == current.get("attempt")
                    )
                )
                if not proof_matches and not transition_matches:
                    raise ControlApiError("STALE_HUMAN_INPUT", "execution changed without a matching human-input proof", category="conflict")
                blocked_by = execution.get("blockedBy") if isinstance(execution.get("blockedBy"), dict) else {}
                if execution.get("status") == "blocked":
                    if not proof_matches or current.get("status") != "blocked" or proof.get("guardReasonCode") != blocked_by.get("reasonCode"):
                        raise ControlApiError("STALE_HUMAN_INPUT", "execution was blocked again after human-input resume", category="conflict")
                elif transition_matches and transition.get("terminal") is True:
                    if kind != "terminal" or execution.get("status") != "complete" or current.get("status") != "complete":
                        raise ControlApiError("STALE_HUMAN_INPUT", "terminal execution does not match human-input proof", category="conflict")
                elif execution.get("status") != "running" or current.get("status") != "running" or (proof_matches and proof.get("guardReasonCode") is not None):
                    raise ControlApiError("STALE_HUMAN_INPUT", "execution moved after human-input resume", category="conflict")
                raw = _human_input_handoff(root, execution, blocker_id, answer)
                receipt["state"] = "completed"
                receipt["response"] = raw
                _save_receipt(root, receipt)
                return _human_input_response(receipt, raw, reused=False)
        if kind != "active" or execution.get("status") != "blocked":
            raise ControlApiError("STALE_HUMAN_INPUT", "execution no longer owns this blocker", category="conflict")
        blocker = _execution_blocker(execution)
        if blocker["blockerId"] != blocker_id:
            raise ControlApiError("STALE_HUMAN_INPUT", "blockerId does not match the current blocker", category="conflict")
        if blocker["blockerKind"] != "human_input":
            raise ControlApiError(
                "BLOCKER_NOT_RESUMABLE",
                f"{blocker['blockerKind']} cannot be resumed by human input",
                category="conflict",
                blocker=blocker,
            )
        question = blocker.get("question")
        if not isinstance(question, dict):
            raise ControlApiError("BLOCKER_INVALID", "human_input blocker has no structured question", category="state")
        if question["choices"] and answer not in question["choices"]:
            raise ControlApiError("HUMAN_INPUT_INVALID", "answer must be one of question.choices")
        if receipt is None:
            receipt = {
                "schemaVersion": 1,
                "proposalId": receipt_id,
                "proposalKind": "human_input",
                "payloadDigest": digest,
                "executionId": execution_id,
                "blockerId": blocker_id,
            }
        current = execution.get("current") if isinstance(execution.get("current"), dict) else {}
        receipt["command"] = current.get("command")
        receipt["resumeAttempt"] = int(current.get("attempt", 1)) + 1
        receipt["rootHandoff"] = current.get("command") == execution.get("rootCommand")
        receipt["state"] = "resume_started"
        _save_receipt(root, receipt)
        try:
            resumed = resume_human_execution(
                root,
                execution_id,
                blocker_id,
                receipt_id=receipt_id,
                answer_digest=digest,
                normalized_blocker=blocker,
            )
        except HumanInputResumeError as exc:
            raise ControlApiError(exc.code, str(exc), category="conflict") from exc
        raw = _human_input_handoff(root, resumed, blocker_id, answer)
        receipt["state"] = "completed"
        receipt["response"] = raw
        _save_receipt(root, receipt)
        return _human_input_response(receipt, raw, reused=False)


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
        if operation == "SubmitHumanInput":
            return _submit_human_input(root, value)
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
            blocker=exc.blocker,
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
