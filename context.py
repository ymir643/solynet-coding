import ast
import re
from collections import defaultdict
from pathlib import Path

SKIP_DIRS = {".git", ".venv", "__pycache__", ".solynet_shadow_git", ".solynet_snapshots", "node_modules", "dist", "build"}
CODE_EXTS = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c", ".cpp", ".h", ".sh"}


def should_compact(turn: int, cached_tokens: int, stale_tokens: int, p_read: float = 0.30, p_write: float = 3.75, horizon: int = 100) -> bool:
    """Compact only once stale cache-read spend over remaining turns exceeds one rewrite."""
    turns_left = max(0, horizon - turn)
    keep_cost = stale_tokens * p_read / 1e6 * turns_left
    rewrite_cost = max(0, cached_tokens - stale_tokens) * p_write / 1e6
    return keep_cost > rewrite_cost


def mask_old_observations(messages: list[dict], keep_last_turns: int = 10, batch_size: int = 10) -> list[dict]:
    """Mask Late, Not Often: keep history strictly append-only between batched block evictions."""
    if not messages:
        return messages
    tool_idxs = [i for i, m in enumerate(messages) if m.get("role") == "tool" or (m.get("role") == "user" and str(m.get("content", "")).startswith("Tool results:\n"))]
    excess = len(tool_idxs) - keep_last_turns
    if excess < batch_size:
        return messages
    mask_count = (excess // batch_size) * batch_size
    to_mask = set(tool_idxs[:mask_count])
    out = []
    for i, m in enumerate(messages):
        if i in to_mask:
            lines = str(m.get("content", "")).splitlines()
            headers = [l for l in lines if l.startswith("[") and " -> " in l][:4]
            tag = ", ".join(headers) if headers else "prior tool output"
            masked_m = dict(m)
            masked_m["content"] = f"[Masked: {len(lines)} lines ({tag}); re-read if needed]"
            out.append(masked_m)
        else:
            out.append(m)
    return out


def _extract_symbols(path: Path) -> tuple[list[tuple[int, str, str]], set[str]]:
    text = path.read_text("utf-8", "replace")
    defs: list[tuple[int, str, str]] = []
    if path.suffix == ".py":
        try:
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    kind = "class" if isinstance(node, ast.ClassDef) else "def"
                    sig = f"{kind} {node.name}"
                    defs.append((getattr(node, "lineno", 1), node.name, sig))
        except SyntaxError:
            pass
    if not defs:
        for idx, ln in enumerate(text.splitlines(), 1):
            m = re.match(r"^\s*(?:export\s+)?(?:async\s+)?(?:def|class|function|fn|func|struct|interface)\s+([A-Za-z_]\w*)", ln)
            if m:
                defs.append((idx, m.group(1), ln.strip()[:80]))
    refs = set(re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b", text))
    return sorted(defs, key=lambda x: x[0]), refs


def build_repo_map(root: Path, budget_tokens: int = 1024, active_files: list[str] | None = None) -> str:
    """Build an Aider-inspired PageRank symbol skeleton bounded to ~budget_tokens."""
    root = Path(root).resolve()
    files: dict[str, tuple[list[tuple[int, str, str]], set[str]]] = {}
    def_map: dict[str, list[str]] = defaultdict(list)

    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix not in CODE_EXTS or p.stat().st_size > 250_000:
            continue
        if any(part in SKIP_DIRS or part.startswith(".solynet") for part in p.parts):
            continue
        rel = p.relative_to(root).as_posix()
        defs, refs = _extract_symbols(p)
        if defs:
            files[rel] = (defs, refs)
            for _, name, _ in defs:
                def_map[name].append(rel)
        if len(files) >= 180:
            break

    if not files:
        return ""

    # Directed reference graph: referencing file -> defining file
    edges: dict[str, dict[str, float]] = {f: defaultdict(float) for f in files}
    for src, (_, refs) in files.items():
        for sym in refs:
            targets = def_map.get(sym)
            if not targets or len(targets) > 12:
                continue
            w = 1.0 / len(targets)
            for dst in targets:
                if dst != src:
                    edges[src][dst] += w

    # Power-iteration Personalized PageRank (damping = 0.85)
    n = len(files)
    active = set(active_files or [])
    base = {f: (3.0 if f in active else 1.0) for f in files}
    b_sum = sum(base.values()) or 1.0
    base = {f: v / b_sum for f, v in base.items()}
    rank = dict(base)
    for _ in range(12):
        nxt = {f: 0.15 * base[f] for f in files}
        for src, outs in edges.items():
            tot = sum(outs.values())
            if tot > 0:
                for dst, w in outs.items():
                    nxt[dst] += 0.85 * rank[src] * (w / tot)
            else:
                for dst in files:
                    nxt[dst] += 0.85 * rank[src] / n
        rank = nxt

    ranked_files = sorted(files.keys(), key=lambda f: rank[f], reverse=True)
    max_chars = budget_tokens * 4
    lines, used = [], 0
    for rel in ranked_files:
        defs = files[rel][0]
        block = [f"{rel}:"] + [f"  ⋮ {sig}" for _, _, sig in defs[:14]]
        chunk = "\n".join(block) + "\n"
        if used + len(chunk) > max_chars:
            if not lines:
                lines.append(chunk[:max_chars])
            break
        lines.append(chunk)
        used += len(chunk)
    return "".join(lines).strip()
