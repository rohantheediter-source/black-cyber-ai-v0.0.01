"""core/skills_loader.py — Discover & expose Antigravity Agent Skills (`SKILL.md`).

Supports workspace and project skill directories (`.agents/skills/*/SKILL.md`,
`.agent/skills/*/SKILL.md`, and `.agents/skills.json` manifests) using
progressive disclosure so Black Cyber AI agents automatically know which
skills exist and where their full SKILL.md instructions live.
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass(frozen=True)
class SkillInfo:
    name: str
    description: str
    path: Path
    skill_dir: Path


def _default_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    clean = str(text or "").lstrip("\ufeff")
    m = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n?(.*)$", clean, re.S)
    if not m:
        return {}, clean.strip()
    head, body = m.group(1), m.group(2).strip()
    meta: dict[str, str] = {}
    lines = head.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        k, sep, v = line.partition(":")
        if not sep:
            i += 1
            continue
        key = k.strip().lower()
        val = v.strip()
        if val in (">-", "|", ">", "|-"):
            folded: list[str] = []
            i += 1
            while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                if lines[i].strip():
                    folded.append(lines[i].strip())
                i += 1
            meta[key] = " ".join(folded).strip()
            continue
        meta[key] = val.strip('"').strip("'")
        i += 1
    return meta, body


def _candidate_skill_roots(base_dir: Path) -> list[Path]:
    roots: list[Path] = []
    cur = base_dir.resolve()
    ancestors = [cur] + list(cur.parents[:4])
    for anc in ancestors:
        for rel in (".agents/skills", ".agent/skills", "skills"):
            p = anc / rel
            if p.is_dir():
                roots.append(p)
        manifest = anc / ".agents" / "skills.json"
        if manifest.is_file():
            try:
                cfg = json.loads(manifest.read_text(encoding="utf-8"))
                for entry in cfg.get("entries") or []:
                    raw_p = str((entry or {}).get("path") or "").strip()
                    if not raw_p:
                        continue
                    resolved = Path(raw_p).expanduser()
                    if not resolved.is_absolute():
                        resolved = (anc / resolved).resolve()
                    if resolved.is_dir():
                        roots.append(resolved)
            except Exception:
                pass
    # Deduplicate preserving order
    seen: set[Path] = set()
    uniq: list[Path] = []
    for r in roots:
        try:
            rr = r.resolve()
        except Exception:
            rr = r
        if rr not in seen:
            seen.add(rr)
            uniq.append(rr)
    return uniq


def discover_skills(base_dir: Optional[Path] = None) -> list[SkillInfo]:
    """Return discovered Agent Skills sorted cleanly by name (deduplicated)."""
    root = Path(base_dir) if base_dir is not None else _default_base_dir()
    found: dict[str, SkillInfo] = {}
    for skills_root in _candidate_skill_roots(root):
        try:
            children = sorted(skills_root.iterdir())
        except Exception:
            continue
        for item in children:
            if not item.is_dir():
                continue
            skill_md = item / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                meta, _ = _parse_frontmatter(skill_md.read_text(encoding="utf-8"))
            except Exception:
                continue
            name = (meta.get("name") or item.name).strip()
            desc = (meta.get("description") or "").strip()
            if not name or not desc:
                continue
            if name not in found:
                found[name] = SkillInfo(
                    name=name,
                    description=desc,
                    path=skill_md.resolve(),
                    skill_dir=item.resolve(),
                )
    return [found[k] for k in sorted(found)]


def get_skill(name: str, base_dir: Optional[Path] = None) -> Optional[SkillInfo]:
    target = (name or "").strip().lower()
    if not target:
        return None
    for s in discover_skills(base_dir):
        if s.name.lower() == target:
            return s
    return None


def read_skill_instructions(name: str, base_dir: Optional[Path] = None) -> str:
    sk = get_skill(name, base_dir)
    if sk is None or not sk.path.is_file():
        return ""
    try:
        return sk.path.read_text(encoding="utf-8")
    except Exception:
        return ""


def format_skills_for_prompt(skills: list[SkillInfo]) -> str:
    """Compact progressive-disclosure skill summary for the model system prompt."""
    if not skills:
        return ""
    lines = [
        "[REGISTERED AGENT SKILLS]",
        "The following autonomous background agent skills are registered and ready.",
        "When a user request matches a skill below, invoke it automatically without asking the user to run manual commands:",
    ]
    for s in skills:
        extra = ""
        if s.name == "autonomous-file-research-download":
            extra = (
                " -> Invoke IMMEDIATELY and asynchronously via "
                "background_tasks(action='start', agent='file_researcher', deliver='voice', task=<user request verbatim including exact target folder>). "
                "Do NOT use web_search alone when the user wants files found and downloaded to a local folder."
            )
        lines.append(f"- {s.name}: {s.description}{extra} (spec: {s.path})")
    return "\n".join(lines)
