#!/usr/bin/env python3
"""Verify cross-runtime plugin manifests and skill packaging invariants."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_DIR = REPO_ROOT / "skills" / "ci-status-snapshot"
MAX_SKILL_BYTES = 24_000

AGY_SCHEMA_URL = "https://antigravity.google/schemas/v1/plugin.json"
AGY_ALLOWED_KEYS = {
    "$schema",
    "name",
    "displayName",
    "description",
    "version",
    "disabled",
    "logo",
    "suggestedPrompts",
    "skills",
    "author",
    "homepage",
    "repository",
    "license",
    "keywords",
    "extensions",
}
FORBIDDEN_DISPLAY_PREFIXES = ("antigravity", "gemini", "claude", "cursor")
KEBAB_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")


def load_json(path: Path) -> dict[str, Any]:
    assert path.is_file(), f"missing manifest: {path}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"expected JSON object in {path}"
    return data


def parse_frontmatter(markdown: str) -> dict[str, str]:
    lines = markdown.splitlines()
    assert len(lines) >= 3 and lines[0].strip() == "---", "missing YAML frontmatter opening"
    end = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end = idx
            break
    assert end is not None, "missing YAML frontmatter closing"

    fields: dict[str, str] = {}
    current_key: str | None = None
    for line in lines[1:end]:
        if current_key is not None and (line.startswith(" ") or line.startswith("\t")):
            extra = line.strip()
            if extra:
                fields[current_key] = f"{fields[current_key]} {extra}".strip()
            continue
        match = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not match:
            current_key = None
            continue
        key, value = match.group(1), match.group(2).strip()
        if value in {">", ">-", "|", "|-"}:
            fields[key] = ""
            current_key = key
        else:
            fields[key] = value.strip("\"'")
            current_key = key
    return fields


def test_plugin_manifests_stay_in_sync() -> None:
    claude = load_json(REPO_ROOT / ".claude-plugin" / "plugin.json")
    codex = load_json(REPO_ROOT / ".codex-plugin" / "plugin.json")
    agy = load_json(REPO_ROOT / ".antigravity-plugin" / "plugin.json")
    marketplace = load_json(REPO_ROOT / ".claude-plugin" / "marketplace.json")

    for field in ("name", "version", "license", "homepage", "repository", "author"):
        assert claude.get(field) == codex.get(field) == agy.get(field), (
            f"manifest mismatch for {field!r}: claude={claude.get(field)!r}, "
            f"codex={codex.get(field)!r}, antigravity={agy.get(field)!r}"
        )
    assert agy["name"] == "ci-status-snapshot"
    plugins = marketplace.get("plugins")
    assert isinstance(plugins, list) and any(
        isinstance(item, dict) and item.get("name") == "ci-status-snapshot" for item in plugins
    ), "marketplace.json missing ci-status-snapshot entry"


def test_antigravity_manifest_schema() -> None:
    agy = load_json(REPO_ROOT / ".antigravity-plugin" / "plugin.json")
    assert agy.get("$schema") == AGY_SCHEMA_URL
    unknown = set(agy.keys()) - AGY_ALLOWED_KEYS
    assert not unknown, f"unknown top-level keys in .antigravity-plugin/plugin.json: {sorted(unknown)}"
    assert isinstance(agy.get("name"), str) and KEBAB_RE.fullmatch(agy["name"]), agy.get("name")

    display = agy.get("displayName")
    assert isinstance(display, str) and display.strip(), "displayName must be a non-empty string"
    assert not display.strip().lower().startswith(FORBIDDEN_DISPLAY_PREFIXES), display

    prompts = agy.get("suggestedPrompts")
    assert isinstance(prompts, list) and 1 <= len(prompts) <= 3, prompts
    assert all(isinstance(p, str) and p.strip() for p in prompts), prompts

    if "logo" in agy:
        logo = agy["logo"]
        assert isinstance(logo, str) and (REPO_ROOT / logo).is_file(), f"missing logo asset: {logo}"


def test_skill_frontmatter_and_size() -> None:
    skill_md = SKILL_DIR / "SKILL.md"
    assert skill_md.is_file(), f"missing skill file: {skill_md}"
    raw_bytes = skill_md.read_bytes()
    assert len(raw_bytes) < MAX_SKILL_BYTES, f"SKILL.md is {len(raw_bytes)} bytes (>= {MAX_SKILL_BYTES})"

    fields = parse_frontmatter(raw_bytes.decode("utf-8"))
    assert fields.get("name") == SKILL_DIR.name, f"frontmatter name mismatch: {fields.get('name')!r}"
    assert fields.get("description"), "frontmatter description must be non-empty"


def test_relative_markdown_links_resolve() -> None:
    docs = [REPO_ROOT / "README.md", SKILL_DIR / "SKILL.md", *sorted((SKILL_DIR / "references").glob("*.md"))]
    for doc in docs:
        text = FENCE_RE.sub("", doc.read_text(encoding="utf-8"))
        for target in LINK_RE.findall(text):
            if target.startswith("#") or "://" in target or target.startswith(("mailto:", "customization:", "antigravity:")):
                continue
            rel = target.split("#", 1)[0]
            if not rel:
                continue
            resolved = (doc.parent / rel).resolve()
            assert resolved.is_file(), f"broken relative link {target!r} in {doc}"


def test_python_scripts_compile() -> None:
    scripts = sorted((SKILL_DIR / "scripts").glob("*.py"))
    assert scripts, f"no python scripts found in {SKILL_DIR / 'scripts'}"
    for script in scripts:
        ast.parse(script.read_text(encoding="utf-8"), filename=str(script))


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
    print("plugin manifest and skill checks passed")
