import time
from pathlib import Path
from textual import events
from textual.message import Message
from textual.widgets import OptionList, TextArea
from textual.widgets.option_list import Option

SLASH_CATALOG = [
    ("/resume", "Search & resume any saved SQLite session (Ctrl+R)"),
    ("/new", "Start a fresh conversation thread"),
    ("/fork", "Branch current conversation into a new session"),
    ("/doctor", "Check Bubblewrap sandbox & AppArmor health"),
    ("/permissions", "Set sandbox (read-only/workspace-write) & approval policy"),
    ("/effort", "Set thinking effort: low | medium | high"),
    ("/key", "Open free API key manager"),
    ("/ping", "Test live latency & HTTP 200 across all 5 providers"),
    ("/repomap", "Show 1,024-token PageRank repository symbol map"),
    ("/memories", "View saved episodic & procedural project memories"),
    ("/skills", "List discovered SKILL.md workflows"),
    ("/init", "Scaffold AGENTS.md in workspace root"),
    ("/compact", "Compress long session into a fresh boundary"),
    ("/copy", "Copy last reply to clipboard"),
    ("/raw", "Toggle raw plain-text scrollback for easy copying"),
    ("/undo", "Rollback workspace via Shadow-Git checkpoint"),
    ("/clear", "Clear screen and reset current view"),
]


class CommandSuggestPopup(OptionList):
    """Upward-floating /command and @file picker anchored above the composer."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.mode = ""
        self._items: list[tuple[str, str]] = []

    def show_commands(self, query: str) -> None:
        self.mode = "slash"
        q = query.lower().strip()
        matches = [(c, d) for c, d in SLASH_CATALOG if q in c or q in d.lower()][:9]
        self._populate(matches)

    def show_files(self, root: Path, query: str) -> None:
        self.mode = "file"
        q = query.lower().strip()
        skip = {".git", ".venv", "__pycache__", ".solynet_shadow_git", ".solynet_snapshots"}
        hits = []
        for p in sorted(Path(root).rglob("*")):
            if p.is_file() and not any(part in skip or part.startswith(".solynet") for part in p.parts):
                rel = p.relative_to(root).as_posix()
                if q in rel.lower():
                    hits.append((f"@{rel}", "attach workspace file"))
                    if len(hits) >= 9:
                        break
        self._populate(hits)

    def _populate(self, rows: list[tuple[str, str]]) -> None:
        self.clear_options()
        self._items = rows
        if not rows:
            self.display = False
            return
        for key, desc in rows:
            self.add_option(Option(f"[bold #C8A253]{key:<18}[/] [#8C867E]{desc}[/]", id=key))
        self.highlighted = 0
        self.display = True

    def hide(self) -> None:
        self.display = False
        self.mode = ""


class CathedralComposer(TextArea):
    """Multiline prompt with upward /, @ popups & double-Esc draft clear."""
    class Submitted(Message):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    class DoubleEsc(Message):
        pass

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._last_esc = 0.0

    def on_mount(self) -> None:
        self.soft_wrap = True
        self.show_line_numbers = False

    async def _on_key(self, event: events.Key) -> None:
        popup = self.app.query_one("#cmd-popup", CommandSuggestPopup) if self.app.query("#cmd-popup") else None
        if popup and popup.display:
            if event.key == "up":
                event.prevent_default(); event.stop()
                popup.action_cursor_up(); return
            if event.key == "down":
                event.prevent_default(); event.stop()
                popup.action_cursor_down(); return
            if event.key in ("tab", "enter") and popup.highlighted is not None:
                event.prevent_default(); event.stop()
                opt = popup.get_option_at_index(popup.highlighted)
                val = str(opt.id)
                if popup.mode == "slash":
                    self.text = val + (" " if val in ("/effort", "/permissions", "/rename", "/cat") else "")
                    self.move_cursor((0, len(self.text)))
                    popup.hide()
                    if event.key == "enter" and val not in ("/effort", "/permissions", "/rename", "/cat"):
                        self.text = ""
                        self.post_message(self.Submitted(val))
                else:
                    idx = self.text.rfind("@")
                    self.text = (self.text[:idx] if idx >= 0 else self.text) + val + " "
                    self.move_cursor((0, len(self.text)))
                    popup.hide()
                return
            if event.key == "escape":
                event.prevent_default(); event.stop()
                popup.hide(); return

        if event.key == "escape":
            now = time.monotonic()
            if not getattr(self.app, "is_busy", False) and self.text.strip():
                if now - self._last_esc < 0.8:
                    self.text = ""
                    self._last_esc = 0.0
                    event.prevent_default(); event.stop(); return
                self._last_esc = now
            return

        if event.key == "enter":
            event.prevent_default(); event.stop()
            val = self.text.strip()
            self.text = ""
            if popup:
                popup.hide()
            if val:
                self.post_message(self.Submitted(val))
            return
        if event.key in ("shift+enter", "ctrl+j", "alt+enter"):
            event.prevent_default(); event.stop()
            self.insert("\n"); return
        await super()._on_key(event)
