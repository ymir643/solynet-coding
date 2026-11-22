import re
from dataclasses import dataclass
from pathlib import Path


@dataclass
class SkillMeta:
    name: str
    description: str
    path: Path


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    m = re.match(r"^---\s*\n([\s\S]*?)\n---\s*\n([\s\S]*)$", text)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip().strip('"').strip("'")
    return meta, m.group(2).strip()


def discover_skills(workspace: Path) -> dict[str, SkillMeta]:
    """Scan global (~/.solynet/skills) and project (<ws>/.solynet/skills) SKILL.md files."""
    roots = [Path.home() / ".solynet" / "skills", Path(workspace).resolve() / ".solynet" / "skills"]
    found: dict[str, SkillMeta] = {}
    for base in roots:
        if not base.is_dir():
            continue
        for sub in sorted(base.iterdir()):
            if sub.name.startswith(".") or sub.is_symlink() or not sub.is_dir():
                continue
            sf = sub / "SKILL.md"
            if not sf.is_file() or sf.is_symlink():
                continue
            try:
                meta, _ = _parse_frontmatter(sf.read_text("utf-8", "replace"))
                name = (meta.get("name") or sub.name).strip()[:100]
                desc = (meta.get("description") or "").strip().replace("\n", " ")[:500]
                if name and desc:
                    found[name] = SkillMeta(name=name, description=desc, path=sf)
            except Exception:
                continue
    return found


def format_skills_catalog(workspace: Path) -> str:
    skills = discover_skills(workspace)
    if not skills:
        return ""
    lines = ["### Available Skills (call read_skill to load full instructions)"]
    for s in skills.values():
        lines.append(f"- `{s.name}`: {s.description}")
    return "\n".join(lines)


def load_skill_body(workspace: Path, name: str) -> tuple[bool, str]:
    skills = discover_skills(workspace)
    meta = skills.get(name.strip())
    if not meta:
        avail = ", ".join(sorted(skills.keys())) or "none"
        return False, f"Skill '{name}' not found. Available: {avail}"
    _, body = _parse_frontmatter(meta.path.read_text("utf-8", "replace"))
    return True, f"# Skill: {meta.name}\nSource: {meta.path}\n\n{body[:8000]}"
