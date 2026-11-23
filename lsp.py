import json
import shutil
import subprocess
import sys
from pathlib import Path


class PythonLSPClient:
    """Minimal synchronous stdio LSP 3.17 client for basedpyright / ty."""
    def __init__(self, root: Path, server: str = "auto"):
        self.root = Path(root).resolve()
        self.server = server
        self.proc: subprocess.Popen | None = None
        self._req_id = 0
        self._opened: dict[str, int] = {}
        self.diagnostics: dict[str, list[dict]] = {}

    def _resolve_cmd(self) -> list[str] | None:
        venv_bin = Path(sys.executable).parent
        order = ["ty", "basedpyright-langserver"] if self.server == "ty" else ["basedpyright-langserver", "ty"]
        for name in order:
            cand = venv_bin / name
            path = str(cand) if cand.exists() else shutil.which(name)
            if path:
                return [path, "server"] if name == "ty" else [path, "--stdio"]
        return None

    def _send(self, payload: dict) -> None:
        assert self.proc and self.proc.stdin
        raw = json.dumps(payload).encode("utf-8")
        hdr = f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
        self.proc.stdin.write(hdr + raw)
        self.proc.stdin.flush()

    def _read_msg(self) -> dict | None:
        assert self.proc and self.proc.stdout
        length = 0
        while True:
            line = self.proc.stdout.readline()
            if not line:
                return None
            if line in (b"\r\n", b"\n"):
                break
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1].strip())
        if length <= 0:
            return None
        return json.loads(self.proc.stdout.read(length).decode("utf-8", "replace"))

    def _request(self, method: str, params: dict) -> dict | list | None:
        self._req_id += 1
        rid = self._req_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            msg = self._read_msg()
            if msg is None:
                return None
            if msg.get("method") == "textDocument/publishDiagnostics":
                p = msg.get("params") or {}
                self.diagnostics[p.get("uri", "")] = p.get("diagnostics") or []
                continue
            if msg.get("id") == rid:
                return msg.get("result")

    def ensure_started(self) -> bool:
        if self.proc and self.proc.poll() is None:
            return True
        cmd = self._resolve_cmd()
        if not cmd:
            return False
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=str(self.root)
        )
        self._request("initialize", {
            "processId": None,
            "rootUri": self.root.as_uri(),
            "capabilities": {"general": {"positionEncodings": ["utf-8", "utf-16"]}, "textDocument": {"publishDiagnostics": {}}},
            "initializationOptions": {
                "python": {"pythonPath": sys.executable},
                "basedpyright": {"analysis": {"diagnosticMode": "openFilesOnly"}},
            },
        })
        self._send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        return True

    def sync_file(self, fp: Path) -> str:
        uri = fp.resolve().as_uri()
        text = fp.read_text("utf-8", "replace")
        if uri not in self._opened:
            self._opened[uri] = 1
            self._send({
                "jsonrpc": "2.0", "method": "textDocument/didOpen",
                "params": {"textDocument": {"uri": uri, "languageId": "python", "version": 1, "text": text}},
            })
        else:
            ver = self._opened[uri] + 1
            self._opened[uri] = ver
            self._send({
                "jsonrpc": "2.0", "method": "textDocument/didChange",
                "params": {"textDocument": {"uri": uri, "version": ver}, "contentChanges": [{"text": text}]},
            })
        return uri

    def _fmt_locs(self, res) -> str:
        if not res:
            return "(no locations found)"
        items = res if isinstance(res, list) else [res]
        out = []
        for loc in items[:30]:
            uri = loc.get("uri") or loc.get("targetUri") or ""
            rng = loc.get("range") or loc.get("targetSelectionRange") or {}
            line = (rng.get("start") or {}).get("line", 0) + 1
            col = (rng.get("start") or {}).get("character", 0) + 1
            rel = uri.replace(self.root.as_uri() + "/", "") if uri.startswith(self.root.as_uri()) else uri
            out.append(f"{rel}:{line}:{col}")
        return "\n".join(out)

    def definition(self, fp: Path, line: int, col: int = 1) -> str:
        if not self.ensure_started():
            return "LSP unavailable (install basedpyright or ty)."
        uri = self.sync_file(fp)
        res = self._request("textDocument/definition", {"textDocument": {"uri": uri}, "position": {"line": max(0, line - 1), "character": max(0, col - 1)}})
        return self._fmt_locs(res)

    def references(self, fp: Path, line: int, col: int = 1) -> str:
        if not self.ensure_started():
            return "LSP unavailable (install basedpyright or ty)."
        uri = self.sync_file(fp)
        res = self._request("textDocument/references", {"textDocument": {"uri": uri}, "position": {"line": max(0, line - 1), "character": max(0, col - 1)}, "context": {"includeDeclaration": True}})
        return self._fmt_locs(res)

    def get_diagnostics(self, fp: Path) -> list[str]:
        if not self.ensure_started():
            return []
        uri = self.sync_file(fp)
        # Trigger a lightweight hover to flush publishDiagnostics notifications
        self._request("textDocument/hover", {"textDocument": {"uri": uri}, "position": {"line": 0, "character": 0}})
        diags = self.diagnostics.get(uri) or []
        return [
            f"L{(d.get('range', {}).get('start', {}).get('line', 0)) + 1}: {d.get('message', '').splitlines()[0]}"
            for d in diags if d.get("severity", 1) <= 2
        ][:15]

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self._request("shutdown", {})
                self._send({"jsonrpc": "2.0", "method": "exit"})
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.terminate()
                except Exception:
                    pass
        self.proc = None
