import os
import shutil
import subprocess
from pathlib import Path


def truncate_head_tail(text: str, max_chars: int = 16000) -> str:
    """Keep 40% head + 60% tail so headers, stack traces, and pytest summaries survive."""
    if len(text) <= max_chars:
        return text
    head_n = int(max_chars * 0.40)
    tail_n = max_chars - head_n
    omitted = len(text) - max_chars
    return f"{text[:head_n]}\n\n[OUTPUT TRUNCATED — omitted {omitted} chars]\n\n{text[-tail_n:]}"


def check_bwrap_doctor() -> dict:
    """Diagnose Bubblewrap and Ubuntu/Pop!_OS 24.04 AppArmor 4.0 userns rules."""
    bwrap_bin = shutil.which("bwrap")
    sysctl_p = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    userns_restricted = sysctl_p.read_text().strip() if sysctl_p.exists() else "unknown"

    existing_profiles = []
    aa_dir = Path("/etc/apparmor.d")
    if aa_dir.is_dir():
        for f in sorted(aa_dir.iterdir()):
            if f.is_file():
                try:
                    if "/usr/bin/bwrap" in f.read_text("utf-8", "ignore"):
                        existing_profiles.append(f.name)
                except Exception:
                    pass

    if not bwrap_bin:
        return {
            "ok": False,
            "bwrap": None,
            "userns_restricted": userns_restricted,
            "existing_profiles": existing_profiles,
            "detail": "bwrap not installed. Run: sudo apt install -y bubblewrap",
        }

    try:
        r = subprocess.run(
            [bwrap_bin, "--unshare-user", "--unshare-net", "--ro-bind", "/", "/", "/bin/true"],
            capture_output=True, text=True, timeout=8,
        )
        ok = r.returncode == 0
        detail = "Bubblewrap sandbox operational." if ok else (r.stderr or r.stdout).strip()[:200]
    except Exception as e:
        ok, detail = False, str(e)

    return {
        "ok": ok,
        "bwrap": bwrap_bin,
        "userns_restricted": userns_restricted,
        "existing_profiles": existing_profiles,
        "detail": detail,
    }

_BWRAP_OK: bool | None = None


def build_bwrap_argv(cmd: str, workspace: Path, sandbox_mode: str = "workspace-write", allow_net: bool = False) -> list[str]:
    bwrap = shutil.which("bwrap") or "/usr/bin/bwrap"
    ws = Path(workspace).resolve()
    home = Path.home().resolve()
    venv = home / "solynet" / ".venv"

    argv = [bwrap, "--unshare-all", "--die-with-parent", "--new-session", "--clearenv"]
    if allow_net:
        argv.append("--share-net")

    for sys_dir in ("/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc"):
        if Path(sys_dir).exists():
            argv.extend(["--ro-bind", sys_dir, sys_dir])

    argv.extend(["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"])
    # Mask host $HOME so ~/.ssh and ~/solynet/.providers.json are invisible inside sandbox
    argv.extend(["--tmpfs", str(home)])
    if venv.exists():
        argv.extend(["--ro-bind", str(venv), str(venv)])

    bind_flag = "--ro-bind" if sandbox_mode == "read-only" else "--bind"
    argv.extend([bind_flag, str(ws), str(ws)])
    # Extra guard: if workspace happens to contain .providers.json, mask it with /dev/null
    prov_in_ws = ws / ".providers.json"
    if prov_in_ws.exists():
        argv.extend(["--ro-bind", "/dev/null", str(prov_in_ws)])

    path_val = f"{venv / 'bin'}:/usr/local/bin:/usr/bin:/bin" if venv.exists() else "/usr/local/bin:/usr/bin:/bin"
    argv.extend([
        "--setenv", "PATH", path_val,
        "--setenv", "HOME", "/tmp",
        "--setenv", "LANG", "C.UTF-8",
        "--chdir", str(ws),
        "--", "/bin/bash", "-o", "pipefail", "-c", cmd,
    ])
    return argv


def run_sandboxed(
    cmd: str,
    workspace: Path,
    sandbox_mode: str = "workspace-write",
    allow_net: bool = False,
    timeout: int = 30,
    allow_unsandboxed: bool = False,
) -> dict:
    global _BWRAP_OK
    if _BWRAP_OK is None:
        _BWRAP_OK = check_bwrap_doctor()["ok"]

    ws = Path(workspace).resolve()
    if _BWRAP_OK and sandbox_mode != "danger-full-access":
        argv = build_bwrap_argv(cmd, ws, sandbox_mode=sandbox_mode, allow_net=allow_net)
        mode_tag = "bwrap+net" if allow_net else "bwrap"
    elif allow_unsandboxed or sandbox_mode == "danger-full-access":
        argv = ["/bin/bash", "-o", "pipefail", "-c", cmd]
        mode_tag = "host-pipefail"
    else:
        return {
            "ok": False,
            "sandbox": "blocked",
            "output": "SANDBOX_UNAVAILABLE: Bubblewrap failed preflight. Run /doctor to configure AppArmor 4.0 or approve unsandboxed run.",
        }

    try:
        r = subprocess.run(argv, cwd=str(ws), capture_output=True, text=True, timeout=timeout)
        raw = ((r.stdout or "") + (r.stderr or "")).strip()
        out = truncate_head_tail(raw) if raw else "(no output)"
        return {"ok": r.returncode == 0, "sandbox": mode_tag, "output": f"[{mode_tag}] exit={r.returncode}\n{out}"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "sandbox": mode_tag, "output": f"[{mode_tag}] Command timed out after {timeout}s."}
    except Exception as e:
        return {"ok": False, "sandbox": mode_tag, "output": f"[{mode_tag}] Shell error: {e}"}
