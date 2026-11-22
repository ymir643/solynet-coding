import difflib
import fnmatch
import re
import subprocess
import sys
import textwrap
from pathlib import Path


class ShadowGit:
    """Isolated shadow-Git repo for atomic pre-edit checkpoints and /undo."""
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.git_dir = self.root / ".solynet_shadow_git"

    def _git(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", f"--git-dir={self.git_dir}", f"--work-tree={self.root}", *args],
            capture_output=True, text=True, timeout=15,
        )

    def _ensure_init(self) -> None:
        if not self.git_dir.exists():
            self._git("init")
            excl = self.git_dir / "info" / "exclude"
            excl.parent.mkdir(parents=True, exist_ok=True)
            excl.write_text(".git/\n.venv/\n__pycache__/\n.solynet*\n*.pyc\n", encoding="utf-8")

    def checkpoint(self, msg: str = "checkpoint") -> None:
        self._ensure_init()
        self._git("add", "-A")
        self._git("-c", "user.name=SolyNet", "-c", "user.email=solynet@local", "commit", "--allow-empty", "-m", msg[:72])

    def undo(self) -> tuple[bool, str]:
        if not self.git_dir.exists():
            return False, "No shadow-Git checkpoints yet."
        cnt = self._git("rev-list", "--count", "HEAD")
        if cnt.returncode != 0 or int((cnt.stdout or "0").strip() or "0") < 1:
            return False, "No checkpoint commits available."
        st = self._git("status", "--porcelain").stdout.strip()
        if not st and int(cnt.stdout.strip()) > 1:
            self._git("reset", "--hard", "HEAD~1")
            self._git("clean", "-fd")
            return True, "Reverted to previous shadow-Git checkpoint."
        self._git("checkout", "HEAD", "--", ".")
        self._git("clean", "-fd")
        return True, "Restored workspace to pre-edit shadow-Git checkpoint."


def _reindent(new_text: str, sample_line: str) -> str:
    indent = sample_line[: len(sample_line) - len(sample_line.lstrip())]
    dedented = textwrap.dedent(new_text)
    return "\n".join((indent + ln) if ln.strip() else "" for ln in dedented.splitlines())


def fuzzy_replace(content: str, old: str, new: str) -> tuple[str | None, str]:
    """OpenCode-inspired 9-tier progressive fallback matcher."""
    if not old:
        return None, "empty old_string"
    if content.count(old) == 1:
        return content.replace(old, new, 1), "SimpleReplacer"

    c_lines, o_lines = content.splitlines(), old.splitlines()
    n = len(o_lines)

    # Tier 2: LineTrimmedReplacer
    o_trim = [l.strip() for l in o_lines]
    hits = [i for i in range(len(c_lines) - n + 1) if [l.strip() for l in c_lines[i : i + n]] == o_trim]
    if len(hits) == 1:
        i = hits[0]
        return "\n".join(c_lines[:i] + new.splitlines() + c_lines[i + n :]), "LineTrimmedReplacer"

    # Tier 3: BlockAnchorReplacer (first + last line anchors + Levenshtein/ratio)
    if n >= 3:
        for i in range(len(c_lines) - n + 1):
            if c_lines[i].strip() == o_trim[0] and c_lines[i + n - 1].strip() == o_trim[-1]:
                ratio = difflib.SequenceMatcher(None, "\n".join(c_lines[i : i + n]), old).ratio()
                if ratio >= 0.65:
                    return "\n".join(c_lines[:i] + new.splitlines() + c_lines[i + n :]), "BlockAnchorReplacer"

    # Tier 4: WhitespaceNormalizedReplacer
    norm = lambda s: re.sub(r"\s+", " ", s.strip())
    o_norm = [norm(l) for l in o_lines]
    for i in range(len(c_lines) - n + 1):
        if [norm(l) for l in c_lines[i : i + n]] == o_norm:
            return "\n".join(c_lines[:i] + new.splitlines() + c_lines[i + n :]), "WhitespaceNormalizedReplacer"

    # Tier 5: IndentationFlexibleReplacer
    o_ded = textwrap.dedent(old).strip()
    for i in range(len(c_lines) - n + 1):
        chunk = "\n".join(c_lines[i : i + n])
        if textwrap.dedent(chunk).strip() == o_ded:
            rep = _reindent(new, c_lines[i])
            return "\n".join(c_lines[:i] + rep.splitlines() + c_lines[i + n :]), "IndentationFlexibleReplacer"

    # Tier 6 & 7: EscapeNormalizedReplacer & TrimmedBoundaryReplacer
    for label, cand in (("EscapeNormalizedReplacer", old.replace("\\n", "\n").replace("\\t", "\t")), ("TrimmedBoundaryReplacer", old.strip("\n"))):
        if cand != old and cand and cand in content:
            return content.replace(cand, new, 1), label

    # Tier 8: ContextAwareReplacer (best high-similarity window)
    best_r, best_i = 0.0, -1
    for i in range(max(1, len(c_lines) - n + 1)):
        r = difflib.SequenceMatcher(None, "\n".join(c_lines[i : i + n]), old).ratio()
        if r > best_r:
            best_r, best_i = r, i
    if best_r >= 0.82 and best_i >= 0:
        return "\n".join(c_lines[:best_i] + new.splitlines() + c_lines[best_i + n :]), "ContextAwareReplacer"

    # Tier 9: MultiOccurrenceReplacer (first match fallback)
    if old in content:
        return content.replace(old, new, 1), "MultiOccurrenceReplacer"
    return None, "no match across all 9 tiers"


class WorkspaceTools:
    SKIP_DIRS = {".git", ".venv", "__pycache__", ".solynet_shadow_git", ".solynet_snapshots", "node_modules"}

    def __init__(self, root: Path, sandbox_mode: str = "workspace-write"):
        self.root = Path(root).resolve()
        self.sandbox_mode = sandbox_mode
        self.shadow = ShadowGit(self.root)
        self.edited_files: list[str] = []

    def _safe(self, rel: str) -> Path:
        p = (self.root / rel.lstrip("/")).resolve()
        if p != self.root and self.root not in p.parents:
            raise PermissionError(f"Path escapes workspace: {rel}")
        return p

    def read_file(self, **kw) -> dict:
        rel = kw.get("file_path") or kw.get("path") or ""
        fp = self._safe(rel)
        if not fp.is_file():
            return {"ok": False, "output": f"File not found: {rel}"}
        start = max(1, int(kw.get("start_line", 1)))
        end = max(start, int(kw.get("end_line", start + 240)))
        lines = fp.read_text("utf-8", "replace").splitlines()
        body = "\n".join(f"{i:4d} | {lines[i - 1]}" for i in range(start, min(end, len(lines)) + 1))
        return {"ok": True, "output": f"{rel} ({len(lines)} lines total)\n{body}"}

    def edit_file(self, **kw) -> dict:
        if self.sandbox_mode == "read-only":
            return {"ok": False, "output": "Blocked: sandbox is read-only. Switch with /permissions workspace-write."}
        rel = kw.get("file_path") or kw.get("path") or ""
        if not rel:
            return {"ok": False, "output": "Missing file_path parameter."}
        fp = self._safe(rel)
        before = fp.read_text("utf-8", "replace") if fp.exists() else ""
        content = kw.get("content")
        old_s = kw.get("old_string") if "old_string" in kw else kw.get("old_str")
        new_s = kw.get("new_string") if "new_string" in kw else kw.get("new_str")

        if content is not None:
            after, mode = str(content), "WholeFileWrite"
        elif old_s is not None and new_s is not None:
            after, mode = fuzzy_replace(before, str(old_s), str(new_s))
            if after is None:
                return {"ok": False, "output": f"Edit failed on {rel} ({mode}). Re-read the file and pass exact old_string or full content."}
        else:
            return {"ok": False, "output": "Provide either 'content' (new/small file) or 'old_string' + 'new_string'."}

        self.shadow.checkpoint(f"pre-edit {rel}")
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(after, encoding="utf-8")
        if rel not in self.edited_files:
            self.edited_files.append(rel)
        diff = "\n".join(difflib.unified_diff(before.splitlines(), after.splitlines(), fromfile=f"a/{rel}", tofile=f"b/{rel}", lineterm=""))
        added = sum(1 for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++"))
        removed = sum(1 for l in diff.splitlines() if l.startswith("-") and not l.startswith("---"))
        return {"ok": True, "file": rel, "mode": mode, "added": added, "removed": removed, "diff": diff or "(no textual diff)", "output": f"Edited {rel} via {mode} (+{added}/-{removed})."}

    def glob_files(self, **kw) -> dict:
        pat = kw.get("pattern") or "*"
        hits = []
        for p in sorted(self.root.rglob("*")):
            if p.is_file() and not any(part in self.SKIP_DIRS or part.startswith(".solynet") for part in p.parts):
                rel = p.relative_to(self.root).as_posix()
                if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(p.name, pat):
                    hits.append(rel)
        return {"ok": True, "output": "\n".join(hits[:120]) or "(no matching files)"}

    def grep_files(self, **kw) -> dict:
        q = kw.get("query") or kw.get("pattern") or ""
        if not q:
            return {"ok": False, "output": "Missing query."}
        hits = []
        for p in sorted(self.root.rglob("*")):
            if p.is_file() and p.stat().st_size < 300_000 and not any(part in self.SKIP_DIRS or part.startswith(".solynet") for part in p.parts):
                for idx, line in enumerate(p.read_text("utf-8", "replace").splitlines(), 1):
                    if re.search(q, line, re.IGNORECASE):
                        hits.append(f"{p.relative_to(self.root).as_posix()}:{idx}: {line.strip()[:120]}")
                        if len(hits) >= 60:
                            return {"ok": True, "output": "\n".join(hits)}
        return {"ok": True, "output": "\n".join(hits) or "(no matches)"}

    def run_shell(self, **kw) -> dict:
        if self.sandbox_mode == "read-only":
            return {"ok": False, "output": "Blocked: sandbox is read-only."}
        cmd = (kw.get("command") or kw.get("cmd") or "").strip()
        if not cmd:
            return {"ok": False, "output": "Missing command."}
        try:
            r = subprocess.run(cmd, shell=True, cwd=str(self.root), capture_output=True, text=True, timeout=int(kw.get("timeout", 30)))
            out = ((r.stdout or "") + (r.stderr or "")).strip()[:4000]
            return {"ok": r.returncode == 0, "output": f"exit={r.returncode}\n{out}" if out else f"exit={r.returncode} (no output)"}
        except Exception as e:
            return {"ok": False, "output": f"Shell error: {e}"}

    def verify_workspace(self) -> tuple[bool, str]:
        """Deterministic build/syntax/test gate on edited files."""
        logs, passed = [], True
        py_files = [f for f in self.edited_files if f.endswith(".py") and (self.root / f).is_file()]
        for rel in py_files:
            r = subprocess.run([sys.executable, "-m", "py_compile", str(self.root / rel)], capture_output=True, text=True, timeout=15)
            if r.returncode != 0:
                passed = False
                logs.append(f"[py_compile FAIL] {rel}:\n{(r.stderr or r.stdout).strip()}")
            else:
                logs.append(f"[py_compile OK] {rel}")
        test_files = [p for p in self.root.glob("test_*.py")] + list(self.root.glob("tests/test_*.py"))
        if passed and test_files:
            r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(self.root), "-p", "test_*.py"], cwd=str(self.root), capture_output=True, text=True, timeout=30)
            out = ((r.stdout or "") + (r.stderr or "")).strip()[:2000]
            if r.returncode != 0:
                passed = False
                logs.append(f"[tests FAIL]\n{out}")
            else:
                logs.append(f"[tests OK]\n{out}")
        return passed, "\n".join(logs) if logs else "No automated checks triggered."

    def web_search(self, **kw) -> dict:
        from web import resilient_web_search
        q = (kw.get("query") or "").strip()
        if not q:
            return {"ok": False, "output": "Missing query."}
        res = resilient_web_search(q, max_results=int(kw.get("max_results", 5)))
        return {"ok": res["ok"], "output": f"[provider: {res['provider']}]\n{res['output']}"}

    def fetch_url(self, **kw) -> dict:
        from web import fetch_page_markdown
        u = (kw.get("url") or "").strip()
        if not u.startswith(("http://", "https://")):
            return {"ok": False, "output": "Provide a valid http(s) URL."}
        res = fetch_page_markdown(u)
        return {"ok": res["ok"], "output": f"[extractor: {res['source']}]\n{res['content']}"}
