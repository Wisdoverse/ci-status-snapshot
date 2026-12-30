#!/usr/bin/env python3
"""Verify cross-runtime plugin manifests and skill packaging invariants."""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_DIR = REPO_ROOT / "skills" / "ci-status-snapshot"
MAX_SKILL_BYTES = 24_000
MAX_DESCRIPTION_CHARS = 1024
REQUIRED_SCRIPTS = (
    "ci_status_snapshot.py",
    "ci_state_watch.py",
    "ci_merge_delegate.py",
)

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
HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)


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

    codex_skills = codex.get("skills")
    assert isinstance(codex_skills, str) and codex_skills.strip(), f"codex skills path missing: {codex_skills!r}"
    assert (REPO_ROOT / codex_skills).resolve().is_dir(), f"codex skills dir missing: {codex_skills!r}"

    plugins = marketplace.get("plugins")
    assert isinstance(plugins, list), "marketplace.json plugins must be a list"
    entry = next((item for item in plugins if isinstance(item, dict) and item.get("name") == "ci-status-snapshot"), None)
    assert entry is not None, "marketplace.json missing ci-status-snapshot entry"
    source = entry.get("source")
    assert isinstance(source, str) and source.strip(), f"marketplace source missing: {source!r}"
    assert (REPO_ROOT / source).resolve().is_dir(), f"marketplace source dir missing: {source!r}"


def test_antigravity_manifest_schema() -> None:
    agy = load_json(REPO_ROOT / ".antigravity-plugin" / "plugin.json")
    assert agy.get("$schema") == AGY_SCHEMA_URL
    unknown = set(agy.keys()) - AGY_ALLOWED_KEYS
    assert not unknown, f"unknown top-level keys in .antigravity-plugin/plugin.json: {sorted(unknown)}"
    assert isinstance(agy.get("name"), str) and KEBAB_RE.fullmatch(agy["name"]), agy.get("name")

    display = agy.get("displayName")
    assert isinstance(display, str) and display.strip(), "displayName must be a non-empty string"
    assert not display.strip().lower().startswith(FORBIDDEN_DISPLAY_PREFIXES), display

    for field in ("description", "version", "homepage", "repository", "license"):
        value = agy.get(field)
        assert isinstance(value, str) and value.strip(), f"{field} must be a non-empty string: {value!r}"

    author = agy.get("author")
    assert isinstance(author, dict), f"author must be an object: {author!r}"
    assert isinstance(author.get("name"), str) and author["name"].strip(), f"author.name invalid: {author!r}"
    if "url" in author:
        assert isinstance(author["url"], str) and author["url"].strip(), f"author.url invalid: {author!r}"

    if "disabled" in agy:
        assert isinstance(agy["disabled"], bool), f"disabled must be boolean: {agy['disabled']!r}"

    if "keywords" in agy:
        keywords = agy["keywords"]
        assert isinstance(keywords, list) and keywords and all(
            isinstance(kw, str) and kw.strip() for kw in keywords
        ), f"keywords must be a non-empty list of strings: {keywords!r}"

    if "skills" in agy:
        skills_val = agy["skills"]
        paths = [skills_val] if isinstance(skills_val, str) else skills_val
        assert isinstance(paths, list) and paths and all(
            isinstance(p, str) and (REPO_ROOT / p).resolve().exists() for p in paths
        ), f"invalid skills field: {skills_val!r}"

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
    description = fields.get("description", "")
    assert 1 <= len(description) <= MAX_DESCRIPTION_CHARS, (
        f"frontmatter description length {len(description)} must be in 1..{MAX_DESCRIPTION_CHARS}"
    )


def heading_anchors(doc: Path) -> set[str]:
    text = FENCE_RE.sub("", doc.read_text(encoding="utf-8"))
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    for raw_heading in HEADING_RE.findall(text):
        cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", raw_heading)
        cleaned = cleaned.replace("`", "").strip().lower()
        slug = re.sub(r"[^\w\s-]", "", cleaned).replace(" ", "-")
        if not slug:
            continue
        seen = counts.get(slug, 0)
        anchors.add(slug if seen == 0 else f"{slug}-{seen}")
        counts[slug] = seen + 1
    return anchors


def test_relative_markdown_links_resolve() -> None:
    docs = [REPO_ROOT / "README.md", SKILL_DIR / "SKILL.md", *sorted((SKILL_DIR / "references").glob("*.md"))]
    anchor_cache: dict[Path, set[str]] = {}
    for doc in docs:
        text = FENCE_RE.sub("", doc.read_text(encoding="utf-8"))
        for target in LINK_RE.findall(text):
            if "://" in target or target.startswith(("mailto:", "customization:", "antigravity:")):
                continue
            rel, _, fragment = target.partition("#")
            resolved = doc.resolve() if not rel else (doc.parent / rel).resolve()
            assert resolved.is_file(), f"broken relative link {target!r} in {doc}"
            if fragment:
                anchors = anchor_cache.setdefault(resolved, heading_anchors(resolved))
                assert fragment in anchors, f"broken anchor #{fragment} in {target!r} from {doc} (have {sorted(anchors)})"


def test_python_scripts_compile() -> None:
    scripts_dir = SKILL_DIR / "scripts"
    for name in REQUIRED_SCRIPTS:
        assert (scripts_dir / name).is_file(), f"missing required script: {scripts_dir / name}"
    scripts = sorted(scripts_dir.glob("*.py"))
    assert scripts, f"no python scripts found in {scripts_dir}"
    allowed_modules = sys.stdlib_module_names | {script.stem for script in scripts}
    for script in scripts:
        source = script.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(script), feature_version=(3, 11))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    assert top in allowed_modules, f"non-stdlib import {alias.name!r} in {script.name}"
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".", 1)[0]
                assert top in allowed_modules, f"non-stdlib import {node.module!r} in {script.name}"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
    print("plugin manifest and skill checks passed")
