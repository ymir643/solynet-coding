from datetime import datetime
from functools import partial
from pathlib import Path
from textual.app import ComposeResult
from textual.binding import Binding
from textual.command import DiscoveryHit, Hit, Hits, Provider
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Input, Label, OptionList
from textual.widgets.option_list import Option


class ResumeSessionModal(ModalScreen[str]):
    BINDINGS = [Binding("escape", "cancel", "Close")]
    CSS = """
    ResumeSessionModal { align: center middle; background: rgba(0, 0, 0, 0.80); }
    #res-box { width: 82; height: 78%; max-height: 30; background: #08080c; border: double #4c0519; padding: 1 2; }
    #res-title { color: #c9a84c; text-style: bold; padding-bottom: 1; }
    #res-search { background: #050507; color: #f4f4f5; border: solid #3f0d1b; margin-bottom: 1; }
    #res-search:focus { border: solid #f43f5e; }
    #res-list { height: 1fr; background: #050507; border: solid #1e1e26; }
    """

    def __init__(self, db):
        super().__init__()
        self.db = db

    def compose(self) -> ComposeResult:
        with Vertical(id="res-box"):
            yield Label("⛧ Resume Session (FTS5 Search · Enter to load · Esc to cancel)", id="res-title")
            yield Input(placeholder="Filter by title or message text...", id="res-search")
            yield OptionList(id="res-list")

    def on_mount(self) -> None:
        self._refresh("")
        self.query_one("#res-search", Input).focus()

    def _refresh(self, q: str) -> None:
        ol = self.query_one("#res-list", OptionList)
        ol.clear_options()
        items = self.db.list_sessions(q, limit=40)
        if not items:
            ol.add_option(Option("No matching saved sessions", id="__none__", disabled=True))
            return
        for s in items:
            ts = datetime.fromtimestamp(s["updated_at"]).strftime("%b %d %H:%M")
            label = f"{s['title']}   [{s['workspace']} · {s['turns']}t · {ts}]"
            ol.add_option(Option(label, id=s["id"]))

    def on_input_changed(self, event: Input.Changed) -> None:
        self._refresh(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        ol = self.query_one("#res-list", OptionList)
        if ol.option_count > 0:
            opt = ol.get_option_at_index(ol.highlighted or 0)
            if opt.id and opt.id != "__none__":
                self.dismiss(opt.id)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_id and event.option_id != "__none__":
            self.dismiss(event.option_id)

    def action_cancel(self) -> None:
        self.dismiss("")


class FileMentionModal(ModalScreen[str]):
    BINDINGS = [Binding("escape", "cancel", "Close")]
    CSS = """
    FileMentionModal { align: center middle; background: rgba(0, 0, 0, 0.80); }
    #fm-box { width: 76; height: 75%; max-height: 28; background: #08080c; border: double #3f0d1b; padding: 1 2; }
    #fm-title { color: #38bdf8; text-style: bold; padding-bottom: 1; }
    #fm-search { background: #050507; color: #f4f4f5; border: solid #27272a; margin-bottom: 1; }
    #fm-list { height: 1fr; background: #050507; border: solid #1e1e26; }
    """

    def __init__(self, root_dir: Path):
        super().__init__()
        self.root_dir = Path(root_dir)
        self.files: list[str] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="fm-box"):
            yield Label("⸸ Attach Workspace File (@mention · Enter to insert · Esc to close)", id="fm-title")
            yield Input(placeholder="Type filename to filter...", id="fm-search")
            yield OptionList(id="fm-list")

    def on_mount(self) -> None:
        skip = {".git", ".venv", "__pycache__", ".solynet_snapshots"}
        found = []
        for p in sorted(self.root_dir.rglob("*")):
            if p.is_file() and not any(part in skip or part.startswith(".solynet") for part in p.parts):
                found.append(p.relative_to(self.root_dir).as_posix())
                if len(found) >= 300:
                    break
        self.files = found
        self._refresh("")
        self.query_one("#fm-search", Input).focus()

    def _refresh(self, q: str) -> None:
        ol = self.query_one("#fm-list", OptionList)
        ol.clear_options()
        ql = q.strip().lower()
        matches = [f for f in self.files if ql in f.lower()][:60]
        if not matches:
            ol.add_option(Option("No matching files", id="__none__", disabled=True))
            return
        for rel in matches:
            ol.add_option(Option(rel, id=rel))

    def on_input_changed(self, event: Input.Changed) -> None:
        self._refresh(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        ol = self.query_one("#fm-list", OptionList)
        if ol.option_count > 0:
            opt = ol.get_option_at_index(ol.highlighted or 0)
            if opt.id and opt.id != "__none__":
                self.dismiss(opt.id)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_id and event.option_id != "__none__":
            self.dismiss(event.option_id)

    def action_cancel(self) -> None:
        self.dismiss("")


class SolyNetCommandProvider(Provider):
    ITEMS = [
        ("Resume Saved Session", "Search & open a past chat (/resume · Ctrl+R)", "/resume"),
        ("New Chat Session", "Start a fresh SQLite session (/new)", "/new"),
        ("Fork Current Session", "Branch current conversation into a new session (/fork)", "/fork"),
        ("Attach Workspace File (@)", "Fuzzy-pick a file to attach (Ctrl+F)", "/mention"),
        ("API Keys Manager", "Open free provider keys modal (/key)", "/key"),
        ("Permissions: Read-Only", "Safe brainstorming — no file writes", "/permissions read-only untrusted"),
        ("Permissions: Workspace-Write", "Default — edit workspace & ask before risky ops", "/permissions workspace-write on-request"),
        ("Effort: Low", "Fast single-pass reasoning", "/effort low"),
        ("Effort: Medium", "Balanced default reasoning", "/effort medium"),
        ("Effort: High", "Maximum native reasoning budget", "/effort high"),
        ("Provider Health Ping", "Check latency & HTTP 200 across all 5 APIs", "/ping"),
        ("Toggle Files Sidebar", "Show or hide left files drawer (F3)", "__toggle_left__"),
        ("Toggle Session Sidebar", "Show or hide right info drawer (F4)", "__toggle_right__"),
        ("Copy Last Reply", "Copy last assistant response to clipboard", "/copy"),
        ("Undo Last Snapshot", "Restore files from last snapshot", "/undo"),
    ]

    async def discover(self) -> Hits:
        for title, desc, action in self.ITEMS:
            yield DiscoveryHit(title, partial(self.app._run_palette_action, action), help=desc)

    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)
        for title, desc, action in self.ITEMS:
            score = matcher.match(f"{title} {desc}")
            if score > 0:
                yield Hit(score, matcher.highlight(title), partial(self.app._run_palette_action, action), help=desc)


class ApprovalModal(ModalScreen[tuple[str, str]]):
    """Bidirectional approval gate for state-mutating or shell actions."""
    BINDINGS = [
        Binding("y", "allow_once", "Allow Once"),
        Binding("a", "allow_session", "Allow Session"),
        Binding("n", "deny", "Deny"),
        Binding("escape", "deny", "Deny"),
    ]
    CSS = """
    ApprovalModal { align: center middle; background: rgba(0, 0, 0, 0.82); }
    #ap-box { width: 84; max-height: 82%; background: #08080c; border: double #9f1239; padding: 1 2; }
    #ap-title { color: #f43f5e; text-style: bold; padding-bottom: 1; }
    #ap-meta { color: #c9a84c; padding-bottom: 1; }
    #ap-prev { height: auto; max-height: 16; background: #050507; color: #e4e4e7; border: solid #27272a; padding: 1; overflow-y: auto; }
    #ap-hint { color: #94a3b8; padding-top: 1; }
    """

    def __init__(self, tool_name: str, summary: str, preview: str, rule_key: str):
        super().__init__()
        self.tool_name = tool_name
        self.summary = summary
        self.preview = preview[:3000]
        self.rule_key = rule_key

    def compose(self) -> ComposeResult:
        with Vertical(id="ap-box"):
            yield Label(f"⛧ Approval Required · {self.tool_name}", id="ap-title")
            yield Label(self.summary, id="ap-meta")
            yield Label(self.preview, id="ap-prev")
            yield Label("[y] Allow Once   ·   [a] Allow Session Rule   ·   [n / Esc] Deny", id="ap-hint")

    def action_allow_once(self) -> None:
        self.dismiss(("allow_once", ""))

    def action_allow_session(self) -> None:
        self.dismiss(("allow_session", self.rule_key))

    def action_deny(self) -> None:
        self.dismiss(("deny", "Denied by user"))
