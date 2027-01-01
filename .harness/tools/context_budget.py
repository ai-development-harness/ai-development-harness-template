#!/usr/bin/env python3
"""Deterministic budget gate для always-on и phase-specific контекста Harness.

Модельно-независимая метрика Unicode characters не требует внешних dependencies.
Always-on budget включает AGENTS.md без project-generated marker blocks и
CLAUDE.md adapter. Phase budget отдельно измеряет каждый skill и фактические
reference envelope plan/implement/review от dispatcher на временной fixture.

PROJECT-CONTEXT и SKILL-ROUTING учитываются отдельно как project-owned контекст.
Budget constants первоначально введены в v0.7.0 и после bootstrap refactor
зафиксированы на новом минимальном baseline. Их изменение является явным
архитектурным решением и должно быть видно в diff/review.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any


SCHEMA_VERSION = 1
PROJECT_MARKERS = ("PROJECT-CONTEXT", "SKILL-ROUTING")

DEFAULT_BUDGETS: dict[str, dict[str, Any]] = {
    "codex": {
        "files": ("AGENTS.md",),
        "max_chars": 7224,
    },
    "claude": {
        "files": ("AGENTS.md", "CLAUDE.md"),
        "max_chars": 8029,
    },
}

PHASE_SKILLS = {
    "plan": ".agents/skills/plan-step/SKILL.md",
    "implement": ".agents/skills/implement-step/SKILL.md",
    "review": ".agents/skills/review-step/SKILL.md",
}
SKILL_CEILINGS = {
    "default": 12000,
    PHASE_SKILLS["plan"]: 12000,
    PHASE_SKILLS["implement"]: 6500,
    PHASE_SKILLS["review"]: 10000,
}
PHASE_CEILINGS = {
    "plan": {"handoff": 12000, "total": 22000},
    "implement": {"handoff": 10000, "total": 16500},
    "review": {"handoff": 12000, "total": 22000},
}


def _strip_project_blocks(text: str) -> tuple[str, int, list[str]]:
    """Исключить project-owned generated blocks из core Harness budget.

    Marker boundary проверяется fail-closed: незакрытый/дублирующийся marker не
    должен позволять случайно исключить произвольный хвост AGENTS.md из budget.
    """
    controlled = text
    project_chars = 0
    errors: list[str] = []

    for marker in PROJECT_MARKERS:
        start = f"<!-- {marker}:START -->"
        end = f"<!-- {marker}:END -->"
        start_count = controlled.count(start)
        end_count = controlled.count(end)

        if start_count == 0 and end_count == 0:
            continue
        if start_count != 1 or end_count != 1:
            errors.append(
                f"AGENTS.md: marker {marker} must have exactly one START and END"
            )
            continue

        pattern = re.compile(
            rf"{re.escape(start)}[\s\S]*?{re.escape(end)}\n?"
        )
        match = pattern.search(controlled)
        if match is None:
            errors.append(f"AGENTS.md: malformed marker block {marker}")
            continue

        project_chars += len(match.group(0))
        controlled = controlled[: match.start()] + controlled[match.end() :]

    return controlled, project_chars, errors


def _read_surface(root: Path, rel: str) -> dict[str, Any]:
    """Прочитать один bootstrap file и разделить core/project contribution."""
    path = root / rel
    if not path.is_file():
        return {
            "path": rel,
            "error": f"missing always-on context file: {rel}",
            "controlledChars": 0,
            "projectChars": 0,
            "observedChars": 0,
        }

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "path": rel,
            "error": f"cannot read {rel}: {exc}",
            "controlledChars": 0,
            "projectChars": 0,
            "observedChars": 0,
        }

    controlled_text = text
    project_chars = 0
    errors: list[str] = []
    if rel == "AGENTS.md":
        controlled_text, project_chars, errors = _strip_project_blocks(text)

    result: dict[str, Any] = {
        "path": rel,
        "controlledChars": len(controlled_text),
        "projectChars": project_chars,
        "observedChars": len(text),
    }
    if errors:
        result["error"] = "; ".join(errors)
    return result


def evaluate_context_budget(
    root: Path,
    *,
    budgets: dict[str, dict[str, Any]] | None = None,
    phase_handoffs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Вернуть machine-readable budget result без mutation."""
    selected = budgets or DEFAULT_BUDGETS
    files = sorted(
        {
            str(rel)
            for spec in selected.values()
            for rel in spec.get("files", ())
        }
    )
    surfaces = {rel: _read_surface(root, rel) for rel in files}
    errors = [
        str(surface["error"])
        for surface in surfaces.values()
        if surface.get("error")
    ]

    runtimes: dict[str, Any] = {}
    for runtime, spec in selected.items():
        runtime_files = tuple(str(rel) for rel in spec.get("files", ()))
        max_chars = spec.get("max_chars")
        if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars <= 0:
            errors.append(f"{runtime}: max_chars must be a positive integer")
            continue

        controlled_chars = sum(
            int(surfaces[rel]["controlledChars"])
            for rel in runtime_files
            if rel in surfaces
        )
        project_chars = sum(
            int(surfaces[rel]["projectChars"])
            for rel in runtime_files
            if rel in surfaces
        )
        observed_chars = sum(
            int(surfaces[rel]["observedChars"])
            for rel in runtime_files
            if rel in surfaces
        )
        within = controlled_chars <= max_chars
        if not within:
            errors.append(
                f"{runtime}: controlled always-on context is "
                f"{controlled_chars} chars, budget is {max_chars}"
            )
        runtimes[runtime] = {
            "files": list(runtime_files),
            "controlledChars": controlled_chars,
            "projectChars": project_chars,
            "observedChars": observed_chars,
            "maxChars": max_chars,
            "remainingChars": max_chars - controlled_chars,
            "withinBudget": within,
        }

    phase_context = None
    if (root / ".agents/skills").is_dir():
        phase_context = evaluate_phase_context(root, handoffs=phase_handoffs)
        errors.extend(phase_context["errors"])

    return {
        "schemaVersion": SCHEMA_VERSION,
        "status": "PASS" if not errors else "FAIL",
        "unit": "unicode-characters",
        "runtimes": runtimes,
        "files": surfaces,
        "phaseContext": phase_context,
        "errors": errors,
    }


def _json_chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _reference_write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _reference_git(root: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", *args], cwd=root, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if proc.returncode:
        raise ValueError(f"reference fixture git {' '.join(args)} failed: {proc.stderr}")


def _create_reference_fixture(source_root: Path, root: Path) -> None:
    from self_test_fixture import copy_effective_harness_checkout, isolate_project_artifacts

    copy_effective_harness_checkout(source_root, root, protocol_only=True)
    isolate_project_artifacts(root)
    _reference_write(root, "docs/requirements/REQ-001-api.md", """---
schema: 1
id: REQ-001
priority: medium
source: context_budget_fixture
steps:
  - STEP-001
adrs:
  - ADR-001
---

# REQ-001 — Reference API

## Requirement

API возвращает детерминированный ответ.

## Rationale

Эталонная связанная fixture для измерения phase context.

## Acceptance

- Ответ API подтверждён командой Verification.
""")
    _reference_write(root, "docs/adr/ADR-001-boundary.md", """---
schema: 1
id: ADR-001
status: accepted
date: 2026-12-31
deciders: []
supersedes: []
superseded_by: []
requirements:
  - REQ-001
steps:
  - STEP-001
---

# ADR-001 — Reference boundary

## Context

Нужна небольшая связанная fixture.

## Problem

Нужно измерить реальный resolver и dispatcher envelope.

## Decision

Использовать один связанный STEP/REQ/ADR.

## Alternatives considered

### Вариант A

Handcrafted envelope не используется.

## Consequences

Budget измеряет фактический phase handoff.

## Security implications

Новых security boundaries нет.

## Data / migration implications

Миграций нет.

## Compatibility / operational implications

Публичный контракт не меняется.
""")
    _reference_write(root, "docs/architecture.md", """# Architecture

## API

Reference API boundary.
""")
    _reference_write(root, "planning/tasks/STEP-001.md", """---
schema: 1
id: STEP-001
status: planned
type: implementation
priority: medium
phase: reference
depends_on: []
requirements:
  - REQ-001
adrs:
  - ADR-001
architecture_refs:
  - docs/architecture.md#api
risk_flags:
  - none
plan:
  status: not_planned
  revision: 0
  context_basis: null
  content_hash: null
  reviewed_report: null
  planned_at: null
---

# STEP-001 — Reference context

## Goal

Измерить фактический phase handoff.

## Context

Связанные STEP, REQ, ADR и architecture section.

## Scope

- Reference API.

## Mutation policy

### Allowed

- src/**

### Conditional

- none.

### Forbidden

- unrelated.

## Out of scope

- Unrelated changes.

## Acceptance criteria

- Reference API возвращает детерминированный ответ.

## Verification

- command: `python3 -c "print(1)"`

## Deliverables

- Reference API.

## Implementation plan

Требуется PLAN.

## Evidence

—

## Blocker / Failure reason

—
""")
    _reference_git(root, "init", "-q", "-b", "main")
    _reference_git(root, "config", "user.email", "context-budget@example.invalid")
    _reference_git(root, "config", "user.name", "Context Budget Fixture")
    _reference_git(root, "add", ".")
    _reference_git(root, "commit", "-qm", "reference fixture")


def reference_phase_handoffs(source_root: Path) -> dict[str, dict[str, Any]]:
    """Получить эталонные envelope через настоящий dispatcher и resolver."""
    from command_dispatch import complete_dispatch, start_dispatch
    from semantic_artifacts import write_plan_draft, write_planning_review

    with tempfile.TemporaryDirectory(prefix="harness-context-reference-") as tmp:
        root = Path(tmp)
        _create_reference_fixture(source_root.resolve(), root)
        result: dict[str, dict[str, Any]] = {}
        for phase in PHASE_SKILLS:
            command = f"STEP {phase.upper()} STEP-001"
            handoff = start_dispatch(root, command)
            if handoff.get("status") != "SEMANTIC":
                raise ValueError(f"reference dispatch {command} failed: {handoff}")
            result[phase] = handoff
            if phase == "plan":
                write_plan_draft(root, "STEP-001", {
                    "implementationPlan": [{
                        "title": "Реализовать reference API",
                        "actions": ["Сохранить детерминированный ответ."],
                    }],
                    "verification": [
                        {"kind": "command", "value": 'python3 -c "print(1)"'},
                    ],
                    "mutationPaths": ["src"],
                })
                reviewed = write_planning_review(root, "STEP-001", {
                    "verdict": "pass", "findings": [],
                    "rationale": "Reference contract и Verification согласованы.",
                })
                if reviewed.get("status") != "PASS":
                    raise ValueError(f"reference planning review failed: {reviewed}")
                completion = "SUCCESS"
            elif phase == "implement":
                _reference_write(root, "src/api.ts", "export const answer = 1;\n")
                task_path = root / "planning/tasks/STEP-001.md"
                task_text = task_path.read_text(encoding="utf-8")
                task_path.write_text(
                    task_text.replace("status: planned", "status: in_progress", 1),
                    encoding="utf-8", newline="\n",
                )
                completion = "SUCCESS"
            else:
                completion = "BLOCKED"
            completed = complete_dispatch(
                root, command, command, completion,
                execution_id=str(handoff["executionId"]),
            )
            expected = "DONE" if completion == "SUCCESS" else "BLOCKED"
            if completed.get("status") != expected:
                raise ValueError(f"reference completion {command} failed: {completed}")
        return result


def evaluate_phase_context(
    root: Path, *, handoffs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Проверить skill + типичный handoff отдельно для каждой semantic роли."""
    selected = handoffs or reference_phase_handoffs(root)
    errors: list[str] = []
    skills: dict[str, Any] = {}
    for path in sorted((root / ".agents/skills").glob("*/SKILL.md")):
        rel = path.relative_to(root).as_posix()
        try:
            chars = len(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError) as exc:
            errors.append(f"cannot read phase skill {rel}: {exc}")
            continue
        maximum = SKILL_CEILINGS.get(rel, SKILL_CEILINGS["default"])
        within = chars <= maximum
        skills[rel] = {"chars": chars, "maxChars": maximum, "withinBudget": within}
        if not within:
            errors.append(f"phase skill {rel} is {chars} chars, budget is {maximum}")
    phases: dict[str, Any] = {}
    for phase, skill in PHASE_SKILLS.items():
        handoff = selected.get(phase)
        if not isinstance(handoff, dict):
            errors.append(f"{phase}: reference handoff is missing")
            continue
        skill_chars = int(skills.get(skill, {}).get("chars", 0))
        handoff_chars = _json_chars(handoff)
        contract = handoff.get("context", {}).get("contextContract", {})
        metrics = contract.get("metrics", {}) if isinstance(contract, dict) else {}
        required = contract.get("required", []) if isinstance(contract, dict) else []
        manifest_chars = int(metrics.get("manifestChars", _json_chars(contract)))
        artifact_count = int(metrics.get("artifactCount", len(required)))
        section_count = int(metrics.get("sectionCount", sum(len(item.get("sections", [])) for item in required)))
        total = skill_chars + handoff_chars
        ceilings = PHASE_CEILINGS[phase]
        within = (
            skill_chars <= SKILL_CEILINGS[skill]
            and handoff_chars <= ceilings["handoff"]
            and total <= ceilings["total"]
        )
        phases[phase] = {
            "skillPath": skill,
            "skillChars": skill_chars,
            "handoffChars": handoff_chars,
            "maxHandoffChars": ceilings["handoff"],
            "totalChars": total,
            "maxTotalChars": ceilings["total"],
            "contextContract": {
                "manifestChars": manifest_chars,
                "artifactCount": artifact_count,
                "sectionCount": section_count,
            },
            "withinBudget": within,
        }
        if handoff_chars > ceilings["handoff"]:
            errors.append(f"{phase}: handoff is {handoff_chars} chars, budget is {ceilings['handoff']}")
        if total > ceilings["total"]:
            errors.append(f"{phase}: skill + handoff is {total} chars, budget is {ceilings['total']}")
    return {
        "status": "PASS" if not errors else "FAIL",
        "unit": "unicode-characters",
        "referenceFixture": "linked-step-req-adr-v1",
        "skills": skills,
        "phases": phases,
        "errors": errors,
    }


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Check always-on Harness context against deterministic char budgets."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Repository root; defaults to the repository containing this tool.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON.",
    )
    args = parser.parse_args()
    result = evaluate_context_budget((args.root or repo_root()).resolve())

    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"CONTEXT BUDGET: {result['status']}")
        for runtime, item in result["runtimes"].items():
            print(
                f"  {runtime}: {item['controlledChars']}/{item['maxChars']} "
                f"controlled chars; project={item['projectChars']}"
            )
        for error in result["errors"]:
            print(f"  - {error}")

    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
