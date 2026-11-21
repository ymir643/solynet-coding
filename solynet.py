#!/usr/bin/env python3
import os, re, sys, json, time, base64, shlex, fcntl, errno, signal, shutil, difflib, tempfile, selectors, subprocess
from pathlib import Path
from datetime import datetime
from contextlib import contextmanager
import requests

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.tree import Tree
from rich.syntax import Syntax
from rich.markdown import Markdown
from rich.markup import escape as rx_escape
from rich import box
from prompt_toolkit import PromptSession
from prompt_toolkit.styles import Style as PtStyle
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings

try:
    from ddgs import DDGS
except ImportError:
    DDGS = None

console = Console()
BASE_DIR = Path.home() / "solynet"
WORKSPACE_ROOT = BASE_DIR / "workspace"
CONFIG_FILE = BASE_DIR / ".config.json"
GLOBAL_LOCK_FILE = BASE_DIR / ".global.lock"
RPM_LEDGER_FILE = BASE_DIR / ".rpm_ledger.json"
NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"

BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".tar",
    ".gz", ".7z", ".pyc", ".pyo", ".so", ".dll", ".dylib", ".exe", ".bin",
    ".sqlite", ".sqlite3", ".db", ".woff", ".woff2", ".ttf", ".eot", ".mp3",
    ".mp4", ".wav", ".ogg", ".flac", ".avi", ".mov", ".mkv", ".class", ".jar",
    ".whl", ".egg", ".parquet", ".feather", ".h5", ".pkl", ".joblib", ".npy"
}
IGNORED_DIRS = {
    ".git", "__pycache__", "node_modules", ".venv", "venv", "dist",
    "build", ".next", "target", ".pytest_cache", ".mypy_cache",
    ".solynet_snapshots", ".tox", ".eggs", "coverage"
}
DEFAULT_GITIGNORE_ENTRIES = [
    ".solynet_*", ".solynet_memory.json", ".solynet_memory.*",
    ".solynet_archive.jsonl", ".solynet_snapshots/", ".tmp_*",
    "__pycache__/", "*.py[cod]", ".venv/", "venv/", "node_modules/", ".env"
]

DESTRUCTIVE_BASH_PATTERNS = [
    re.compile(r"rm\s+.*-[a-zA-Z]*[rRfF][a-zA-Z]*\s+(/|~|\$HOME|\.\.|/home|/etc|/var|/usr|/boot)\b"),
    re.compile(r"\b(mkfs|fdisk|parted|wipefs|shutdown|reboot|poweroff|halt)\b"),
    re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
    re.compile(r"\bdd\s+.*of=/dev/"),
    re.compile(r">\s*/dev/(sd|nvme|hd|vd)"),
    re.compile(r"chmod\s+-R\s+777\s+(/|~|\$HOME)\b")
]


PROVIDER_URLS = {
    "nvidia": "https://integrate.api.nvidia.com/v1/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
    "cohere": "https://api.cohere.ai/compatibility/v1/chat/completions",
    "huggingface": "https://router.huggingface.co/v1/chat/completions",
}

def get_provider_creds(state, provider: str):
    if provider == "nvidia":
        return (state.api_key or "", PROVIDER_URLS["nvidia"])
    pf = Path.home() / "solynet" / ".providers.json"
    data = json.loads(pf.read_text("utf-8")) if pf.exists() else {}
    if provider == "cloudflare":
        tok, acc = data.get("cf_token", "").strip(), data.get("cf_account", "").strip()
        return (tok, f"https://api.cloudflare.com/client/v4/accounts/{acc}/ai/v1/chat/completions") if (tok and acc) else ("", "")
    return (data.get(provider, "").strip(), PROVIDER_URLS.get(provider, ""))

MODELS = {
    "planner": {
        "name": "ARCHITECT",
        "color": "bright_magenta",
        "candidates": [
            "groq::openai/gpt-oss-120b",
            "gemini::gemini-3-flash-preview",
            "nvidia::nvidia/nemotron-3-ultra-550b-a55b",
            "cohere::command-a-03-2025",
            "cloudflare::@cf/meta/llama-3.3-70b-instruct-fp8-fast"
        ]
    },
    "search": {
        "name": "RECON",
        "color": "bright_cyan",
        "candidates": [
            "groq::qwen/qwen3.8-27b",
            "cohere::command-a-03-2025",
            "groq::openai/gpt-oss-120b",
            "gemini::gemini-3-flash-preview",
            "cloudflare::@cf/meta/llama-3.3-70b-instruct-fp8-fast"
        ]
    },
    "coder": {
        "name": "ENGINEER",
        "color": "bright_green",
        "candidates": [
            "gemini::gemini-3-flash-preview",
            "groq::openai/gpt-oss-120b",
            "nvidia::nvidia/nemotron-3-ultra-550b-a55b",
            "cloudflare::@cf/qwen/qwen2.5-coder-32b-instruct",
            "groq::qwen/qwen3.8-27b",
            "cohere::command-a-03-2025"
        ]
    }
}
SMALL_CONTEXT_MODELS = {"qwen/qwen2.5-coder-32b-instruct", "meta/llama-3.1-70b-instruct", "meta/llama-3.3-70b-instruct"}

def sanitize_utf8(text: str) -> str:
    if not isinstance(text, str):
        text = str(text)
    return text.encode("utf-8", "replace").decode("utf-8")

@contextmanager
def file_lock(lock_path: Path, timeout: float = 10.0):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    start, acquired = time.time(), False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except (IOError, OSError) as e:
                if e.errno not in (errno.EACCES, errno.EAGAIN) or (time.time() - start >= timeout):
                    break
                time.sleep(0.05)
        yield acquired
    finally:
        if acquired:
            try: fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception: pass
        try: os.close(fd)
        except Exception: pass

def atomic_write_json(target_path: Path, data: dict, mode: int = 0o644):
    resolved_parent = target_path.resolve().parent
    resolved_parent.mkdir(parents=True, exist_ok=True)
    clean_payload = json.loads(sanitize_utf8(json.dumps(data, ensure_ascii=False)))
    fd, tmp_path = tempfile.mkstemp(dir=str(resolved_parent), prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(clean_payload, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target_path.resolve())
    except Exception:
        if os.path.exists(tmp_path):
            try: os.unlink(tmp_path)
            except OSError: pass
        raise

def ensure_project_gitignore(project_dir: Path):
    project_dir.mkdir(parents=True, exist_ok=True)
    gitignore = project_dir / ".gitignore"
    existing = gitignore.read_text(encoding="utf-8", errors="replace") if gitignore.exists() else ""
    existing_lines = {ln.strip() for ln in existing.splitlines()}
    added = False
    for entry in DEFAULT_GITIGNORE_ENTRIES:
        if entry not in existing_lines:
            existing += f"\n{entry}"
            added = True
    if added or not gitignore.exists():
        gitignore.write_text(existing.strip() + "\n", encoding="utf-8")

class SolyNetState:
    def __init__(self):
        WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
        self.config = self.load_config()
        self.api_key = ""
        self.github_token = self.config.get("github_token", "").strip()
        self.github_user = self.config.get("github_user", "").strip()
        self.mode = self.config.get("last_mode", "AUTO")
        if self.mode not in ("AUTO", "PLAN", "SEARCH", "CODER"):
            self.mode = "AUTO"
        self.sandbox_locked = True
        self.project_name = self.config.get("last_project", "default_project")
        self.chat_thread = self.config.get("last_thread", "main")
        self.project_dir = WORKSPACE_ROOT / self.project_name
        self.project_dir.mkdir(parents=True, exist_ok=True)
        self.last_latency_ms = 0
        self.available_catalog = set()
        self.custom_models = self.config.get("custom_models", {})
        self.api_key = self.load_or_prompt_api_key()
        ensure_project_gitignore(self.project_dir)
        self.init_memory()
        self.sync_live_catalog()

    def load_config(self) -> dict:
        with file_lock(GLOBAL_LOCK_FILE):
            if CONFIG_FILE.exists():
                try:
                    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                except Exception:
                    bak = BASE_DIR / f".config.corrupt.{int(time.time())}.bak"
                    shutil.copy2(CONFIG_FILE, bak)
                    return {}
            return {}

    def save_config(self):
        with file_lock(GLOBAL_LOCK_FILE):
            current = {}
            if CONFIG_FILE.exists():
                try: current = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                except Exception: current = {}
            current.update({
                "api_key": self.api_key, "github_token": self.github_token,
                "github_user": self.github_user, "last_project": self.project_name,
                "last_thread": self.chat_thread, "last_mode": self.mode,
                "custom_models": self.custom_models
            })
            self.config = current
            atomic_write_json(CONFIG_FILE, current, mode=0o600)

    def load_or_prompt_api_key(self, force_prompt=False) -> str:
        if not force_prompt:
            env_key = os.environ.get("NVIDIA_API_KEY", "").strip()
            if env_key:
                return env_key
            saved_key = self.config.get("api_key", "").strip()
            if saved_key:
                return saved_key
        while True:
            console.print(Panel(
                "[bold bright_cyan]SOLYNET // NVIDIA NIM AUTHENTICATION[/] - "
                "Paste your new free NVIDIA API Key ([bright_yellow]nvapi-...[/]) from [underline]https://build.nvidia.com[/]:",
                border_style="bright_cyan", box=box.HEAVY
            ))
            key = ""
            while not key:
                key = sanitize_utf8(input("NVAPI KEY ❯ ")).strip()
            try:
                r = requests.get(f"{NVIDIA_BASE_URL}/models", headers={"Authorization": f"Bearer {key}"}, timeout=90)
                if r.status_code in (401, 403):
                    console.print("  [bold bright_red]└─ [INVALID KEY] NVIDIA rejected this API key (HTTP 401/403). Please paste a valid active key.[/]")
                    continue
            except Exception:
                pass
            self.api_key = key
            self.save_config()
            return key

    def configure_github_auth(self, token_arg: str = "") -> bool:
        token = token_arg.strip()
        if not token:
            console.print(Panel(
                "[bold bright_cyan]SOLYNET // GITHUB PERMISSION SETUP[/]\n"
                "1. Go to [underline]https://github.com/settings/tokens/new[/]\n"
                "2. Check the [bold bright_green]'repo'[/] scope checkbox and click Generate Token.\n"
                "3. Paste your token ([bright_yellow]ghp_...[/] or [bright_yellow]github_pat_...[/]) below:",
                border_style="bright_cyan", box=box.HEAVY
            ))
            token = sanitize_utf8(input("GITHUB TOKEN (or Enter to cancel) ❯ ")).strip()
            if not token: return False
        try:
            r = requests.get("https://api.github.com/user", headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}, timeout=90)
            if r.status_code == 200:
                self.github_token = token
                self.github_user = r.json().get("login", "")
                self.save_config()
                console.print(f"  [bold bright_green]└─ [GITHUB AUTHENTICATED] Connected as @{rx_escape(self.github_user)} ✓[/]")
                return True
            console.print(f"  [bold bright_red]└─ [GITHUB AUTH FAILED] HTTP {r.status_code}: Invalid token or missing 'repo' permission.[/]")
            return False
        except Exception as e:
            console.print(f"  [bold bright_red]└─ [GITHUB ERROR] {rx_escape(str(e))}[/]")
            return False

    def sync_live_catalog(self):
        try:
            r = requests.get(f"{NVIDIA_BASE_URL}/models", headers={"Authorization": f"Bearer {self.api_key}"}, timeout=90)
            if r.status_code == 200:
                self.available_catalog = {m["id"] for m in r.json().get("data", []) if "id" in m}
                if self.available_catalog:
                    for role, cfg in MODELS.items():
                        valid = [m for m in cfg["candidates"] if m in self.available_catalog]
                        others = [m for m in cfg["candidates"] if m not in self.available_catalog]
                        ordered = valid + others
                        pinned = self.custom_models.get(role)
                        if pinned:
                            if pinned in ordered: ordered.remove(pinned)
                            ordered.insert(0, pinned)
                        cfg["candidates"] = ordered
        except Exception:
            for role, pinned in self.custom_models.items():
                if role in MODELS and pinned:
                    if pinned in MODELS[role]["candidates"]: MODELS[role]["candidates"].remove(pinned)
                    MODELS[role]["candidates"].insert(0, pinned)

    @property
    def memory_file(self) -> Path: return self.project_dir / ".solynet_memory.json"
    @property
    def memory_lock_file(self) -> Path: return self.project_dir / ".solynet_memory.lock"
    @property
    def archive_file(self) -> Path: return self.project_dir / ".solynet_archive.jsonl"
    @property
    def snapshot_dir(self) -> Path: return self.project_dir / ".solynet_snapshots"

    def init_memory(self):
        with file_lock(self.memory_lock_file):
            if not self.memory_file.exists():
                atomic_write_json(self.memory_file, {
                    "project": self.project_name, "created_at": datetime.now().isoformat(),
                    "active_thread": self.chat_thread, "research_notes": [],
                    "architecture_plan": "", "threads": {self.chat_thread: []}
                })

    def read_memory(self) -> dict:
        self.init_memory()
        with file_lock(self.memory_lock_file):
            return self._read_memory_unlocked()

    def _read_memory_unlocked(self) -> dict:
        try:
            data = json.loads(self.memory_file.read_text(encoding="utf-8"))
            if "threads" not in data or not isinstance(data["threads"], dict):
                old_hist = data.pop("chat_history", [])
                data["threads"] = {"main": old_hist if isinstance(old_hist, list) else []}
            data["threads"].setdefault(self.chat_thread, [])
            if not isinstance(data.get("research_notes"), list): data["research_notes"] = []
            return data
        except Exception:
            if self.memory_file.exists():
                shutil.copy2(self.memory_file, self.project_dir / f".solynet_memory.corrupt.{int(time.time())}.json")
                self.memory_file.unlink(missing_ok=True)
            default_mem = {
                "project": self.project_name, "created_at": datetime.now().isoformat(),
                "active_thread": self.chat_thread, "research_notes": [],
                "architecture_plan": "", "threads": {self.chat_thread: []}
            }
            atomic_write_json(self.memory_file, default_mem)
            return default_mem

    def update_memory_atomic(self, mutator_fn):
        self.init_memory()
        with file_lock(self.memory_lock_file):
            data = self._read_memory_unlocked()
            mutator_fn(data)
            if len(data.get("research_notes", [])) > 25:
                data["research_notes"] = data["research_notes"][-25:]
            for t_name, t_list in list(data.get("threads", {}).items()):
                if isinstance(t_list, list) and len(t_list) > 200:
                    overflow = t_list[:-200]
                    data["threads"][t_name] = t_list[-200:]
                    try:
                        with open(self.archive_file, "a", encoding="utf-8") as af:
                            for item in overflow:
                                ic = dict(item); ic["thread"] = t_name
                                af.write(sanitize_utf8(json.dumps(ic, ensure_ascii=False)) + "\n")
                    except Exception: pass
            atomic_write_json(self.memory_file, data)
            return data

    def switch_project(self, name: str) -> bool:
        clean_name = "".join(c for c in name if c.isalnum() or c in ("-", "_")).strip()
        if not clean_name: return False
        self.project_name = clean_name
        self.project_dir = WORKSPACE_ROOT / self.project_name
        self.project_dir.mkdir(parents=True, exist_ok=True)
        ensure_project_gitignore(self.project_dir)
        mem = self.read_memory()
        self.chat_thread = mem.get("active_thread", "main")
        self.update_memory_atomic(lambda m: m["threads"].setdefault(self.chat_thread, []))
        self.save_config()
        return True

    def switch_chat_thread(self, thread_name: str) -> bool:
        clean_t = "".join(c for c in thread_name if c.isalnum() or c in ("-", "_")).strip()
        if not clean_t: return False
        self.chat_thread = clean_t
        self.update_memory_atomic(lambda m: (m.__setitem__("active_thread", clean_t), m["threads"].setdefault(clean_t, [])))
        self.save_config()
        return True

    def iter_valid_workspace_files(self):
        root_str = str(self.project_dir.resolve())
        for dirpath, dirnames, filenames in os.walk(root_str, topdown=True, followlinks=False):
            dirnames[:] = sorted([d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".git") and not d.startswith(".solynet_")])
            for fname in sorted(filenames):
                if fname.startswith(".solynet_") or fname.startswith(".tmp_"): continue
                full_p = Path(dirpath) / fname
                if not full_p.is_symlink() and full_p.is_file():
                    yield full_p

    def iter_valid_workspace_dirs(self):
        root_res = self.project_dir.resolve()
        for dirpath, dirnames, _ in os.walk(str(root_res), topdown=True, followlinks=False):
            dirnames[:] = sorted([d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".git") and not d.startswith(".solynet_")])
            curr_p = Path(dirpath).resolve()
            if curr_p != root_res: yield curr_p

    def get_file_tree_summary(self) -> str:
        files = [f"{p.relative_to(self.project_dir.resolve())} ({p.stat().st_size}B)" for p in self.iter_valid_workspace_files()]
        if not files: return "(empty workspace)"
        return "\n".join(files[:200]) + (f"\n... (+{len(files)-200} more)" if len(files) > 200 else "")

    def read_workspace_code_snapshot(self, max_total_chars: int = 110000) -> str:
        snapshot, total_chars, candidate_files = [], 0, []
        for p in self.iter_valid_workspace_files():
            try:
                st = p.stat()
                if p.suffix.lower() not in BINARY_EXTENSIONS and st.st_size < 45000:
                    candidate_files.append((st.st_mtime, p))
            except Exception: pass
        candidate_files.sort(key=lambda x: x[0], reverse=True)
        root_res = self.project_dir.resolve()
        for _, p in candidate_files:
            try:
                raw_bytes = p.read_bytes()
                if b"\x00" in raw_bytes[:1024]: continue
                text = sanitize_utf8(raw_bytes.decode("utf-8", errors="replace"))
                rel = p.relative_to(root_res)
                entry = f"=== FILE: {rel} ===\n{text}\n"
                if total_chars + len(entry) > max_total_chars:
                    snapshot.append(f"=== FILE: {rel} (omitted to fit context budget) ===")
                    continue
                snapshot.append(entry); total_chars += len(entry)
            except Exception: pass
        return "\n".join(snapshot) if snapshot else "(empty workspace)"

    def format_rolling_chat_context(self, thread_hist: list) -> str:
        if not thread_hist: return "None"
        lines = []
        if len(thread_hist) > 6:
            lines.append("--- EARLIER SESSION MILESTONES ---")
            for idx, item in enumerate(thread_hist[-20:-6], 1):
                lines.append(f"[{idx}] USER: {item.get('user','')[:120]} -> SOLYNET: {item.get('result','')[:160]}")
            lines.append("--- RECENT CONVERSATION TURNS ---")
        for item in thread_hist[-6:]:
            lines.append(f"USER: {item.get('user', '')[:1200]}\nSOLYNET: {item.get('result', '')[:1500]}")
        return "\n\n".join(lines)

    def current_rpm(self) -> int:
        now = time.time()
        with file_lock(GLOBAL_LOCK_FILE):
            if RPM_LEDGER_FILE.exists():
                try:
                    calls = json.loads(RPM_LEDGER_FILE.read_text(encoding="utf-8")).get("calls", [])
                    return len([t for t in calls if isinstance(t, (int, float)) and now - t < 60.0])
                except Exception: pass
            return 0

    def enforce_rate_limit(self):
        while True:
            sleep_needed = 0.0
            with file_lock(GLOBAL_LOCK_FILE):
                now, calls = time.time(), []
                if RPM_LEDGER_FILE.exists():
                    try: calls = json.loads(RPM_LEDGER_FILE.read_text(encoding="utf-8")).get("calls", [])
                    except Exception: calls = []
                calls = sorted([t for t in calls if isinstance(t, (int, float)) and now - t < 60.0])
                if len(calls) >= 36: sleep_needed = max(0.5, 60.2 - (now - calls[0]))
                elif calls and (now - calls[-1]) < 1.55: sleep_needed = 1.55 - (now - calls[-1])
                else:
                    calls.append(now)
                    try: atomic_write_json(RPM_LEDGER_FILE, {"calls": calls}, mode=0o600)
                    except Exception: pass
                    return
            if sleep_needed > 0: time.sleep(min(sleep_needed, 3.0))

    def create_pre_flight_snapshot(self):
        snap_root = self.snapshot_dir / "latest"
        if snap_root.exists(): shutil.rmtree(snap_root, ignore_errors=True)
        files_dir = snap_root / "files"
        files_dir.mkdir(parents=True, exist_ok=True)
        root_res = self.project_dir.resolve()
        manifest_dirs = [str(d.relative_to(root_res)) for d in self.iter_valid_workspace_dirs()]
        manifest_files = []
        for p in self.iter_valid_workspace_files():
            try:
                if p.stat().st_size < 10_000_000:
                    rel = p.relative_to(root_res)
                    dest = files_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, dest)
                    manifest_files.append(str(rel))
            except Exception: pass
        atomic_write_json(snap_root / "manifest.json", {"timestamp": datetime.now().isoformat(), "files": manifest_files, "dirs": manifest_dirs})

    def restore_pre_flight_snapshot(self) -> tuple[bool, str]:
        snap_root = self.snapshot_dir / "latest"
        manifest_file, files_dir = snap_root / "manifest.json", snap_root / "files"
        if not manifest_file.exists() or not files_dir.exists():
            return False, "No pre-flight snapshot available to undo."
        try:
            mdata = json.loads(manifest_file.read_text(encoding="utf-8"))
            rec_files, rec_dirs = set(mdata.get("files", [])), set(mdata.get("dirs", []))
            root_res = self.project_dir.resolve()
            for p in list(self.iter_valid_workspace_files()):
                if str(p.relative_to(root_res)) not in rec_files:
                    p.unlink(missing_ok=True); prune_empty_parents(p, root_res)
            for rel_str in rec_files:
                src, dest = files_dir / rel_str, root_res / rel_str
                if src.exists():
                    if dest.exists() and dest.is_dir(): shutil.rmtree(dest)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dest)
            for d in sorted(list(self.iter_valid_workspace_dirs()), key=lambda x: len(x.parts), reverse=True):
                if str(d.relative_to(root_res)) not in rec_dirs and d.exists() and not any(d.iterdir()):
                    try: d.rmdir()
                    except Exception: pass
            return True, f"Restored snapshot from {mdata.get('timestamp', 'earlier')} ({len(rec_files)} files)."
        except Exception as e:
            return False, f"Snapshot restore failed: {e}"

def print_crush_block(content_renderable, label: str = "", bar_hex: str = "#dc2626", meta: str = ""):
    """Open Gothic stream with a thin crimson left thread and zero heavy borders."""
    console.print("")
    if label:
        meta_part = f"  [#a1a1aa]· {meta}[/]" if meta else ""
        console.print(f"  [bold {bar_hex}]⸸[/]  [bold #f4f4f5]{label.lower()}[/]{meta_part}")
        console.print("")
    stream = Table.grid(expand=True, padding=(0, 2))
    stream.add_column(width=2)
    stream.add_column(ratio=1)
    stream.add_row("[bold #991b1b]┃[/]", content_renderable)
    console.print(stream)
    console.print("")


def render_hud(state: SolyNetState, full_dashboard: bool = False):
    rpm = state.current_rpm()
    rpm_color = "#e4e4e7" if rpm < 28 else ("#f59e0b" if rpm < 35 else "#ef4444")

    modes = {
        "AUTO":   ("#dc2626", "auto",   "relay"),
        "SEARCH": ("#e11d48", "search", "web"),
        "PLAN":   ("#be123c", "plan",   "research"),
        "CODER":  ("#dc2626", "coder",  "code")
    }
    accent, mode_label, mode_tag = modes.get(state.mode, modes["AUTO"])
    ws = rx_escape(state.project_name) if state.project_name != "default_project" else "global"
    thread = rx_escape(state.chat_thread)

    if not full_dashboard:
        console.print(
            f"\n  [bold #991b1b]⸸[/] [bold {accent}]{mode_label}[/] "
            f"[#a1a1aa]· {ws}#{thread} · {state.last_latency_ms}ms · [{rpm_color}]{rpm}/40 rpm[/][/]\n"
        )
        return

    console.print("")
    console.print(
        f"  [bold #991b1b]⛧[/]  [bold #ffffff]SOLYNET[/]  "
        f"[bold #991b1b]//[/]  [bold {accent}]{mode_label.upper()}[/]  "
        f"[#a1a1aa]· {mode_tag} · {ws}#{thread} · [{rpm_color}]{rpm}/40 rpm[/][/]"
    )
    console.print("  [bold #7f1d1d]── ⸸ ─────────────────────────────────────────────── ✦ ──[/]")
    console.print(
        "  [bold #f4f4f5]/search[/] [#a1a1aa]web[/]    "
        "[bold #f4f4f5]/plan[/] [#a1a1aa]research[/]    "
        "[bold #f4f4f5]/coder[/] [#a1a1aa]code[/]    "
        "[bold #f4f4f5]/auto[/] [#a1a1aa]relay[/]    "
        "[bold #f4f4f5]/notes[/] [#a1a1aa]intel[/]"
    )
    console.print("")


def strip_think_tags(text: str) -> str:
    if not text: return ""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    if "<think>" in cleaned.lower():
        idx = cleaned.lower().find("<think>")
        m = re.search(r"<(needs_search|solynet_summary|solynet_write|solynet_delete|solynet_bash|blueprint)>", cleaned[idx:], re.IGNORECASE)
        cleaned = (cleaned[:idx] + cleaned[idx + m.start():]) if m else cleaned[:idx]
    return cleaned.strip()

def call_nvidia_nim(state: SolyNetState, role: str, system_prompt: str, user_prompt: str, temp: float = 0.2, return_meta: bool = False, _skip_verify: bool = False):
    role_cfg = MODELS[role]
    sys_clean, usr_clean = sanitize_utf8(system_prompt), sanitize_utf8(user_prompt)

    for raw_id in role_cfg["candidates"]:
        provider, model_id = raw_id.split("::", 1) if "::" in raw_id else ("nvidia", raw_id)
        api_key, endpoint_url = get_provider_creds(state, provider)
        if not api_key or not endpoint_url:
            continue
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        max_tok = 4096 if (raw_id in SMALL_CONTEXT_MODELS or model_id in SMALL_CONTEXT_MODELS) else 8192
        cur_usr = usr_clean[:45000] if ((raw_id in SMALL_CONTEXT_MODELS or model_id in SMALL_CONTEXT_MODELS) and len(usr_clean) > 45000) else usr_clean

        for retry_pass in range(2):
            state.enforce_rate_limit()
            badge = f"[{role_cfg['color']}][{role_cfg['name']} :: {provider.upper()} / {rx_escape(model_id)}][/]"
            effort = getattr(state, "effort", "medium")
            payload = {"model": model_id, "messages": [{"role": "system", "content": sys_clean}, {"role": "user", "content": cur_usr}], "temperature": temp, "max_tokens": max_tok}
            if provider in ("groq", "gemini", "nvidia") and retry_pass == 0:
                payload["reasoning_effort"] = effort
            start_t = time.time()
            try:
                with console.status(f"{badge} Executing on {provider.upper()}...", spinner="dots12"):
                    resp = requests.post(endpoint_url, headers=headers, json=payload, timeout=(12, 160 if effort == "high" else 95))
                state.last_latency_ms = int((time.time() - start_t) * 1000)
                if resp.status_code == 200:
                    choices = resp.json().get("choices", [])
                    fc = choices[0] if choices else {}
                    msg = fc.get("message", {}) or {}
                    content = (msg.get("content") or msg.get("reasoning_content") or "")
                    if not content.strip():
                        break
                    cleaned_out = strip_think_tags(content) or content.strip()
                    fin_reason = fc.get("finish_reason", "stop")
                    if effort == "high" and not _skip_verify and role not in ("ROUTER",) and len(cleaned_out) > 40:
                        try:
                            console.print("  [bold #a78bfa]└─ [HIGH EFFORT] Self-checking draft for bugs & edge cases...[/]")
                            audit_sys = "You are a strict technical verifier. Audit the draft answer against the user's request. Fix any logic bugs, edge cases, factual errors, or omissions. Output ONLY the final corrected answer with no meta-commentary."
                            audit_usr = f"ORIGINAL REQUEST:\n{usr_clean[:12000]}\n\nDRAFT ANSWER:\n{cleaned_out[:16000]}\n\nProvide the verified, final answer:"
                            verified = call_nvidia_nim(state, role, audit_sys, audit_usr, temp=0.1, return_meta=False, _skip_verify=True)
                            if verified and len(verified.strip()) > 20:
                                cleaned_out = verified.strip()
                        except Exception:
                            pass
                    return (cleaned_out, fin_reason) if return_meta else cleaned_out
                elif resp.status_code in (401, 403):
                    console.print(f"  [bold bright_red]└─ [AUTH ERROR] {provider.upper()} key rejected (HTTP {resp.status_code}). Switching...[/]")
                    break
                elif resp.status_code == 429 and retry_pass == 0:
                    try:
                        wait_s = min(max(int(float(resp.headers.get("Retry-After", "4"))), 2), 12)
                    except Exception:
                        wait_s = 4
                    console.print(f"  [bright_yellow]└─ [RATE LIMIT 429] {provider.upper()} pausing {wait_s}s...[/]")
                    time.sleep(wait_s); continue
                elif resp.status_code in (502, 503, 504) and retry_pass == 0:
                    time.sleep(2.5); continue
                elif resp.status_code == 400 and retry_pass == 0:
                    if len(cur_usr) > 30000:
                        cur_usr = cur_usr[:30000]
                    continue
                else:
                    console.print(f"  [bright_yellow]└─ [FALLBACK] {provider.upper()}/{rx_escape(model_id)} HTTP {resp.status_code}. Switching...[/]")
                    break
            except Exception as e:
                if retry_pass == 0 and "timed out" not in str(e).lower():
                    time.sleep(2.0); continue
                console.print(f"  [bright_yellow]└─ [FALLBACK] {provider.upper()}/{rx_escape(model_id)} error ({rx_escape(str(e)[:70])}). Switching...[/]")
                break
    raise RuntimeError("All candidate endpoints failed. Check `/models` or `/key`.")

def execute_web_search(query: str, max_results: int = 6) -> tuple[bool, str]:
    if DDGS is None: return False, "SEARCH_UNAVAILABLE: ddgs module missing."
    clean_q = sanitize_utf8(query).strip()[:300]
    if not clean_q: return False, "SEARCH_UNAVAILABLE: empty query."
    for attempt, backend in enumerate(("auto", "html", "lite")):
        results_out = []
        try:
            with DDGS() as ddgs:
                try: gen = ddgs.text(clean_q, max_results=max_results, backend=backend)
                except TypeError: gen = ddgs.text(clean_q, max_results=max_results)
                for r in gen:
                    results_out.append(f"TITLE: {r.get('title','')}\nURL: {r.get('href','')}\nSNIPPET: {r.get('body','')}\n")
            if results_out: return True, "\n---\n".join(results_out)
        except Exception: time.sleep(1.0 + attempt)
    return False, "SEARCH_UNAVAILABLE: Live search rate-limited. Rely on verified standard library specifications."

def resolve_safe_path(state: SolyNetState, rel_path: str) -> Path:
    clean_rel = re.sub(r"[\x00-\x1f]", "", rel_path).strip().lstrip("/")
    if not clean_rel or clean_rel in (".", ".."):
        raise PermissionError(f"Invalid target file path: '{rel_path}'")
    root_resolved = state.project_dir.resolve()
    target = (root_resolved / clean_rel).resolve()
    if state.sandbox_locked and not target.is_relative_to(root_resolved):
        raise PermissionError(f"Sandbox blocked path outside workspace: {target}")
    return target

def show_git_diff(old_text: str, new_text: str, filename: str):
    diff = list(difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), fromfile=f"a/{filename}", tofile=f"b/{filename}", lineterm=""))
    if diff:
        diff_str = "\n".join(diff[:55]) + (f"\n... (+{len(diff)-55} more lines)" if len(diff) > 55 else "")
        console.print(Syntax(diff_str, "diff", theme="monokai", background_color="default"))

def clean_extracted_code(code_val: str, path_val: str) -> str:
    if code_val.startswith("\r\n"): code_val = code_val[2:]
    elif code_val.startswith("\n"): code_val = code_val[1:]
    if not path_val.lower().endswith((".md", ".markdown", ".mdx")):
        stripped = code_val.strip()
        if stripped.startswith("```") and stripped.endswith("```"):
            lines = stripped.splitlines()
            if len(lines) >= 2 and sum(1 for ln in lines if ln.strip().startswith("```")) == 2:
                code_val = "\n".join(lines[1:-1])
    if code_val and not code_val.endswith("\n"): code_val += "\n"
    return code_val

def parse_engineer_tags(raw_output: str) -> dict:
    summary_m = re.search(r"<solynet_summary>(.*?)</solynet_summary>", raw_output, re.DOTALL | re.IGNORECASE)
    ask_m = re.search(r"<solynet_search>(.*?)</solynet_search>", raw_output, re.DOTALL | re.IGNORECASE)
    write_open_re = re.compile(r"<solynet_write\s+[^>]*?path=[\"\']([^\"\']+)[\"\'][^>]*?>", re.IGNORECASE)
    write_close_line_re = re.compile(r"^\s*</solynet_write>\s*$", re.IGNORECASE | re.MULTILINE)
    delete_re = re.compile(r"<solynet_delete\s+[^>]*?path=[\"\']([^\"\']+)[\"\'][^>]*?/?>", re.IGNORECASE)
    bash_re = re.compile(r"<solynet_bash>(.*?)</solynet_bash>", re.DOTALL | re.IGNORECASE)

    actions, truncated_write, pos, n = [], False, 0, len(raw_output)
    while pos < n:
        m_w, m_d, m_b = write_open_re.search(raw_output, pos), delete_re.search(raw_output, pos), bash_re.search(raw_output, pos)
        candidates = [m for m in (m_w, m_d, m_b) if m is not None]
        if not candidates: break
        first = min(candidates, key=lambda x: x.start())
        if first is m_d:
            actions.append({"action": "DELETE", "path": m_d.group(1).strip()}); pos = m_d.end()
        elif first is m_b:
            cmd_val = m_b.group(1).strip()
            if cmd_val: actions.append({"action": "BASH", "command": cmd_val})
            pos = m_b.end()
        elif first is m_w:
            p_val, body_start = m_w.group(1).strip(), m_w.end()
            close_m = write_close_line_re.search(raw_output[body_start:]) or re.search(r"</solynet_write>\s*(?=<solynet_|\Z)", raw_output[body_start:], re.IGNORECASE)
            if close_m:
                raw_body = raw_output[body_start:body_start + close_m.start()]
                actions.append({"action": "WRITE", "path": p_val, "content": clean_extracted_code(raw_body, p_val)})
                pos = body_start + close_m.end()
            else:
                truncated_write = True; break
    return {"summary": summary_m.group(1).strip() if summary_m else "Executed workspace actions.", "ask_search": ask_m.group(1).strip() if ask_m else None, "actions": actions, "truncated": truncated_write}

def ensure_project_venv(project_dir: Path) -> Path:
    p_venv = project_dir / ".venv"
    if not (p_venv / "bin" / "pip").exists():
        try:
            if p_venv.exists(): shutil.rmtree(p_venv, ignore_errors=True)
            subprocess.run(["/usr/bin/python3", "-m", "venv", str(p_venv)], cwd=str(project_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
        except Exception: pass
    return p_venv

def build_isolated_env(project_dir: Path, needs_venv: bool = True, extra_env: dict | None = None) -> dict:
    env = os.environ.copy()
    env.update({"DEBIAN_FRONTEND": "noninteractive", "CI": "true", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PYTHONDONTWRITEBYTECODE": "1", "GIT_TERMINAL_PROMPT": "0"})
    env.pop("PYTHONHOME", None)
    solynet_venv_bin = str((BASE_DIR / ".venv" / "bin").resolve())
    path_parts = [p for p in env.get("PATH", "").split(os.pathsep) if os.path.abspath(p) != solynet_venv_bin]
    if needs_venv:
        p_venv = ensure_project_venv(project_dir)
        if (p_venv / "bin").exists():
            path_parts.insert(0, str((p_venv / "bin").resolve()))
            env["VIRTUAL_ENV"] = str(p_venv.resolve())
    env["PATH"] = os.pathsep.join(path_parts)
    if extra_env: env.update(extra_env)
    return env

def run_isolated_bash(command: str, cwd: Path, timeout_sec: int = 45, max_output_bytes: int = 524288, extra_env: dict | None = None) -> tuple[int, str, float, bool]:
    needs_py = any(k in command for k in ("python", "pip", "pytest", "uvicorn", "flask", "django", "poetry"))
    env = build_isolated_env(cwd, needs_venv=needs_py, extra_env=extra_env)
    start = time.time()
    proc = subprocess.Popen(command, shell=True, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True)
    sel = selectors.DefaultSelector()
    for pipe, label in ((proc.stdout, "stdout"), (proc.stderr, "stderr")):
        if pipe:
            os.set_blocking(pipe.fileno(), False)
            sel.register(pipe, selectors.EVENT_READ, label)
    out_chunks, err_chunks, total_bytes, timed_out, overflowed = [], [], 0, False, False
    try:
        while sel.get_map():
            if time.time() - start >= timeout_sec: timed_out = True; break
            events = sel.select(timeout=90.2)
            for key, _ in events:
                try: data = os.read(key.fd, 8192)
                except BlockingIOError: continue
                except OSError: data = b""
                if not data:
                    try: sel.unregister(key.fileobj)
                    except Exception: pass
                    continue
                total_bytes += len(data)
                (out_chunks if key.data == "stdout" else err_chunks).append(data)
                if total_bytes >= max_output_bytes: overflowed = True; break
            if overflowed or (proc.poll() is not None and not events): break
        if not (timed_out or overflowed):
            try: proc.wait(timeout=90.0)
            except subprocess.TimeoutExpired: timed_out = True
    finally:
        try: sel.close()
        except Exception: pass
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM); time.sleep(0.05); os.killpg(pgid, signal.SIGKILL)
        except Exception: pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe:
                try: pipe.close()
                except Exception: pass
    dur = round(time.time() - start, 2)
    combined = sanitize_utf8((b"".join(out_chunks).decode("utf-8", "replace") + "\n" + b"".join(err_chunks).decode("utf-8", "replace")).strip())
    if overflowed: combined += "\n...[OUTPUT CAPPED AT 512KB]..."
    if timed_out: return -1, combined + "\n[Timed out after 45s]", dur, True
    return (proc.returncode if proc.returncode is not None else -1), combined, dur, False

def prune_empty_parents(deleted_path: Path, stop_root: Path):
    curr, stop_res = deleted_path.parent, stop_root.resolve()
    while curr != stop_res and curr.is_relative_to(stop_res):
        try:
            if curr.exists() and not any(curr.iterdir()): curr.rmdir(); curr = curr.parent
            else: break
        except Exception: break

def execute_coder_actions(state: SolyNetState, actions: list) -> tuple[bool, str]:
    ensure_project_gitignore(state.project_dir)
    tree = Tree(f"[bold bright_green]EXECUTION PIPELINE :: {rx_escape(state.project_name)}[/]")
    completed_ledger, failed_ledger, all_ok = [], [], True
    for act in actions:
        atype, path_str, content, command = act.get("action", "").upper(), act.get("path", ""), act.get("content", ""), act.get("command", "")
        try:
            if atype == "WRITE":
                target = resolve_safe_path(state, path_str)
                if target.exists() and target.is_dir(): raise IsADirectoryError(f"'{path_str}' is a directory.")
                target.parent.mkdir(parents=True, exist_ok=True)
                old_c = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""
                target.write_text(sanitize_utf8(content), encoding="utf-8")
                if path_str.endswith(".sh") or content.startswith("#!"): os.chmod(target, 0o755)
                lc = len(content.splitlines())
                tree.add(f"[bright_green][WRITE][/] [bold white]{rx_escape(path_str)}[/] [dim]({lc} lines) ✓[/]")
                if old_c and old_c != content: show_git_diff(old_c, content, path_str)
                completed_ledger.append(f"[OK] WRITE {path_str} ({lc} lines)")
            elif atype == "DELETE":
                target = resolve_safe_path(state, path_str)
                if target == state.project_dir.resolve(): raise PermissionError("Cannot delete project root.")
                if target.exists():
                    shutil.rmtree(target) if target.is_dir() else target.unlink()
                    prune_empty_parents(target, state.project_dir)
                    tree.add(f"[bright_red][DELETE][/] [bold white]{rx_escape(path_str)}[/] ✓")
                    completed_ledger.append(f"[OK] DELETE {path_str}")
            elif atype == "BASH":
                if state.sandbox_locked and any(p.search(command) for p in DESTRUCTIVE_BASH_PATTERNS):
                    raise PermissionError(f"Sandbox blocked destructive command: {command}")
                rc, out_c, dur, t_out = run_isolated_bash(command, state.project_dir, timeout_sec=45)
                if t_out or rc != 0:
                    all_ok = False
                    lbl = "TIMEOUT 45s" if t_out else f"EXIT {rc} ({dur}s)"
                    tree.add(f"[bright_red][BASH][/] [white]{rx_escape(command)}[/] -> [bold bright_red]{lbl} ✗[/]")
                    if out_c: console.print(Panel(rx_escape(out_c[:1800]), title=f"STDERR :: {rx_escape(command[:60])}", border_style="bright_red"))
                    failed_ledger.append(f"[FAILED {lbl}] BASH `{command}`:\n{out_c[:2500]}")
                else:
                    tree.add(f"[bright_cyan][BASH][/] [white]{rx_escape(command)}[/] -> [bright_green]EXIT 0 ({dur}s) ✓[/]")
                    if out_c: console.print(Panel(rx_escape(out_c[:1200]), title=f"STDOUT :: {rx_escape(command[:60])}", border_style="bright_black"))
                    completed_ledger.append(f"[OK] BASH `{command}`:\n{out_c[:1200]}")
        except Exception as e:
            all_ok = False
            tree.add(f"[bold bright_red][ERROR][/] {rx_escape(atype)} -> {rx_escape(str(e))}")
            failed_ledger.append(f"[EXCEPTION] {atype} {path_str or command}: {e}")
    console.print(tree)
    return all_ok, "COMPLETED ON DISK:\n" + ("\n".join(completed_ledger) or "None") + "\n\nFAILED TO FIX:\n" + ("\n\n".join(failed_ledger) or "None")

ZERO_YAP_RULES = "CRITICAL DIRECTIVE: ZERO AI SLOP. No greetings or filler. Output dense technical architecture, exact facts, and execution blocks only."

def extract_tag(text: str, tag: str, default: str = "") -> str:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.IGNORECASE | re.DOTALL)
    return m.group(1).strip() if m else default

def run_autonomous_relay(state: SolyNetState, user_prompt: str):
    mem = state.read_memory()
    files_snapshot = state.get_file_tree_summary()
    rolling_chat = state.format_rolling_chat_context(mem["threads"].get(state.chat_thread, []))
    turn_recorded, latest_summary = False, "Interrupted."

    def record_turn(summary_text: str):
        nonlocal turn_recorded
        if not turn_recorded:
            turn_recorded = True
            state.update_memory_atomic(lambda m: m["threads"].setdefault(state.chat_thread, []).append({"timestamp": datetime.now().isoformat(), "user": user_prompt, "result": summary_text[:1000]}))

    try:
        if state.mode in ("AUTO", "PLAN"):
            planner_sys = f"{ZERO_YAP_RULES}\nYou are SOLYNET ARCHITECT on Pop!_OS Linux. Respond using exact XML tags:\n<needs_search>true or false</needs_search>\n<search_query>query if needed</search_query>\n<needs_coding>true if files should be created/edited/tested, false if pure question</needs_coding>\n<blueprint>\nFile structure, architecture, or direct technical answer.\n</blueprint>"
            raw_plan = call_nvidia_nim(state, "planner", planner_sys, f"FILES:\n{files_snapshot}\n\nCHAT:\n{rolling_chat}\n\nPROMPT:\n{user_prompt}")
            needs_search = "true" in extract_tag(raw_plan, "needs_search", "false").lower()
            search_query = extract_tag(raw_plan, "search_query", "")
            needs_coding = "false" not in extract_tag(raw_plan, "needs_coding", "true").lower()
            blueprint = extract_tag(raw_plan, "blueprint", raw_plan)
            latest_summary = blueprint[:800]
            state.update_memory_atomic(lambda m: m.__setitem__("architecture_plan", blueprint))
            print_crush_block(Markdown(blueprint), label="architect · research", bar_hex="#be123c", meta=f"{state.last_latency_ms}ms")
            if state.mode == "PLAN" or (not needs_search and not needs_coding):
                record_turn(blueprint); return
        else:
            needs_search, search_query, needs_coding = (state.mode == "SEARCH"), user_prompt, (state.mode == "CODER")

        if needs_search or state.mode == "SEARCH":
            q = search_query or user_prompt
            console.print(f"  [bright_cyan]├─ [RECON] Live web search:[/] [bold white]{rx_escape(q)}[/]")
            _, raw_web = execute_web_search(q)
            search_notes = call_nvidia_nim(state, "search", "You are a web search summarizer. Output ONLY 4-6 concise Markdown bullet points answering the search query from the provided web snippets, plus source URLs. NEVER write code, NEVER output JSON, and NEVER output {\"tool\": ...} calls.", f"SEARCH QUERY: {q}\n\nWEB RESULTS:\n{raw_web}", temp=0.1)
            latest_summary = search_notes[:800]
            state.update_memory_atomic(lambda m: m["research_notes"].append({"timestamp": datetime.now().isoformat(), "query": q, "synthesis": search_notes}))
            print_crush_block(Markdown(search_notes), label="recon · web summary", bar_hex="#dc2626", meta=f"{state.last_latency_ms}ms")
            if state.mode == "SEARCH" or not needs_coding:
                record_turn(search_notes); return

        if needs_coding or state.mode in ("AUTO", "CODER"):
            state.create_pre_flight_snapshot()
            coder_sys = (
                f"{ZERO_YAP_RULES}\nYou are SOLYNET ENGINEER on Pop!_OS Linux (.venv active). Emit ONLY these XML tags in chronological order:\n"
                "<solynet_summary>1-line summary</solynet_summary>\n<solynet_write path=\"rel/path.py\">\n# Full code\n</solynet_write>\n"
                "<solynet_delete path=\"old.py\" />\n<solynet_bash>python3 -m py_compile rel/path.py</solynet_bash>\n"
                "Place `</solynet_write>` on its own new line. If you need a web search, emit `<solynet_search>query</solynet_search>`. Never run blocking servers in `<solynet_bash>`."
            )
            feedback_log, used_search, retried_tags, attempt, passes = "", False, False, 1, 0
            while attempt <= 3 and passes < 5:
                passes += 1
                mf = state.read_memory()
                res_txt = "\n---\n".join([r["synthesis"] for r in mf["research_notes"][-3:]]) if mf["research_notes"] else "None"
                c_user = f"CHAT:\n{rolling_chat}\n\nPROMPT: {user_prompt}\n\nBLUEPRINT:\n{mf.get('architecture_plan','')}\n\nINTEL:\n{res_txt}\n\nCODE ON DISK:\n{state.read_workspace_code_snapshot()}\n\nLEDGER (Pass {attempt}/3):\n{feedback_log or 'Initial pass'}"
                console.print("  [bright_green]├─ [ENGINEER] Generating & verifying code...[/]")
                raw_coder, fin_reason = call_nvidia_nim(state, "coder", coder_sys, c_user, return_meta=True)
                parsed = parse_engineer_tags(raw_coder)
                latest_summary = parsed["summary"]
                if parsed["ask_search"] and not used_search:
                    used_search, ask_q = True, parsed["ask_search"]
                    console.print(f"  [bright_yellow]├─ [RELAY] Recon lookup:[/] {rx_escape(ask_q)}")
                    _, w_raw = execute_web_search(ask_q)
                    f_notes = call_nvidia_nim(state, "search", ZERO_YAP_RULES, f"Fix for: {ask_q}\n\n{w_raw}")
                    state.update_memory_atomic(lambda m: m["research_notes"].append({"timestamp": datetime.now().isoformat(), "query": ask_q, "synthesis": f_notes}))
                    if not parsed["actions"]: feedback_log = f"Search done for '{ask_q}'. Emit <solynet_write> tags."; continue
                if parsed["truncated"] or fin_reason == "length":
                    if parsed["actions"]: execute_coder_actions(state, parsed["actions"])
                    feedback_log = "Previous response truncated at max_tokens. Emit remaining files now."; attempt += 1; continue
                if not parsed["actions"]:
                    if needs_coding and not retried_tags:
                        retried_tags = True; feedback_log = "ERROR: Emit <solynet_write path=\"...\"> tags so files are written to disk!"; continue
                    print_crush_block(Markdown(raw_coder), label="engineer · output", bar_hex="#dc2626", meta=f"{state.last_latency_ms}ms"); break
                ok, logs = execute_coder_actions(state, parsed["actions"])
                if ok:
                    console.print(f"  [bold bright_green]└─ [VERIFIED] {rx_escape(latest_summary)} [dim](Type /undo to revert)[/][/]"); break
                elif attempt < 3:
                    console.print(f"  [bold bright_yellow]└─ [SELF-HEAL] Feeding errors back to Engineer (Pass {attempt+1}/3)...[/]"); feedback_log = logs
                attempt += 1
            record_turn(latest_summary)
    finally:
        if not turn_recorded: record_turn(f"[Partial] {latest_summary}")

def create_or_resolve_github_repo(state: SolyNetState, arg_str: str) -> tuple[bool, str, bool]:
    tokens, force_push = [], False
    for t in arg_str.strip().split():
        if t.lower() in ("--force", "-f", "force"): force_push = True
        else: tokens.append(t)
    clean_arg = " ".join(tokens).strip()
    if clean_arg.startswith(("http://", "https://", "git@", "ssh://")): return True, clean_arg, force_push
    is_private, repo_name = False, state.project_name
    for tp in tokens:
        if tp.lower() in ("private", "--private", "-p"): is_private = True
        elif tp.lower() in ("public", "--public"): is_private = False
        elif "/" in tp and not tp.startswith("-"): return True, f"https://github.com/{tp.strip('/')}.git", force_push
        else:
            cr = "".join(c for c in tp if c.isalnum() or c in ("-", "_", ".")).strip()
            if cr: repo_name = cr
    if not state.github_token and not state.configure_github_auth():
        return False, "Run `/ghauth` or pass an SSH URL `/github git@github.com:user/repo.git`.", force_push
    headers = {"Authorization": f"Bearer {state.github_token}", "Accept": "application/vnd.github+json"}
    try:
        if not state.github_user:
            ru = requests.get("https://api.github.com/user", headers=headers, timeout=90)
            if ru.status_code == 200: state.github_user = ru.json().get("login", ""); state.save_config()
        rc = requests.get(f"https://api.github.com/repos/{state.github_user}/{repo_name}", headers=headers, timeout=90)
        if rc.status_code == 200: return True, (rc.json().get("clone_url") or f"https://github.com/{state.github_user}/{repo_name}.git"), force_push
        cr_resp = requests.post("https://api.github.com/user/repos", headers=headers, json={"name": repo_name, "private": is_private, "auto_init": False}, timeout=90)
        if cr_resp.status_code in (200, 201):
            cu = cr_resp.json().get("clone_url") or f"https://github.com/{state.github_user}/{repo_name}.git"
            console.print(f"  [bright_green]├─ [GITHUB API] Created repository:[/] [bold white]{rx_escape(cu)}[/]")
            return True, cu, force_push
        return False, f"GitHub API HTTP {cr_resp.status_code}: {cr_resp.json().get('message','')}", force_push
    except Exception as e: return False, f"GitHub API error: {e}", force_push

def push_project_to_github(state: SolyNetState, raw_arg: str = ""):
    ensure_project_gitignore(state.project_dir)
    rc_u, ex_orig, _, _ = run_isolated_bash("git remote get-url origin", state.project_dir, timeout_sec=10)
    target_url = ex_orig.strip() if (rc_u == 0 and ex_orig.strip()) else ""
    force_push = "--force" in raw_arg.split() or "-f" in raw_arg.split()
    clean_arg = " ".join([w for w in raw_arg.split() if w not in ("--force", "-f", "force")]).strip()
    if clean_arg or not target_url:
        ok, res, force_push = create_or_resolve_github_repo(state, raw_arg)
        if not ok: console.print(f"  [bold bright_red]└─ [GITHUB ABORT] {rx_escape(res)}[/]"); return
        target_url = res
    tree = Tree(f"[bold bright_cyan]GIT PIPELINE :: {rx_escape(state.project_name)}[/]")
    if not (state.project_dir / ".git").exists():
        run_isolated_bash("git init", state.project_dir, timeout_sec=15); tree.add("[white]git init[/] -> [bright_green]OK ✓[/]")
    rc_n, out_n, _, _ = run_isolated_bash("git config user.name", state.project_dir, timeout_sec=10)
    if rc_n != 0 or not out_n.strip():
        an = state.github_user or "SolyNet"
        run_isolated_bash(f"git config user.name {shlex.quote(an)}", state.project_dir, timeout_sec=10)
        run_isolated_bash(f"git config user.email {shlex.quote(an + '@users.noreply.github.com')}", state.project_dir, timeout_sec=10)
    run_isolated_bash("git rm -r --cached .solynet_memory.json .solynet_archive.jsonl .solynet_snapshots 2>/dev/null || true", state.project_dir, timeout_sec=10)
    run_isolated_bash("git add .", state.project_dir, timeout_sec=25)
    run_isolated_bash(f'git commit --allow-empty -m "SolyNet build: {state.project_name}"', state.project_dir, timeout_sec=25)
    run_isolated_bash("git branch -M main", state.project_dir, timeout_sec=10)
    if target_url:
        run_isolated_bash("git remote remove origin 2>/dev/null || true", state.project_dir, timeout_sec=10)
        run_isolated_bash(f"git remote add origin {shlex.quote(target_url)}", state.project_dir, timeout_sec=10)
        if target_url.startswith("https://github.com") and not state.github_token: state.configure_github_auth()
        auth_env = None
        if target_url.startswith("https://") and state.github_token:
            b64 = base64.b64encode(f"x-access-token:{state.github_token}".encode()).decode("ascii")
            auth_env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": f"Authorization: Basic {b64}"}
        p_cmd = f"git push {'--force ' if force_push else ''}-u origin main"
        rc_p, out_p, _, _ = run_isolated_bash(p_cmd, state.project_dir, timeout_sec=45, extra_env=auth_env)
        if rc_p != 0 and ("fetch first" in out_p.lower() or "non-fast-forward" in out_p.lower()) and not force_push:
            run_isolated_bash("git pull --rebase --allow-unrelated-histories origin main", state.project_dir, timeout_sec=35, extra_env=auth_env)
            rc_p, out_p, _, _ = run_isolated_bash(p_cmd, state.project_dir, timeout_sec=45, extra_env=auth_env)
        if state.github_token: out_p = out_p.replace(state.github_token, "***")
        tree.add(f"[white]{rx_escape(p_cmd)}[/] -> " + ("[bold bright_green]PUSHED TO GITHUB ✓[/]" if rc_p == 0 else f"[bold bright_red]FAILED ({rx_escape(out_p[:140])})[/]"))
    console.print(tree)

def export_clean_project(state: SolyNetState, dest_path: str):
    target = (Path(dest_path).expanduser().resolve() / state.project_name).resolve()
    proj_res = state.project_dir.resolve()
    if target == proj_res or target.is_relative_to(proj_res) or proj_res.is_relative_to(target):
        console.print("  [bold bright_red]└─ [ERROR] Cannot export inside active workspace.[/]"); return
    if target.exists(): shutil.rmtree(target)
    shutil.copytree(proj_res, target, symlinks=True, ignore_dangling_symlinks=True, ignore=shutil.ignore_patterns(".solynet_*", ".tmp_*", "__pycache__", ".venv"))
    console.print(f"  [bold bright_green]└─ [EXPORTED] Clean project extracted to:[/] [white]{rx_escape(str(target))}[/]")

def print_help():
    t = Table(title="SOLYNET COMMAND MATRIX", box=box.SIMPLE_HEAVY, border_style="bright_black")
    t.add_column("Command", style="bold bright_cyan"); t.add_column("Action", style="white")
    for c, a in [("/project <name> | /projects", "Switch/create project or list projects"), ("/delproject <name>", "Delete non-active project"), ("/chat <name> | /chats", "Switch/create chat thread or list threads"), ("/history | /clear", "View or clear thread history"), ("/auto | /plan | /search | /coder", "Switch execution mode"), ("/undo", "Rollback files to pre-prompt snapshot"), ("/files | /cat <file>", "View file tree or syntax-highlighted file"), ("!<cmd>", "Run direct shell command in project .venv"), ("/github [private|--force|url]", "Auto-create GitHub repo & push"), ("/ghauth [token]", "Save GitHub Personal Access Token"), ("/export <dir>", "Extract pure project folder"), ("/models | /swap <role> <id>", "View or swap NVIDIA NIM models"), ("/key | /unlock | /lock | /exit", "Update NVAPI key, sandbox, or exit")]:
        t.add_row(c, a)
    console.print(t)

def main():
    state = SolyNetState()
    kb = KeyBindings()
    modes_cycle = ["AUTO", "SEARCH", "PLAN", "CODER"]

    @kb.add("enter")
    def _(e):
        e.current_buffer.validate_and_handle()

    @kb.add("escape", "enter")
    def _(e):
        e.current_buffer.insert_text("\n")

    @kb.add("c-t")
    @kb.add("tab")
    def _(e):
        if not e.current_buffer.text.strip():
            idx = modes_cycle.index(state.mode) if state.mode in modes_cycle else 0
            state.mode = modes_cycle[(idx + 1) % len(modes_cycle)]
            state.save_config()
            e.app.exit(result="__TAB_SWITCH__")
        else:
            e.current_buffer.insert_text("    ")

    def get_bottom_toolbar():
        ws = state.project_name if state.project_name != "default_project" else "global"
        return [
            ("class:tb_dim", "  tab "), ("class:tb_act", f"{state.mode.lower()}   "),
            ("class:tb_dim", "/search "), ("class:tb_txt", "web   "),
            ("class:tb_dim", "/plan "), ("class:tb_txt", "research   "),
            ("class:tb_dim", "/coder "), ("class:tb_txt", "build   "),
            ("class:tb_dim", "/notes   "),
            ("class:tb_dim", f"{ws}#{state.chat_thread}   "),
            ("class:tb_dim", "ctrl+d "), ("class:tb_txt", "quit")
        ]

    session = PromptSession(
        history=FileHistory(str(BASE_DIR / ".prompt_history")),
        key_bindings=kb,
        multiline=True,
        bottom_toolbar=get_bottom_toolbar
    )

    console.clear()
    render_hud(state, full_dashboard=True)

    while True:
        try:
            bar_colors = {"AUTO": "#dc2626", "SEARCH": "#9f1239", "PLAN": "#881337", "CODER": "#b91c1c"}
            active_c = bar_colors.get(state.mode, "#dc2626")
            pt_style = PtStyle.from_dict({
                "sigil": "bold #7f1d1d",
                "prompt": f"bold {active_c}",
                "bottom-toolbar": "bg:#08080a #a1a1aa",
                "tb_act": f"bg:#050505 {active_c} bold",
                "tb_txt": "bg:#08080a #d4d4d8",
                "tb_dim": "bg:#08080a #71717a"
            })
            prompt_tokens = [
                ("class:sigil", "  ⸸ "),
                ("class:prompt", "> ")
            ]
            raw_in = session.prompt(prompt_tokens, style=pt_style)
            if raw_in == "__TAB_SWITCH__":
                console.clear()
                render_hud(state, full_dashboard=True)
                continue
            user_in = sanitize_utf8(raw_in).strip()
            if not user_in:
                continue
            if user_in.startswith("!"):
                if user_in[1:].strip():
                    subprocess.run(user_in[1:].strip(), shell=True, cwd=str(state.project_dir), env=build_isolated_env(state.project_dir, True))
                continue
            if user_in.startswith("/"):
                try:
                    parts = shlex.split(user_in)
                except ValueError:
                    parts = user_in.split()
                cmd = parts[0].lower()
                if cmd in ("/exit", "/quit"):
                    state.save_config()
                    break
                elif cmd == "/help":
                    print_help()
                elif cmd == "/dash":
                    console.clear()
                    render_hud(state, full_dashboard=True)
                elif cmd == "/notes":
                    notes = state.read_memory().get("research_notes", [])
                    if not notes:
                        console.print("  [#52525b]┃ no saved research notes yet.[/]")
                    else:
                        for i, n in enumerate(notes[-5:], 1):
                            print_crush_block(Markdown(n.get("synthesis", "")), label=f"note #{i} · {rx_escape(n.get('query', ''))}", bar_hex="#9f1239")
                elif cmd == "/key":
                    state.api_key = state.load_or_prompt_api_key(True)
                    state.sync_live_catalog()
                elif cmd == "/ghauth":
                    if state.configure_github_auth(parts[1] if len(parts) > 1 else ""):
                        render_hud(state, full_dashboard=False)
                elif cmd in ("/auto", "/plan", "/search", "/coder"):
                    state.mode = cmd[1:].upper()
                    state.save_config()
                    render_hud(state, full_dashboard=False)
                elif cmd == "/project" and len(parts) > 1:
                    if state.switch_project(parts[1]):
                        render_hud(state, full_dashboard=False)
                elif cmd == "/projects":
                    projs = ", ".join([p.name for p in sorted(WORKSPACE_ROOT.iterdir()) if p.is_dir()]) or "none"
                    print_crush_block(rx_escape(projs), label="workspaces", bar_hex="#dc2626")
                elif cmd == "/delproject" and len(parts) > 1:
                    td = (WORKSPACE_ROOT / parts[1].strip()).resolve()
                    if parts[1].strip() != state.project_name and td.exists() and td.parent == WORKSPACE_ROOT.resolve():
                        shutil.rmtree(td)
                        console.print("  [#a1a1aa]⸸ deleted workspace.[/]")
                elif cmd == "/chat" and len(parts) > 1:
                    if state.switch_chat_thread(parts[1]):
                        render_hud(state, full_dashboard=False)
                elif cmd == "/chats":
                    mem = state.read_memory()
                    t_list = "\n".join([f"{'⸸' if k==state.chat_thread else '·'} {rx_escape(k)} ({len(v)} turns)" for k, v in mem["threads"].items()])
                    print_crush_block(t_list, label="threads", bar_hex="#dc2626")
                elif cmd == "/history":
                    hist = state.read_memory()["threads"].get(state.chat_thread, [])
                    h_txt = "\n\n".join([f"[#dc2626]>[/] {rx_escape(h.get('user',''))}\n[#71717a]⸸[/] {rx_escape(h.get('result',''))}" for h in hist[-20:]]) or "(empty)"
                    print_crush_block(h_txt, label="history", bar_hex="#52525b")
                elif cmd == "/undo":
                    ok, msg = state.restore_pre_flight_snapshot()
                    console.print(f"  [{'#a1a1aa' if ok else '#dc2626'}]⸸ {rx_escape(msg)}[/]")
                elif cmd == "/cat" and len(parts) > 1:
                    try:
                        tf = resolve_safe_path(state, parts[1])
                        if tf.is_file():
                            print_crush_block(Syntax(tf.read_text("utf-8", "replace"), tf.suffix.lstrip(".") or "text", theme="monokai", line_numbers=True), label=rx_escape(parts[1]), bar_hex="#b91c1c")
                        else:
                            console.print("  [#dc2626]┃ file not found.[/]")
                    except Exception as e:
                        console.print(f"  [#dc2626]┃ {rx_escape(str(e))}[/]")
                elif cmd in ("/unlock", "/lock"):
                    state.sandbox_locked = (cmd == "/lock")
                    render_hud(state, full_dashboard=False)
                elif cmd == "/clear":
                    state.update_memory_atomic(lambda m: m["threads"].__setitem__(state.chat_thread, []))
                    console.clear()
                    render_hud(state, full_dashboard=True)
                elif cmd == "/files":
                    print_crush_block(rx_escape(state.get_file_tree_summary()), label=f"files · {rx_escape(state.project_name)}", bar_hex="#b91c1c")
                elif cmd == "/github":
                    push_project_to_github(state, " ".join(parts[1:]))
                elif cmd == "/export" and len(parts) > 1:
                    export_clean_project(state, " ".join(parts[1:]))
                elif cmd == "/swap" and len(parts) >= 3 and parts[1].lower() in MODELS:
                    r, nm = parts[1].lower(), parts[2].strip()
                    if nm in MODELS[r]["candidates"]:
                        MODELS[r]["candidates"].remove(nm)
                    MODELS[r]["candidates"].insert(0, nm)
                    state.custom_models[r] = nm
                    state.save_config()
                    console.print(f"  [#a1a1aa]⸸ swapped {rx_escape(r)} primary to {rx_escape(nm)}[/]")
                elif cmd == "/models":
                    state.sync_live_catalog()
                    m_txt = "\n".join([f"[#e4e4e7]{r}[/]: {rx_escape(c['candidates'][0])} [#52525b](fallback: {rx_escape(c['candidates'][1] if len(c['candidates'])>1 else 'none')})[/]" for r, c in MODELS.items()])
                    print_crush_block(m_txt, label="models", bar_hex="#dc2626")
                else:
                    console.print("  [#dc2626]┃ unknown command. type /help[/]")
                continue
            run_autonomous_relay(state, user_in)
            render_hud(state, full_dashboard=False)
        except KeyboardInterrupt:
            console.print("\n  [#52525b]┃ interrupted. type /exit or ctrl+d to quit.[/]")
        except EOFError:
            state.save_config()
            break
        except Exception as e:
            console.print(f"  [#dc2626]┃ error: {rx_escape(str(e))}[/]")


if __name__ == "__main__":
    main()
