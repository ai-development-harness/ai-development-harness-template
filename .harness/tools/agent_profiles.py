#!/usr/bin/env python3
"""Генератор и parity-gate runtime agent profiles.

Единственный source of truth для model/effort/permission/sandbox находится в
``.harness/agent-profiles.toml``. Семантические instructions остаются в body
Claude role files; генератор переносит их в Codex developer_instructions и не
создаёт вторую независимую копию, которую можно редактировать отдельно.

Exit codes: 0 — PASS/запись завершена, 1 — schema error или drift, 2 — ошибка
чтения/записи. Все выходы формируются в памяти до записи и используют UTF-8/LF.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import tomllib

from document_contract import render_document

SOURCE = Path(".harness/agent-profiles.toml")
POLICY = Path(".harness/harness-policy.toml")
DOC = Path(".harness/docs/AGENT_CONFIGURATION.md")
START = "<!-- AGENT-PROFILES:START -->"
END = "<!-- AGENT-PROFILES:END -->"
FIELDS = {
    "description",
    "model_claude",
    "effort_claude",
    "permission_claude",
    "model_codex",
    "effort_codex",
    "sandbox_codex",
    "model_verbosity",
}
EFFORTS = {"low", "medium", "high", "xhigh", "max"}
PERMISSIONS = {"default", "manual", "acceptEdits", "auto", "dontAsk", "bypassPermissions", "plan"}
SANDBOXES = {"read-only", "workspace-write"}
VERBOSITIES = {"low", "medium", "high"}


class ProfileError(Exception):
    """Детерминированная ошибка source schema или canonical role body."""


def _toml(path: Path) -> dict:
    with path.open("rb") as stream:
        return tomllib.load(stream)


def _quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def load_profiles(root: Path) -> tuple[list[str], dict[str, dict[str, str]]]:
    source = _toml(root / SOURCE)
    policy = _toml(root / POLICY)
    errors: list[str] = []
    if set(source) != {"schema_version", "roles"}:
        errors.append("agent-profiles top-level keys must be schema_version and roles")
    if source.get("schema_version") != 1:
        errors.append("agent-profiles schema_version must be 1")
    expected = policy.get("required_agents")
    if not isinstance(expected, list) or not all(isinstance(role, str) and role for role in expected):
        raise ProfileError("harness-policy required_agents must be a non-empty string array")
    roles = source.get("roles")
    if not isinstance(roles, dict):
        raise ProfileError("agent-profiles roles must be a table")
    for role in sorted(set(roles) - set(expected)):
        errors.append(f"unknown agent role: {role}")
    for role in expected:
        if role not in roles:
            errors.append(f"missing agent role: {role}")
    for role in expected:
        profile = roles.get(role)
        if not isinstance(profile, dict):
            errors.append(f"agent role must be an inline table: {role}")
            continue
        if set(profile) != FIELDS:
            errors.append(
                f"agent role fields mismatch: {role}: expected {sorted(FIELDS)}, got {sorted(profile)}"
            )
            continue
        for field in sorted(FIELDS):
            value = profile.get(field)
            if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
                errors.append(f"agent role {role}.{field} must be a non-empty single-line string")
        for field in ("effort_claude", "effort_codex"):
            if profile.get(field) not in EFFORTS:
                errors.append(f"agent role {role}.{field} has unknown effort: {profile.get(field)}")
        if profile.get("permission_claude") not in PERMISSIONS:
            errors.append(f"agent role {role}.permission_claude has unknown permission: {profile.get('permission_claude')}")
        if profile.get("sandbox_codex") not in SANDBOXES:
            errors.append(f"agent role {role}.sandbox_codex has unknown sandbox: {profile.get('sandbox_codex')}")
        if profile.get("model_verbosity") not in VERBOSITIES:
            errors.append(f"agent role {role}.model_verbosity has unknown verbosity: {profile.get('model_verbosity')}")
    if errors:
        raise ProfileError("\n".join(errors))
    return expected, roles


def _claude_body(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    match = re.match(r"\A---\n.*?\n---\n", text, re.DOTALL)
    if match is None:
        raise ProfileError(f"invalid Claude agent frontmatter: {path}")
    body = text[match.end():].strip()
    if not body:
        raise ProfileError(f"Claude agent instructions are empty: {path}")
    return body + "\n"


def _render_claude(slug: str, profile: dict[str, str], body: str) -> str:
    return render_document(
        {
            "name": slug,
            "description": profile["description"],
            "model": profile["model_claude"],
            "effort": profile["effort_claude"],
            "permissionMode": profile["permission_claude"],
        },
        body,
    )


def _render_codex(slug: str, profile: dict[str, str], body: str) -> str:
    instructions = body.replace("\\", "\\\\").replace('"""', r'\"\"\"')
    return f'''# Этот файл сгенерирован из .harness/agent-profiles.toml и body .claude/agents/{slug}.md.
# Ручные изменения будут отклонены agent_profiles.py --check.

# Модель роли; источник — agent-profiles.toml -> model_codex.
# Пример: актуальный model ID задан в .harness/agent-profiles.toml.
model = {_quote(profile['model_codex'])}

# Reasoning effort роли; источник — agent-profiles.toml -> effort_codex.
# Пример: "low", "medium", "high", "xhigh" или "max".
model_reasoning_effort = {_quote(profile['effort_codex'])}

# Доступ роли к файловой системе; источник — agent-profiles.toml -> sandbox_codex.
# Пример: "read-only" или "workspace-write".
sandbox_mode = {_quote(profile['sandbox_codex'])}

# Объём текстового ответа роли; источник — agent-profiles.toml -> model_verbosity.
# Пример: "low", "medium" или "high".
model_verbosity = {_quote(profile['model_verbosity'])}

# Canonical instructions роли; редактируются только в body .claude/agents/{slug}.md.
# Пример: генератор переносит тот же текст без независимой Codex-копии.
developer_instructions = """
{instructions}"""
'''


def _render_doc(text: str, roles: list[str], profiles: dict[str, dict[str, str]]) -> str:
    if text.count(START) != 1 or text.count(END) != 1:
        raise ProfileError(f"generated agent-profiles markers must occur exactly once in {DOC}")
    start = text.index(START) + len(START)
    end = text.index(END)
    if end < start:
        raise ProfileError(f"generated agent-profiles markers are reversed in {DOC}")
    lines = [
        "",
        "### Codex",
        "",
        "| Роль | Модель | Effort | Sandbox | Verbosity |",
        "|---|---|---|---|---|",
    ]
    for role in roles:
        profile = profiles[role]
        slug = role.replace("_", "-")
        lines.append(
            f"| {slug} | {profile['model_codex']} | {profile['effort_codex']} | "
            f"{profile['sandbox_codex']} | {profile['model_verbosity']} |"
        )
    lines.extend([
        "",
        "### Claude Code",
        "",
        "| Роль | Модель | Effort | Permission |",
        "|---|---|---|---|",
    ])
    for role in roles:
        profile = profiles[role]
        slug = role.replace("_", "-")
        lines.append(
            f"| {slug} | {profile['model_claude']} | {profile['effort_claude']} | {profile['permission_claude']} |"
        )
    lines.append("")
    return text[:start] + "\n".join(lines) + text[end:]


def render_outputs(root: Path) -> dict[Path, str]:
    roles, profiles = load_profiles(root)
    outputs: dict[Path, str] = {}
    for role in roles:
        slug = role.replace("_", "-")
        claude = Path(".claude/agents") / f"{slug}.md"
        body = _claude_body(root / claude)
        outputs[claude] = _render_claude(slug, profiles[role], body)
        outputs[Path(".codex/agents") / f"{slug}.toml"] = _render_codex(slug, profiles[role], body)
    outputs[DOC] = _render_doc((root / DOC).read_text(encoding="utf-8"), roles, profiles)
    return outputs


def _drift(root: Path, outputs: dict[Path, str]) -> list[str]:
    errors: list[str] = []
    for relative, expected in sorted(outputs.items(), key=lambda item: str(item[0])):
        path = root / relative
        if not path.is_file():
            errors.append(f"generated agent profile missing: {relative}")
            continue
        try:
            actual = path.read_bytes().decode("utf-8").replace("\r\n", "\n")
        except (OSError, UnicodeError) as exc:
            errors.append(f"generated agent profile unreadable: {relative}: {exc}")
            continue
        if actual != expected:
            errors.append(f"generated agent profile drift: {relative}")
    return errors


def agent_profile_drift_errors(root: Path) -> list[str]:
    """Вернуть schema/parity errors для общего validate.py без subprocess."""
    try:
        return _drift(root, render_outputs(root))
    except (ProfileError, tomllib.TOMLDecodeError, UnicodeError, OSError) as exc:
        return [f"agent profiles validation failed: {exc}"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--check", action="store_true", help="только проверить drift, ничего не записывать")
    args = parser.parse_args()
    root = args.root.resolve()
    try:
        outputs = render_outputs(root)
    except (ProfileError, tomllib.TOMLDecodeError, UnicodeError) as exc:
        print(f"AGENT PROFILES: FAIL\n{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"AGENT PROFILES: BLOCKED\n{exc}", file=sys.stderr)
        return 2
    if args.check:
        errors = _drift(root, outputs)
        if errors:
            print("AGENT PROFILES: FAIL\n" + "\n".join(errors), file=sys.stderr)
            return 1
        print(f"AGENT PROFILES: PASS ({len(outputs)} generated files)")
        return 0
    changed: list[str] = []
    try:
        for relative, content in sorted(outputs.items(), key=lambda item: str(item[0])):
            path = root / relative
            payload = content.encode("utf-8")
            if not path.is_file() or path.read_bytes() != payload:
                path.write_bytes(payload)
                changed.append(str(relative))
    except OSError as exc:
        print(f"AGENT PROFILES: BLOCKED\n{exc}", file=sys.stderr)
        return 2
    print("AGENT PROFILES: PASS" + (" (already current)" if not changed else "\n" + "\n".join(changed)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
