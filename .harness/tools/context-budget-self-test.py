#!/usr/bin/env python3
"""Synthetic regressions для context_budget.py."""
from __future__ import annotations

from pathlib import Path
import tempfile

import context_budget
from context_budget import evaluate_context_budget


SOURCE_ROOT = Path(__file__).resolve().parents[2]

TEST_BUDGETS = {
    "codex": {"files": ("AGENTS.md",), "max_chars": 32},
    "claude": {"files": ("AGENTS.md", "CLAUDE.md"), "max_chars": 48},
}


def write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_phase_context() -> None:
    assert hasattr(context_budget, "reference_phase_handoffs"), "phase reference handoffs are missing"
    assert hasattr(context_budget, "evaluate_phase_context"), "phase budget evaluator is missing"
    handoffs = context_budget.reference_phase_handoffs(SOURCE_ROOT)
    assert set(handoffs) == {"plan", "implement", "review"}
    for role, handoff in handoffs.items():
        assert handoff["status"] == "SEMANTIC", handoff
        context = handoff["context"]
        assert context["phase"] == role, context
        assert context["step"]["id"] == "STEP-001", context
        assert context["semanticInputs"]["requirements"][0]["id"] == "REQ-001", context
        assert context["semanticInputs"]["adrs"][0]["id"] == "ADR-001", context
        assert context["readPaths"], context
        assert "contextReuse" in context, context
        assert context["deterministic"], context
        contract = context["contextContract"]
        assert contract["metrics"]["manifestChars"] > 0, contract
        assert contract["metrics"]["artifactCount"] == 4, contract
        assert contract["metrics"]["sectionCount"] > 0, contract
    assert handoffs["review"]["fixReview"] == {"mode": "initial"}, handoffs["review"]
    review_deterministic = handoffs["review"]["context"]["deterministic"]
    assert review_deterministic["implementationBaseline"], review_deterministic
    assert review_deterministic["specializedReviewGate"]["baselineStatus"] == "valid", review_deterministic
    assert "fixReview" not in handoffs["plan"], handoffs["plan"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        write(root, "AGENTS.md", "core\n")
        write(root, "CLAUDE.md", "@AGENTS.md\n")
        for phase, slug in (("plan", "plan-step"), ("implement", "implement-step"), ("review", "review-step")):
            write(root, f".agents/skills/{slug}/SKILL.md", phase + " instructions\n")
        phase = context_budget.evaluate_phase_context(root, handoffs=handoffs)
        assert not phase["errors"], phase
        for role, item in phase["phases"].items():
            contract = item["contextContract"]
            assert contract["manifestChars"] > 0
            assert contract["artifactCount"] > 0
            assert contract["sectionCount"] > 0
            assert item["totalChars"] == item["skillChars"] + item["handoffChars"]
            assert item["withinBudget"], item
        combined = evaluate_context_budget(
            root, budgets=TEST_BUDGETS, phase_handoffs=handoffs,
        )
        assert combined["status"] == "PASS", combined
        assert combined["phaseContext"]["phases"]["plan"]["totalChars"] > 0

        # Отдельный role ceiling: plan failure не маскируется успешным review.
        write(root, ".agents/skills/plan-step/SKILL.md", "P" * 12001)
        oversized = context_budget.evaluate_phase_context(root, handoffs=handoffs)
        assert any("plan-step" in error for error in oversized["errors"])
        assert oversized["phases"]["review"]["withinBudget"]

        write(root, ".agents/skills/plan-step/SKILL.md", "plan\n")
        handoffs["plan"]["padding"] = "X" * 20000
        excessive = context_budget.evaluate_phase_context(root, handoffs=handoffs)
        assert excessive["phases"]["plan"]["withinBudget"] is False
        assert excessive["phases"]["review"]["withinBudget"]


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        agents = (
            "core\n"
            "<!-- PROJECT-CONTEXT:START -->\n"
            + ("P" * 500)
            + "\n<!-- PROJECT-CONTEXT:END -->\n"
            "<!-- SKILL-ROUTING:START -->\n"
            "route\n"
            "<!-- SKILL-ROUTING:END -->\n"
        )
        write(root, "AGENTS.md", agents)
        write(root, "CLAUDE.md", "@AGENTS.md\nadapter\n")

        result = evaluate_context_budget(root, budgets=TEST_BUDGETS)
        assert result["status"] == "PASS", result
        assert result["files"]["AGENTS.md"]["projectChars"] > 500
        assert result["runtimes"]["codex"]["controlledChars"] == len("core\n")
        assert result["runtimes"]["codex"]["observedChars"] > 500

        # Project-generated marker content не расходует core Harness budget.
        write(
            root,
            "AGENTS.md",
            agents.replace("P" * 500, "P" * 5000),
        )
        result = evaluate_context_budget(root, budgets=TEST_BUDGETS)
        assert result["status"] == "PASS", result

        # Рост Harness-controlled bootstrap text обязан блокироваться.
        write(root, "AGENTS.md", "X" * 33)
        result = evaluate_context_budget(root, budgets=TEST_BUDGETS)
        assert result["status"] == "FAIL"
        assert any("codex:" in item for item in result["errors"])

        # Malformed marker не должен позволять исключить хвост файла из budget.
        write(
            root,
            "AGENTS.md",
            "core\n<!-- PROJECT-CONTEXT:START -->\nunterminated\n",
        )
        result = evaluate_context_budget(root, budgets=TEST_BUDGETS)
        assert result["status"] == "FAIL"
        assert any("PROJECT-CONTEXT" in item for item in result["errors"])

        # Отсутствующий runtime bootstrap file является deterministic failure.
        write(root, "AGENTS.md", "core\n")
        (root / "CLAUDE.md").unlink()
        result = evaluate_context_budget(root, budgets=TEST_BUDGETS)
        assert result["status"] == "FAIL"
        assert any("CLAUDE.md" in item for item in result["errors"])

    test_phase_context()
    real = evaluate_context_budget(Path(__file__).resolve().parents[2])
    assert real["status"] == "PASS", real

    print("context-budget self-test: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
