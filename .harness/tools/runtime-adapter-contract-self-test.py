#!/usr/bin/env python3
"""Synthetic tests provider-neutral Runtime Adapter Contract."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / ".harness/tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from runtime_adapter_contract import (
    RuntimeContractError,
    capability_snapshot,
    load_contract,
    normalize_event,
    require_capability,
    plan_session_entry,
    validate_contract,
)
from document_contract import split_frontmatter

PROFILE_GENERATOR = TOOLS / "agent_profiles.py"
PROFILE_SOURCE = ROOT / ".harness/agent-profiles.toml"
GENERATED_PATHS = (
    Path(".harness/docs/AGENT_CONFIGURATION.md"),
    *(Path(".codex/agents") / f"{role}.toml" for role in (
        "initializer", "architect", "planner", "implementer", "reviewer",
        "security-reviewer", "test-reviewer", "docs", "mechanic",
        "skill-curator", "git-operator", "harness-updater",
    )),
    *(Path(".claude/agents") / f"{role}.md" for role in (
        "initializer", "architect", "planner", "implementer", "reviewer",
        "security-reviewer", "test-reviewer", "docs", "mechanic",
        "skill-curator", "git-operator", "harness-updater",
    )),
)


def run_profile_generator(root: Path, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    args = [sys.executable, str(PROFILE_GENERATOR), "--root", str(root)]
    if check:
        args.append("--check")
    return subprocess.run(args, text=True, capture_output=True)


def make_profile_fixture(tmp: str) -> Path:
    root = Path(tmp)
    (root / ".harness/tools").mkdir(parents=True)
    (root / ".harness/docs").mkdir(parents=True)
    shutil.copy2(ROOT / ".harness/harness-policy.toml", root / ".harness/harness-policy.toml")
    shutil.copy2(PROFILE_SOURCE, root / ".harness/agent-profiles.toml")
    shutil.copy2(ROOT / ".harness/docs/AGENT_CONFIGURATION.md", root / ".harness/docs/AGENT_CONFIGURATION.md")
    shutil.copytree(ROOT / ".codex/agents", root / ".codex/agents")
    shutil.copytree(ROOT / ".claude/agents", root / ".claude/agents")
    return root


def assert_profile_drift(relative: str, old: str, new: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = make_profile_fixture(tmp)
        target = root / relative
        before = target.read_bytes()
        assert old in before.decode("utf-8"), relative
        target.write_bytes(before.replace(old.encode("utf-8"), new.encode("utf-8"), 1))
        mutated = target.read_bytes()
        result = run_profile_generator(root)
        assert result.returncode != 0, (relative, result.stdout, result.stderr)
        assert target.read_bytes() == mutated, f"--check changed {relative}"


def set_profile_value(root: Path, role: str, field: str, value: str) -> None:
    path = root / ".harness/agent-profiles.toml"
    lines = path.read_text(encoding="utf-8").splitlines()
    prefix = role + " = {"
    index = next(i for i, line in enumerate(lines) if line.startswith(prefix))
    pattern = rf'\b{re.escape(field)} = "(?:\\.|[^"\\])*"'
    replacement = field + " = " + json.dumps(value, ensure_ascii=False)
    updated, count = re.subn(pattern, lambda _match: replacement, lines[index], count=1)
    assert count == 1, (role, field)
    lines[index] = updated
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")


def test_agent_profiles() -> None:
    assert PROFILE_GENERATOR.is_file(), "agent profiles generator is missing"
    assert PROFILE_SOURCE.is_file(), "agent profiles source is missing"
    baseline = run_profile_generator(ROOT)
    assert baseline.returncode == 0, (baseline.stdout, baseline.stderr)

    with tempfile.TemporaryDirectory() as tmp:
        root = make_profile_fixture(tmp)
        description = 'Role: review #123 "quoted" \\ path — проверка'
        model = 'custom:model#1"\\ü'
        set_profile_value(root, "planner", "description", description)
        set_profile_value(root, "planner", "model_claude", model)
        generated = run_profile_generator(root, check=False)
        assert generated.returncode == 0, (generated.stdout, generated.stderr)
        frontmatter, _body = split_frontmatter(
            (root / ".claude/agents/planner.md").read_text(encoding="utf-8")
        )
        assert frontmatter["description"] == description, frontmatter
        assert frontmatter["model"] == model, frontmatter
        assert run_profile_generator(root).returncode == 0

    with tempfile.TemporaryDirectory() as tmp:
        root = make_profile_fixture(tmp)
        for relative in GENERATED_PATHS:
            path = root / relative
            payload = path.read_bytes().replace(b"\r\n", b"\n")
            path.write_bytes(payload.replace(b"\n", b"\r\n"))
        before = {path: (root / path).read_bytes() for path in GENERATED_PATHS}
        checkout = run_profile_generator(root)
        assert checkout.returncode == 0, (checkout.stdout, checkout.stderr)
        assert before == {path: (root / path).read_bytes() for path in GENERATED_PATHS}

    with tempfile.TemporaryDirectory() as tmp:
        root = make_profile_fixture(tmp)
        generated = run_profile_generator(root, check=False)
        assert generated.returncode == 0, (generated.stdout, generated.stderr)
        first = {path: (root / path).read_bytes() for path in GENERATED_PATHS}
        repeated = run_profile_generator(root, check=False)
        assert repeated.returncode == 0, (repeated.stdout, repeated.stderr)
        second = {path: (root / path).read_bytes() for path in GENERATED_PATHS}
        assert first == second, "generation is not byte-identical"
        for path, payload in first.items():
            assert b"\r\n" not in payload, f"CRLF generated in {path}"
            payload.decode("utf-8")
        check = run_profile_generator(root)
        assert check.returncode == 0, (check.stdout, check.stderr)

    planner = tomllib.loads(PROFILE_SOURCE.read_text(encoding="utf-8"))["roles"]["planner"]
    effort = planner["effort_codex"]
    other = "medium" if effort != "medium" else "high"
    assert_profile_drift(".codex/agents/planner.toml", f'model = "{planner["model_codex"]}"', 'model = "manual-drift"')
    assert_profile_drift(".codex/agents/planner.toml", f'model_reasoning_effort = "{effort}"', f'model_reasoning_effort = "{other}"')
    assert_profile_drift(".claude/agents/planner.md", f'model: {planner["model_claude"]}', "model: manual-drift")
    assert_profile_drift(".claude/agents/planner.md", "permissionMode: plan", "permissionMode: default")
    assert_profile_drift(".harness/docs/AGENT_CONFIGURATION.md", "| planner |", "| planner drift |")

    # Меняем поле самой роли, чтобы пример в комментарии не перехватил подстановку.
    for field in ("effort_codex", "effort_claude", "permission_claude", "sandbox_codex", "model_verbosity"):
        with tempfile.TemporaryDirectory() as tmp:
            root = make_profile_fixture(tmp)
            set_profile_value(root, "planner", field, "impossible")
            source = root / ".harness/agent-profiles.toml"
            mutated = source.read_bytes()
            result = run_profile_generator(root)
            assert result.returncode == 1 and f"planner.{field} has unknown" in result.stderr, result.stderr
            assert source.read_bytes() == mutated
    assert_profile_drift(".harness/agent-profiles.toml", "planner = {", "missing_planner = {")

    with tempfile.TemporaryDirectory() as tmp:
        root = make_profile_fixture(tmp)
        doc = root / ".harness/docs/AGENT_CONFIGURATION.md"
        original = doc.read_bytes()
        text = original.decode("utf-8")
        text = text.replace("<!-- AGENT-PROFILES:START -->", "<!-- TEMP -->", 1)
        text = text.replace("<!-- AGENT-PROFILES:END -->", "<!-- AGENT-PROFILES:START -->", 1)
        text = text.replace("<!-- TEMP -->", "<!-- AGENT-PROFILES:END -->", 1)
        doc.write_text(text, encoding="utf-8", newline="\n")
        mutated = doc.read_bytes()
        result = run_profile_generator(root)
        assert result.returncode != 0
        assert "Traceback" not in result.stderr, result.stderr
        assert doc.read_bytes() == mutated

    with tempfile.TemporaryDirectory() as tmp:
        root = make_profile_fixture(tmp)
        source = root / ".harness/agent-profiles.toml"
        source.write_text(source.read_text(encoding="utf-8") + '\nunknown = {}\n', encoding="utf-8", newline="\n")
        assert run_profile_generator(root).returncode != 0

    with tempfile.TemporaryDirectory() as tmp:
        root = make_profile_fixture(tmp)
        source = root / ".harness/agent-profiles.toml"
        source.write_text(source.read_text(encoding="utf-8") + '\nplanner = {}\n', encoding="utf-8", newline="\n")
        assert run_profile_generator(root).returncode != 0


def main() -> int:
    contract = load_contract(ROOT)
    assert not validate_contract(contract), validate_contract(contract)

    codex = capability_snapshot(contract, "codex")
    claude = capability_snapshot(contract, "claude")
    assert codex["runtimeId"] == "codex"
    assert claude["runtimeId"] == "claude"
    assert require_capability(codex, "streaming") == "native"
    assert require_capability(claude, "structuredOutput") == "synthesized"

    event = normalize_event(
        {
            "type": "model.message.delta",
            "runtimeId": "codex",
            "sessionId": "session-1",
            "executionId": "execution-1",
            "data": {"text": "hello"},
            "providerMetadata": {"providerEvent": "opaque"},
        }
    )
    assert event["schemaVersion"] == 1
    assert event["type"] == "model.message.delta"
    assert event["providerMetadata"]["providerEvent"] == "opaque"

    broken = deepcopy(contract)
    broken["adapters"]["codex"]["capabilities"].pop("resume")
    errors = validate_contract(broken)
    assert any("capabilities missing: resume" in item for item in errors), errors

    unsupported = deepcopy(codex)
    unsupported["capabilities"]["cancel"] = "unsupported"
    try:
        require_capability(unsupported, "cancel")
    except RuntimeContractError as exc:
        assert "does not support cancel" in str(exc)
    else:
        raise AssertionError("unsupported capability did not fail explicitly")

    try:
        normalize_event({"type": "provider.private.event", "runtimeId": "codex"})
    except RuntimeContractError as exc:
        assert "event type" in str(exc)
    else:
        raise AssertionError("unknown provider event leaked into normalized contract")

    try:
        normalize_event(
            {
                "type": "run.started",
                "runtimeId": "claude",
                "secret": "must-not-exist",
            }
        )
    except RuntimeContractError as exc:
        assert "unsupported keys" in str(exc)
    else:
        raise AssertionError("unknown event field was accepted")

    # Основное правило #286: Claude PLAN → Codex IMPLEMENT не является
    # восстановлением Claude-сессии и не требует никакого handshake.
    claude_to_codex = plan_session_entry(
        contract, "codex",
        entry_kind="new-command",
        previous_runtime_id="claude",
    )
    assert claude_to_codex["action"] == "start", claude_to_codex
    assert claude_to_codex["reasonCode"] == "NEW_CANONICAL_COMMAND", claude_to_codex
    assert "contextSource" not in claude_to_codex

    codex_to_claude = plan_session_entry(
        contract, "claude",
        entry_kind="new-command",
        previous_runtime_id="codex",
    )
    assert codex_to_claude["action"] == "start", codex_to_claude

    # При прерванном IMPLEMENT другой runtime начинает fresh native session,
    # но контекст восстанавливается из authoritative state Harness.
    for source, target in (("claude", "codex"), ("codex", "claude")):
        recovery = plan_session_entry(
            contract, target, entry_kind="recover-command",
            previous_runtime_id=source,
            native_session_handle="other-provider-session",
            native_session_compatible=True,
            canonical_reentry_safe=True,
        )
        assert recovery["action"] == "start", recovery
        assert recovery["contextSource"] == "harness-authoritative-state", recovery
        assert "native_session_handle" not in recovery

    # Сессия того же provider используется, только если сам provider
    # доказал совместимость. Неизвестная/просроченная сессия не блокирует STEP.
    native = plan_session_entry(
        contract, "codex", entry_kind="recover-command",
        previous_runtime_id="codex", native_session_handle="session-1",
        native_session_compatible=True, canonical_reentry_safe=True,
    )
    assert native["action"] == "resume", native
    expired = plan_session_entry(
        contract, "codex", entry_kind="recover-command",
        previous_runtime_id="codex", native_session_handle="session-1",
        native_session_compatible=False, canonical_reentry_safe=True,
    )
    assert expired["action"] == "start", expired
    unknown = plan_session_entry(
        contract, "codex", entry_kind="recover-command",
        previous_runtime_id="codex", native_session_handle="session-1",
        canonical_reentry_safe=True,
    )
    assert unknown["action"] == "start", unknown

    # Необязательный MCP не блокирует workflow, а действительно необходимый
    # capability проверяется только при явном запросе со стороны команды.
    no_mcp = deepcopy(contract)
    no_mcp["adapters"]["claude"]["capabilities"]["toolMcp"] = "unsupported"
    optional = plan_session_entry(no_mcp, "claude", entry_kind="new-command")
    assert optional["action"] == "start", optional
    required = plan_session_entry(
        no_mcp, "claude", entry_kind="new-command",
        required_capabilities=["toolMcp"],
    )
    assert required["action"] == "blocked", required
    assert required["reasonCode"] == "REQUIRED_CAPABILITY_UNAVAILABLE"

    # Unsafe canonical recovery блокируется НЕ из-за смены провайдера.
    unsafe = plan_session_entry(
        contract, "codex", entry_kind="recover-command",
        previous_runtime_id="claude", canonical_reentry_safe=False,
    )
    assert unsafe["action"] == "blocked", unsafe
    assert unsafe["reasonCode"] == "CANONICAL_REENTRY_UNPROVEN"
    unknown_proof = plan_session_entry(
        contract, "codex", entry_kind="recover-command",
        previous_runtime_id="claude",
    )
    assert unknown_proof["action"] == "blocked", unknown_proof

    # Runtime invariants выражены в machine contract, а не только в docs.
    changed = deepcopy(contract)
    changed["invariants"]["crossRuntimeCommands"] = "requires-migration"
    assert any(
        "crossRuntimeCommands" in error for error in validate_contract(changed)
    )

    test_agent_profiles()

    print("RUNTIME ADAPTER CONTRACT SELF-TEST: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
