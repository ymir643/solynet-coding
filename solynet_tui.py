#!/usr/bin/env python3
import re
import time
from pathlib import Path
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Header, Footer, Static, DirectoryTree, Label, TextArea, Markdown as MdWidget, Collapsible
from rich.text import Text
from rich.markdown import Markdown
import solynet as core
from key_modal import KeyManagerModal
from router import SmartRouter
from db import SessionDB
from agent import CodingAgent
from tools import ShadowGit
from context import build_repo_map
from web import resilient_web_search
import asyncio
from ux_modals import ResumeSessionModal, FileMentionModal, SolyNetCommandProvider, ApprovalModal
from sandbox import check_bwrap_doctor


def trunc(s: str, n: int = 22) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


class LiveStreamWriter:
    def __init__(self, app: "SolyNetGothicTUI"):
        self.app = app
        self._buf = ""

    def write(self, data: str) -> int:
        self._buf += data
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                self.app.call_from_thread(self.app._stream_ansi_line, line)
        return len(data)

    def flush(self) -> None:
        if self._buf.strip():
            rem, self._buf = self._buf, ""
            self.app.call_from_thread(self.app._stream_ansi_line, rem)


class ChatStream(VerticalScroll):
    def write(self, item) -> None:
        if isinstance(item, Markdown):
            self.mount(MdWidget(item.markup, classes="chat-md"))
        elif isinstance(item, str) and not item.strip():
            return
        else:
            self.mount(Static(item, classes="chat-line"))
        self.scroll_end(animate=False)

    def clear(self) -> None:
        self.remove_children()

    def show_welcome_rake(self, workspace: str) -> None:
        for w in list(self.children):
            w.remove()
        rake = (
            "[bold #f43f5e]⛧  W E L C O M E   R A K E[/]  [bold #c9a84c]v4[/]\n"
            f"[#71717a]workspace: {core.rx_escape(workspace)}[/]\n\n"
            "[#e4e4e7]Ctrl+P[/] [#71717a]Palette[/]   ·   "
            "[#e4e4e7]Ctrl+R[/] [#71717a]Resume[/]   ·   "
            "[#e4e4e7]Ctrl+F[/] [#71717a]Attach @file[/]   ·   "
            "[#e4e4e7]F3/F4[/] [#71717a]Drawers[/]"
        )
        self.mount(Static(rake, id="welcome-rake"))

    def clear_welcome_rake(self) -> None:
        for w in self.query("#welcome-rake"):
            w.remove()

    def write_user(self, text: str) -> None:
        self.clear_welcome_rake()
        self.mount(Static(f"[bold #f4f4f5]{core.rx_escape(text)}[/]", classes="user-card"))
        self.scroll_end(animate=False)

    def add_collapsible(self, title: str, body: str, lang: str = "") -> None:
        inner = MdWidget(f"```{lang}\n{body[:4000]}\n```", classes="chat-md") if lang else Static(core.rx_escape(body[:3500]), classes="chat-line")
        self.mount(Collapsible(inner, title=title, collapsed=True))
        self.scroll_end(animate=False)

    async def start_md_stream(self):
        self.clear_welcome_rake()
        md = MdWidget("", classes="chat-md")
        await self.mount(md)
        self.anchor()
        return MdWidget.get_stream(md)


class GothicTree(DirectoryTree):
    def filter_paths(self, paths):
        skip = {".git", "__pycache__", ".venv", ".solynet_memory.lock", ".solynet_memory.json", ".gitignore", ".solynet_snapshots"}
        return [p for p in paths if p.name not in skip]


class PromptArea(TextArea):
    class Submitted(Message):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    def on_mount(self) -> None:
        self.soft_wrap = True
        self.show_line_numbers = False

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.prevent_default()
            event.stop()
            val = self.text.strip()
            self.text = ""
            self.styles.height = 3
            if val:
                self.post_message(self.Submitted(val))
            return
        if event.key in ("shift+enter", "ctrl+j"):
            event.prevent_default()
            event.stop()
            self.insert("\n")
            return
        await super()._on_key(event)


class SolyNetGothicTUI(App):
    TITLE = "⛧ solynet"
    SUB_TITLE = "obsidian workspace"
    COMMANDS = App.COMMANDS | {SolyNetCommandProvider}
    CSS = """
    Screen { background: #050507; color: #e4e4e7; }
    Header { background: #08080c; color: #d4af37; border-bottom: double #3f0d1b; }
    Footer { background: #08080c; color: #71717a; border-top: solid #3f0d1b; }
    #workspace { height: 1fr; background: #050507; }
    #left-sidebar { width: 28; background: #07070b; border-right: double #3f0d1b; padding: 1; }
    #left-sidebar.hidden { display: none; }
    #right-sidebar { width: 26; background: #07070b; border-left: double #3f0d1b; padding: 1; }
    #right-sidebar.hidden { display: none; }
    .sec-violet { color: #c9a84c; text-style: bold; padding-bottom: 1; }
    .sec-cyan   { color: #c9a84c; text-style: bold; padding-bottom: 1; }
    .sec-amber  { color: #c9a84c; text-style: bold; padding-bottom: 1; }
    .sec-rose   { color: #e11d48; text-style: bold; padding-bottom: 1; }
    #plan-box { height: auto; margin-bottom: 1; padding-bottom: 1; border-bottom: solid #2a0a14; color: #d4d4d8; }
    GothicTree { background: #08080c; color: #cbd5e1; height: 1fr; }
    #center-pane { width: 1fr; background: #050507; padding: 0 1; }
    #topbar-info { height: auto; padding: 1 1; border-bottom: double #3f0d1b; color: #a1a1aa; }
    #chat-stream { height: 1fr; background: #050507; color: #f4f4f5; padding: 1 2; scrollbar-color: #881337 #08080c; }
    #input-dock { height: auto; background: #07070b; border-top: double #4c0519; padding: 0 1; }
    #mode-bar { height: 1; color: #71717a; padding: 0 1; }
    PromptArea { background: #050507; color: #f4f4f5; border: tall #3f0d1b; height: 3; }
    .chat-line { margin: 0; padding: 0; }
    .chat-md { margin: 0 0 1 0; padding: 0; background: transparent; }

    
    /* === SolyNet v4 UI Polish (Pass 2) === */
    #welcome-rake {
        background: #101018;
        border: round #272736;
        padding: 1 3;
        margin: 2 0 1 0;
        text-align: center;
    }
    #pill-status {
        height: 1;
        background: #0d0d14;
        color: #94a3b8;
        padding: 0 2;
        margin: 0;
    }

    /* === SolyNet v4 UI Polish (Pass 1) === */
    Screen { background: #09090d; color: #e4e4e7; }
    #chat-stream {
        background: #09090d;
        padding: 1 2;
        max-width: 112;
        scrollbar-size: 1 1;
        scrollbar-color: #272736;
        scrollbar-color-hover: #f43f5e;
        scrollbar-background: #09090d;
    }
    .user-card {
        background: #13131c;
        border-left: thick #f43f5e;
        color: #f4f4f5;
        padding: 1 2;
        margin: 1 0;
    }
    .chat-md {
        background: transparent;
        margin: 0 0 1 0;
        padding: 0 1;
    }
    .chat-line {
        margin: 0 0 0 1;
        color: #a1a1aa;
    }
    Collapsible {
        background: #101017;
        border: none;
        border-left: thick #38bdf8;
        margin: 0 0 1 0;
        padding: 0 1;
    }
    CollapsibleTitle {
        color: #cbd5e1;
        padding: 0 1;
    }
    CollapsibleTitle:hover {
        background: #181822;
        color: #f4f4f5;
    }
    PromptArea {
        background: #12121a;
        border: round #272736;
        padding: 0 1;
    }
    PromptArea:focus {
        border: round #f43f5e;
        background: #14141f;
    }
    #left-sidebar, #right-sidebar {
        background: #0e0e15;
        border: none;
        border-right: solid #222230;
    }
    #right-sidebar {
        border-right: none;
        border-left: solid #222230;
    }

    PromptArea:focus { border: tall #9f1239; }
    #input-dock.busy-a { border-top: heavy #f43f5e; background: #10080e; }
    #input-dock.busy-b { border-top: heavy #a78bfa; background: #0c0812; }
    PromptArea.busy-a { border: tall #f43f5e; }
    PromptArea.busy-b { border: tall #a78bfa; }
    """
    BINDINGS = [
        Binding("f3", "toggle_left", "Sidebar"),
        Binding("f4", "toggle_right", "Session"),
        Binding("ctrl+r", "open_resume", "Resume"),
        Binding("ctrl+f", "open_file_picker", "Attach"),
        Binding("ctrl+o", "cycle_mode", "Mode"),
        Binding("ctrl+l", "clear_stream", "Clear"),
        Binding("escape", "cancel_agent", "Cancel"),
        Binding("ctrl+d", "quit", "Quit"),
    ]

    def __init__(self):
        super().__init__()
        self.state = core.SolyNetState()
        try:
            self.state.sync_live_catalog()
        except Exception:
            pass
        self.modes = ["AUTO", "SEARCH", "PLAN", "CODER"]
        self.router = SmartRouter()
        self.db = SessionDB()
        self.db.import_legacy_json(self.state.project_name, self.state.project_dir / ".solynet_memory.json")
        self.session_id = self.db.create_session(self.state.project_name)
        self.sandbox_mode = "workspace-write"
        self.approval_policy = "on-request"
        self.session_allow_rules: set[str] = set()
        self.busy_stage = ""
        self.is_busy = False
        self._busy_start = 0.0
        self._spin_idx = 0
        self._spin_frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with Horizontal(id="workspace"):
            with Vertical(id="left-sidebar"):
                yield Label("☩ PLAN", classes="sec-violet")
                yield Static(id="plan-box")
                yield Label("⸸ FILES", classes="sec-cyan")
                yield GothicTree(str(self.state.project_dir), id="file-tree")
            with Vertical(id="center-pane"):
                yield Static(id="topbar-info")
                yield ChatStream(id="chat-stream")
                with Vertical(id="input-dock"):
                    yield Static(id="mode-bar")
                    yield Static("", id="pill-status")
                yield PromptArea(id="prompt-input")
            with Vertical(id="right-sidebar"):
                yield Label("⛧ SESSION", classes="sec-amber")
                yield Static(id="status-box")
                yield Label("\n▼ Engines", classes="sec-rose")
                yield Static(id="models-box")
        yield Footer()

    def _tick_busy_dock(self) -> None:
        try:
            dock = self.query_one("#input-dock")
            inp = self.query_one("#prompt-input", PromptArea)
            bar = self.query_one("#mode-bar", Static)
        except Exception:
            return
        if self.is_busy:
            self._spin_idx = (self._spin_idx + 1) % len(self._spin_frames)
            frame = self._spin_frames[self._spin_idx]
            elapsed = max(0.0, time.monotonic() - self._busy_start)
            phase_a = (self._spin_idx // 4) % 2 == 0
            dock.set_class(phase_a, "busy-a")
            dock.set_class(not phase_a, "busy-b")
            inp.set_class(phase_a, "busy-a")
            inp.set_class(not phase_a, "busy-b")
            stage = core.rx_escape(self.busy_stage or "working...")
            bar.update(f"[bold #f43f5e]{frame}[/] [bold #a78bfa]{self.state.mode}[/] [dim]·[/] [#e4e4e7]{stage}[/] [dim]·[/] [bold #38bdf8]{elapsed:.1f}s[/]")
        else:
            if dock.has_class("busy-a") or dock.has_class("busy-b"):
                dock.remove_class("busy-a", "busy-b")
                inp.remove_class("busy-a", "busy-b")
                if hasattr(self, "refresh_panels"):
                    self.refresh_panels()

    async def on_unmount(self) -> None:
        await self.router.aclose()

    def on_mount(self) -> None:
        self.set_interval(0.12, self._tick_busy_dock)
        try:
            stream = self.query_one("#chat-stream", ChatStream)
            stream.write(
                "[#4c0519]╔══════════════[/] [bold #c9a84c]⛧ SOLYNET ⛧[/] [#4c0519]══════════════╗[/]\n"
                "[#4c0519]║[/]   [#a1a1aa]obsidian terminal · 5-provider engine[/]   [#4c0519]║[/]\n"
                "[#4c0519]╚═════════════════════════════════════════╝[/]\n"
            )
        except Exception:
            pass
        self.refresh_panels()
        self.query_one("#file-tree", GothicTree).root.expand()
        self.query_one("#left-sidebar").add_class("hidden")
        self.query_one("#right-sidebar").add_class("hidden")
        self.query_one("#chat-stream", ChatStream).show_welcome_rake(self.state.project_name)
        self.set_interval(0.15, self._update_pill_bar)
        self._update_pill_bar()
        self.query_one("#chat-stream", ChatStream).write(
            "[#f43f5e]⛧[/] [bold #f4f4f5]SolyNet ready.[/] [#71717a]Enter to send · Ctrl+J for newline · /help for commands.[/]"
        )
        self.set_interval(0.2, self._tick_spinner)
        self.query_one("#prompt-input", PromptArea).focus()

    def _tick_spinner(self) -> None:
        if self.is_busy:
            self._spin_idx = (self._spin_idx + 1) % len(self._spin_frames)
            self._update_topbar()

    def _update_topbar(self) -> None:
        m = self.state.mode
        ws = self.state.project_name if self.state.project_name != "default_project" else "global"
        mc = {"AUTO": "#a78bfa", "SEARCH": "#38bdf8", "PLAN": "#fbbf24", "CODER": "#34d399"}.get(m, "#f43f5e")
        el = int(time.monotonic() - self._busy_start) if self.is_busy else 0
        t_str = f"{el // 60:02d}:{el % 60:02d}"
        pill = f"  [#fbbf24]{self._spin_frames[self._spin_idx]} {self.busy_stage} [#e4e4e7]{t_str}[/][/]" if self.is_busy else "  [#34d399]● ready[/]"
        self.query_one("#topbar-info", Static).update(
            f"[bold #f43f5e]⛧[/] [bold #f4f4f5]solynet[/] [#3f3f46]//[/] [bold {mc}]{m.lower()}[/]   [#38bdf8]~/{ws}[/]{pill}"
        )

    _SPIN_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def _update_pill_bar(self) -> None:
        try:
            bar = self.query_one("#pill-status", Static)
        except Exception:
            return
        mode_colors = {"AUTO": "#f43f5e", "CODER": "#38bdf8", "PLAN": "#c9a84c", "SEARCH": "#34d399"}
        mc = mode_colors.get(self.state.mode, "#f43f5e")
        effort = getattr(self.state, "effort", "medium")
        sb_tag = "ro" if self.sandbox_mode == "read-only" else "rw"
        parts = [
            f"[bold {mc}]● {self.state.mode}[/]",
            f"[#71717a]effort:[/] [#e4e4e7]{effort}[/]",
            f"[#71717a]bwrap:[/] [#38bdf8]{sb_tag}[/]",
        ]
        if getattr(self.router, "last_prompt_tokens", 0) > 0:
            pct = int(100 * self.router.last_cached_tokens / max(1, self.router.last_prompt_tokens))
            parts.append(f"[#71717a]cache:[/] [#34d399]{pct}%[/]")
        if self.is_busy:
            self._spin_idx = (getattr(self, "_spin_idx", 0) + 1) % len(self._SPIN_FRAMES)
            elapsed = time.monotonic() - getattr(self, "_busy_start", time.monotonic())
            stage = self.busy_stage or "working"
            parts.append(f"[bold #c9a84c]{self._SPIN_FRAMES[self._spin_idx]} {stage} ({elapsed:.1f}s)[/]")
        bar.update("   [#272736]│[/]   ".join(parts))

    def refresh_panels(self) -> None:
        self._update_pill_bar()
        m = self.state.mode
        p1 = "[#34d399]✓[/]" if m in ("PLAN", "CODER") else ("[#fbbf24]→[/]" if m == "SEARCH" else "[#a78bfa]✦[/]")
        p2 = "[#34d399]✓[/]" if m == "CODER" else ("[#fbbf24]→[/]" if m == "PLAN" else "[#a78bfa]✦[/]")
        p3 = "[#fbbf24]→[/]" if m == "CODER" else ("[#a78bfa]✦[/]" if m == "AUTO" else "[#52525b]·[/]")
        self.query_one("#plan-box", Static).update(f"{p1} Web recon\n{p2} Architecture\n{p3} Code & verify")
        turns = len(self.state.read_memory().get("threads", {}).get(self.state.chat_thread, []))
        ws = self.state.project_name if self.state.project_name != "default_project" else "global"
        mc = {"AUTO": "#a78bfa", "SEARCH": "#38bdf8", "PLAN": "#fbbf24", "CODER": "#34d399"}.get(m, "#f43f5e")
        self._update_topbar()
        self.query_one("#status-box", Static).update(
            f"[#71717a]Mode   :[/] [bold {mc}]{m}[/]\n"
            f"[#71717a]Vault  :[/] [#38bdf8]{trunc(ws, 14)}[/]\n"
            f"[#71717a]Thread :[/] [#e4e4e7]#{trunc(self.state.chat_thread, 13)}[/]\n"
            f"[#71717a]Turns  :[/] [#34d399]{turns}[/]\n"
            f"[#71717a]RPM    :[/] [#fbbf24]{self.state.current_rpm()}/40[/]"
        )
        mp = trunc(core.MODELS["planner"]["candidates"][0].split("/")[-1])
        ms = trunc(core.MODELS["search"]["candidates"][0].split("/")[-1])
        mc_n = trunc(core.MODELS["coder"]["candidates"][0].split("/")[-1])
        self.query_one("#models-box", Static).update(
            f"[#a78bfa]Plan[/]\n[#cbd5e1]{mp}[/]\n\n[#38bdf8]Search[/]\n[#cbd5e1]{ms}[/]\n\n[#34d399]Coder[/]\n[#cbd5e1]{mc_n}[/]"
        )
        self.query_one("#mode-bar", Static).update(
            f"[bold {mc}]⸸ {m}[/]  [#27272a]│[/]  [#38bdf8]/search[/] [#fbbf24]/plan[/] [#34d399]/coder[/] [#a78bfa]/auto[/] [#a1a1aa]/help[/]  [#27272a]│[/]  [#71717a]Enter send · Ctrl+J newline[/]"
        )

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        ta = event.text_area
        w = max(24, (ta.size.width or 70) - 4)
        visual = sum(max(1, (len(l) // w) + 1) for l in (ta.text.split("\n") or [""]))
        ta.styles.height = min(8, max(3, visual + 2))

    def action_open_resume(self) -> None:
        def _on_pick(sid: str) -> None:
            if not sid:
                return
            self.session_id = sid
            stream = self.query_one("#chat-stream", ChatStream)
            stream.clear()
            msgs = self.db.get_messages(sid, limit=40)
            stream.write(f"[#34d399]✓ Resumed session[/] [bold #c9a84c]{sid}[/] [dim]({len(msgs)} messages)[/]")
            for m in msgs:
                if m["role"] == "user":
                    stream.write_user(m["content"])
                else:
                    stream.write(Markdown(m["content"]))
            self.query_one("#prompt-input", PromptArea).focus()
        self.push_screen(ResumeSessionModal(self.db), _on_pick)

    def action_open_file_picker(self) -> None:
        def _on_file(rel: str) -> None:
            ta = self.query_one("#prompt-input", PromptArea)
            if rel:
                ta.insert(f"@{rel} ")
            ta.focus()
        self.push_screen(FileMentionModal(self.state.project_dir), _on_file)

    async def request_approval(self, tool_name: str, args: dict) -> tuple[bool, str]:
        cmd_preview = str(args.get("command") or args.get("cmd") or args.get("file_path") or args.get("path") or args)[:280]
        rule_key = f"{tool_name}:{(cmd_preview.split()[0] if tool_name == 'run_shell' and cmd_preview.split() else '*')}"
        if rule_key in self.session_allow_rules:
            return True, "session-rule"
        summary = f"sandbox={self.sandbox_mode} · policy={self.approval_policy} · rule={rule_key}"
        modal = ApprovalModal(tool_name, summary, cmd_preview, rule_key)
        try:
            decision, info = await self.push_screen_wait(modal)
        except asyncio.CancelledError:
            if modal in self.screen_stack:
                self.pop_screen()
            raise
        if decision == "allow_session" and info:
            self.session_allow_rules.add(info)
            return True, "allow-session"
        if decision == "allow_once":
            return True, "allow-once"
        return False, info or "denied"

    def _run_palette_action(self, action: str) -> None:
        if action == "__toggle_left__":
            self.action_toggle_left()
        elif action == "__toggle_right__":
            self.action_toggle_right()
        elif action == "/resume":
            self.action_open_resume()
        elif action == "/mention":
            self.action_open_file_picker()
        else:
            self.on_prompt_area_submitted(PromptArea.Submitted(action))

    def action_toggle_left(self) -> None:
        self.query_one("#left-sidebar").toggle_class("hidden")

    def action_toggle_right(self) -> None:
        self.query_one("#right-sidebar").toggle_class("hidden")

    def action_cycle_mode(self) -> None:
        idx = self.modes.index(self.state.mode) if self.state.mode in self.modes else 0
        self.state.mode = self.modes[(idx + 1) % len(self.modes)]
        self.state.save_config()
        self.refresh_panels()

    def action_cancel_agent(self) -> None:
        if not self.is_busy:
            return
        self.workers.cancel_group(self, "agent")
        self.is_busy = False
        self.busy_stage = ""
        self.query_one("#chat-stream", ChatStream).write("[#fbbf24]⊘ Cancelled active turn (Esc).[/]")
        self.refresh_panels()

    @work(group="agent", exclusive=True, exit_on_error=False)
    async def _run_search_turn(self, query: str) -> None:
        stream = self.query_one("#chat-stream", ChatStream)
        self.db.add_message(self.session_id, "user", query)
        self.busy_stage = "web · searching..."
        import asyncio
        res = await asyncio.to_thread(resilient_web_search, query, 5)
        stream.add_collapsible(f"Web Sources ({res['provider']})", res["output"])
        msgs = [
            {"role": "system", "content": "Synthesize the web results into concise Markdown bullets answering the user's question, ending with source URLs."},
            {"role": "user", "content": f"QUESTION: {query}\n\nWEB RESULTS:\n{res['output'][:6000]}"},
        ]
        md_stream = await stream.start_md_stream()
        chunks = []
        try:
            async for tok in self.router.stream_chat(core, self.state, "search", msgs, session_id=self.session_id):
                chunks.append(tok)
                self.busy_stage = f"search · {self.router.last_provider}"
                await md_stream.write(tok)
        except Exception as exc:
            stream.write(f"\n[bold #f43f5e]✗ Search error:[/] [#fca5a5]{core.rx_escape(str(exc))}[/]")
        finally:
            await md_stream.stop()
            full = "".join(chunks).strip()
            if full:
                self.db.add_message(self.session_id, "assistant", full)
                self.state.last_latency_ms = self.router.last_latency_ms
                stream.write(f"[#71717a]── {self.router.last_provider}/{self.router.last_model} · {self.router.last_latency_ms}ms ──[/]")
            self.is_busy = False
            self.busy_stage = ""
            self.refresh_panels()

    @work(group="agent", exclusive=True, exit_on_error=False)
    async def _run_compact_turn(self) -> None:
        stream = self.query_one("#chat-stream", ChatStream)
        msgs = self.db.get_messages(self.session_id, limit=60)
        if len(msgs) < 4:
            stream.write("[#fbbf24]Session is already short — nothing to compact.[/]")
            self.is_busy = False; self.busy_stage = ""; return
        transcript = "\n".join(f"{m['role'].upper()}: {m['content'][:600]}" for m in msgs)
        prompt = [{"role": "system", "content": "Compress this conversation into key decisions, file edits, and open tasks (under 250 words)."}, {"role": "user", "content": transcript[:12000]}]
        chunks = []
        try:
            async for tok in self.router.stream_chat(core, self.state, "planner", prompt):
                chunks.append(tok)
            summary = "".join(chunks).strip()
            if summary:
                new_sid = self.db.create_session(self.state.project_name, "Compacted session")
                self.db.add_message(new_sid, "assistant", f"### Compacted Context\n{summary}")
                self.session_id = new_sid
                stream.clear()
                stream.write("[#34d399]✓ Session compacted into fresh thread boundary.[/]")
                stream.write(Markdown(summary))
        except Exception as exc:
            stream.write(f"[bold #f43f5e]✗ Compact failed:[/] {core.rx_escape(str(exc))}")
        finally:
            self.is_busy = False; self.busy_stage = ""; self.refresh_panels()

    @work(group="agent", exclusive=True, exit_on_error=False)
    async def _run_coding_turn(self, query: str) -> None:
        stream = self.query_one("#chat-stream", ChatStream)
        self.db.add_message(self.session_id, "user", query)
        hist = self.db.get_messages(self.session_id, limit=12)[:-1]
        agent = CodingAgent(core, self.state, self.router, sandbox_mode=self.sandbox_mode, approval_policy=self.approval_policy, approval_cb=self.request_approval)

        async def on_evt(kind: str, data: dict) -> None:
            if kind == "status":
                self.busy_stage = data["stage"]
            elif kind == "tool":
                tname, res = data["tool"], data["result"]
                if tname == "edit_file" and res.get("ok"):
                    stream.add_collapsible(f"Edited {res['file']} (+{res['added']} / -{res['removed']}) · {res['mode']}", res["diff"], lang="diff")
                else:
                    icon = "✓" if res.get("ok") else "✗"
                    stream.add_collapsible(f"{icon} {tname}({str(data['args'])[:45]})", res.get("output", ""))
            elif kind == "verify":
                icon = "✓" if data["passed"] else "✗"
                stream.add_collapsible(f"{icon} Automated Verification Gate", data["report"])
            elif kind == "doom":
                stream.write(f"[bold #fbbf24]⚠ Doom-loop breaker halted repeated `{data['tool']}` calls.[/]")

        try:
            reply = await agent.run(query, hist, on_evt, session_id=self.session_id)
            if reply:
                stream.write(Markdown(reply))
                self.db.add_message(self.session_id, "assistant", reply)
                self.state.last_latency_ms = self.router.last_latency_ms
                stream.write(f"[#71717a]── {self.router.last_provider}/{self.router.last_model} · {self.router.last_latency_ms}ms ──[/]")
        except Exception as exc:
            stream.write(f"\n[bold #f43f5e]✗ Agent error:[/] [#fca5a5]{core.rx_escape(str(exc))}[/]")
        finally:
            tree = self.query_one("#file-tree", GothicTree)
            tree.reload()
            tree.root.expand()
            self.is_busy = False
            self.busy_stage = ""
            self.refresh_panels()

    @work(group="agent", exclusive=True, exit_on_error=False)
    async def _run_stream_turn(self, query: str) -> None:
        stream = self.query_one("#chat-stream", ChatStream)
        self.db.add_message(self.session_id, "user", query)
        db_hist = self.db.get_messages(self.session_id, limit=14)[:-1]
        hist = [{"user": m["content"]} if m["role"] == "user" else {"result": m["content"]} for m in db_hist]
        msgs = [{"role": "system", "content": "You are SolyNet, a concise, accurate senior software engineer. Output clean Markdown."}]
        for h in hist[-6:]:
            if h.get("user"):
                msgs.append({"role": "user", "content": h["user"][:4000]})
            if h.get("result"):
                msgs.append({"role": "assistant", "content": h["result"][:4000]})
        msgs.append({"role": "user", "content": query})
        md_stream = await stream.start_md_stream()
        chunks = []
        try:
            async for tok in self.router.stream_chat(core, self.state, "planner", msgs, session_id=self.session_id):
                chunks.append(tok)
                self.busy_stage = f"streaming · {self.router.last_provider}"
                await md_stream.write(tok)
        except Exception as exc:
            stream.write(f"\n[bold #f43f5e]✗ Stream error:[/] [#fca5a5]{core.rx_escape(str(exc))}[/]")
        finally:
            await md_stream.stop()
            full = "".join(chunks).strip()
            if full:
                self.state.last_latency_ms = self.router.last_latency_ms
                self.db.add_message(self.session_id, "assistant", full)
                self.state.update_memory_atomic(lambda m: m.setdefault("threads", {}).setdefault(self.state.chat_thread, []).append({"user": query, "result": full}))
                stream.write(f"[#71717a]── {self.router.last_provider}/{self.router.last_model} · {self.router.last_latency_ms}ms ──[/]")
            self.is_busy = False
            self.busy_stage = ""
            self.refresh_panels()

    def action_clear_stream(self) -> None:
        self.query_one("#chat-stream", ChatStream).clear()

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        stream = self.query_one("#chat-stream", ChatStream)
        try:
            content = event.path.read_text(encoding="utf-8", errors="replace")[:4000]
            stream.write(f"\n[bold #38bdf8]▸ {event.path.name}[/]")
            stream.write(Markdown(f"```{event.path.suffix.lstrip('.') or 'text'}\n{content}\n```"))
        except Exception as exc:
            stream.write(f"[bold #f43f5e]┃ Error:[/] {exc}")

    def on_prompt_area_submitted(self, event: PromptArea.Submitted) -> None:
        text = event.text
        stream = self.query_one("#chat-stream", ChatStream)
        _p = text.strip().split(maxsplit=1)
        cmd = _p[0].lower() if _p else ""
        arg = _p[1].strip() if len(_p) > 1 else ""

        if cmd in ("/exit", "/quit"):
            self.exit()
            return
        if cmd in ("/auto", "/search", "/plan", "/coder"):
            self.state.mode = cmd[1:].upper()
            self.state.save_config()
            self.refresh_panels()
            stream.write(f"[#a78bfa]⛧ Mode set to {self.state.mode}[/]")
            return
        if cmd == "/clear":
            self.state.update_memory_atomic(lambda m: m.get("threads", {}).__setitem__(self.state.chat_thread, []))
            stream.clear()
            self.refresh_panels()
            stream.write("[#34d399]✓ Cleared log and wiped current thread memory.[/]")
            return
        if cmd == "/key":
            def _after_keys(res: str) -> None:
                if res:
                    stream.write(f"[#34d399]✓ API keys saved. Active providers:[/] [#38bdf8]{res}[/]")
                self.query_one("#prompt-input", PromptArea).focus()
            self.push_screen(KeyManagerModal(self.state), _after_keys)
            return
        if cmd == "/models":
            md = "### Active Model Chains\n" + "\n".join(
                f"* **{r.upper()}**: `{'` → `'.join(c['candidates'])}`" for r, c in core.MODELS.items()
            )
            stream.write(Markdown(md))
            return
        if cmd == "/files":
            stream.write(f"[bold #38bdf8]▸ Workspace Files ({self.state.project_name})[/]")
            stream.write(core.rx_escape(self.state.get_file_tree_summary()))
            return
        if cmd == "/notes":
            notes = self.state.read_memory().get("research_notes", [])
            if not notes:
                stream.write("[#71717a]No saved research notes yet.[/]")
            else:
                for i, n in enumerate(notes[-5:], 1):
                    stream.write(f"\n[bold #a78bfa]Note #{i}:[/] {core.rx_escape(n.get('query', ''))}")
                    stream.write(Markdown(n.get("synthesis", "")[:1500]))
            return
        if cmd == "/undo":
            ok_sg, msg_sg = ShadowGit(self.state.project_dir).undo()
            if ok_sg:
                stream.write(f"[#34d399]✓ {core.rx_escape(msg_sg)}[/]")
                tree = self.query_one("#file-tree", GothicTree)
                tree.reload()
                tree.root.expand()
                return
            if hasattr(self.state, "restore_snapshot") and self.state.restore_snapshot():
                stream.write("[#34d399]✓ Restored workspace from last snapshot.[/]")
                tree = self.query_one("#file-tree", GothicTree)
                tree.reload()
                tree.root.expand()
            else:
                stream.write("[#fbbf24]No snapshot available to restore.[/]")
            return
        if cmd == "/chats":
            mem = self.state.read_memory()
            threads = mem.get("threads", {})
            lines = [f"### ⛧ Chat Threads ({self.state.project_name})"]
            for k, v in threads.items():
                mark = "▸ **" + k + "** (active)" if k == self.state.chat_thread else f"· `{k}`"
                lines.append(f"* {mark} — {len(v)} turns")
            lines.append("\n*Use `/chat <name>` to resume or create a thread.*")
            stream.write(Markdown("\n".join(lines)))
            return
        if cmd == "/chat":
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                stream.write("[#fbbf24]Usage: /chat <thread_name>  (run /chats to list)[/]")
                return
            name = parts[1].strip()
            if self.state.switch_chat_thread(name):
                stream.clear()
                self.refresh_panels()
                hist = self.state.read_memory().get("threads", {}).get(self.state.chat_thread, [])
                stream.write(f"[#34d399]✓ Switched to chat thread:[/] [bold #38bdf8]{core.rx_escape(self.state.chat_thread)}[/] ({len(hist)} turns)")
                for h in hist[-10:]:
                    stream.write(f"\n[bold #f43f5e]┃[/] [bold #ffffff]{core.rx_escape(h.get('user', ''))}[/]")
                    if h.get("result"):
                        stream.write(Markdown(h.get("result", "")))
            return
        if cmd == "/history":
            hist = self.state.read_memory().get("threads", {}).get(self.state.chat_thread, [])
            if not hist:
                stream.write("[#71717a]No messages in this thread yet.[/]")
            else:
                stream.write(f"[bold #a78bfa]▸ History ({self.state.chat_thread} — last {min(len(hist), 15)} of {len(hist)} turns)[/]")
                for h in hist[-15:]:
                    stream.write(f"\n[bold #f43f5e]┃[/] [bold #ffffff]{core.rx_escape(h.get('user', ''))}[/]")
                    if h.get("result"):
                        stream.write(Markdown(h.get("result", "")))
            return
        if cmd == "/projects":
            projs = [d.name for d in sorted(core.WORKSPACE_ROOT.iterdir()) if d.is_dir()]
            lines = ["### ⛧ Workspaces"] + [
                f"* {'▸ **' + n + '** (active)' if n == self.state.project_name else '· `' + n + '`'}"
                for n in projs
            ]
            lines.append("\n*Use `/project <name>` to switch workspaces.*")
            stream.write(Markdown("\n".join(lines)))
            return
        if cmd == "/project":
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                stream.write("[#fbbf24]Usage: /project <name>  (run /projects to list)[/]")
                return
            if self.state.switch_project(parts[1].strip()):
                stream.clear()
                self.refresh_panels()
                try:
                    tree = self.query_one("#file-tree", GothicTree)
                    if hasattr(self.state, "project_dir"):
                        tree.path = self.state.project_dir
                    tree.reload()
                    tree.root.expand()
                except Exception:
                    pass
                stream.write(f"[#34d399]✓ Switched to workspace:[/] [bold #38bdf8]{core.rx_escape(self.state.project_name)}[/]")
            return
        if text.startswith("!") and len(text.strip()) > 1:
            import subprocess
            shell_cmd = text.strip()[1:].strip()
            cwd = getattr(self.state, "project_dir", core.WORKSPACE_ROOT / self.state.project_name)
            stream.write(f"[bold #38bdf8]$ {core.rx_escape(shell_cmd)}[/]")
            try:
                proc = subprocess.run(shell_cmd, shell=True, cwd=str(cwd), capture_output=True, text=True, timeout=60)
                out = (proc.stdout or "") + (proc.stderr or "")
                stream.write(core.rx_escape(out.strip()[:4000]) if out.strip() else f"[#71717a](exit {proc.returncode}, no output)[/]")
            except Exception as e:
                stream.write(f"[bold #f43f5e]Shell error: {core.rx_escape(str(e))}[/]")
            return
        if cmd == "/cat":
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                stream.write("[#fbbf24]Usage: /cat <relative_file_path>[/]")
                return
            cwd = Path(getattr(self.state, "project_dir", core.WORKSPACE_ROOT / self.state.project_name)).resolve()
            fp = (cwd / parts[1].strip()).resolve()
            if not fp.exists() or not fp.is_file() or not str(fp).startswith(str(cwd)):
                stream.write(f"[bold #f43f5e]File not found in workspace: {core.rx_escape(parts[1].strip())}[/]")
                return
            ext = fp.suffix.lstrip(".") or "text"
            content = fp.read_text(encoding="utf-8", errors="replace")[:8000]
            stream.write(Markdown(f"### `{fp.name}`\n```{ext}\n{content}\n```"))
            return
        if cmd in ("/lock", "/unlock"):
            self.state.sandbox_locked = (cmd == "/lock")
            self.refresh_panels()
            stream.write(f"[#34d399]✓ Sandbox {'LOCKED (read-only)' if self.state.sandbox_locked else 'UNLOCKED (write/exec enabled)'}.[/]")
            return
        if cmd == "/swap":
            parts = text.split(maxsplit=2)
            if len(parts) < 3 or parts[1].lower() not in core.MODELS:
                stream.write("[#fbbf24]Usage: /swap <planner|search|coder> <provider::model_id>[/]")
                return
            role, mid = parts[1].lower(), parts[2].strip()
            cands = core.MODELS[role]["candidates"]
            if mid in cands:
                cands.remove(mid)
            cands.insert(0, mid)
            stream.write(f"[#34d399]✓ {role.upper()} primary model set to:[/] [bold #38bdf8]{core.rx_escape(mid)}[/]")
            return
        if cmd == "/delchat":
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                stream.write("[#fbbf24]Usage: /delchat <thread_name>[/]")
                return
            target = parts[1].strip()
            if target == self.state.chat_thread:
                stream.write("[#fbbf24]Cannot delete the active thread. Switch with /chat <other> first.[/]")
                return
            mem = self.state.read_memory()
            if target not in mem.get("threads", {}):
                stream.write(f"[#fbbf24]Thread not found: {core.rx_escape(target)}[/]")
                return
            self.state.update_memory_atomic(lambda m: m.get("threads", {}).pop(target, None))
            stream.write(f"[#34d399]✓ Deleted chat thread:[/] {core.rx_escape(target)}")
            return
        if cmd == "/delproject":
            import shutil
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                stream.write("[#fbbf24]Usage: /delproject <workspace_name>[/]")
                return
            target = parts[1].strip()
            td = (core.WORKSPACE_ROOT / target).resolve()
            if target == self.state.project_name:
                stream.write("[#fbbf24]Cannot delete the active workspace. Switch with /project <other> first.[/]")
                return
            if td.exists() and td.parent == core.WORKSPACE_ROOT.resolve():
                shutil.rmtree(td)
                stream.write(f"[#34d399]✓ Deleted workspace:[/] {core.rx_escape(target)}")
            else:
                stream.write(f"[#fbbf24]Workspace not found: {core.rx_escape(target)}[/]")
            return
        if cmd == "/export":
            import shutil
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                stream.write("[#fbbf24]Usage: /export <destination_dir>[/]")
                return
            src = Path(getattr(self.state, "project_dir", core.WORKSPACE_ROOT / self.state.project_name)).resolve()
            dst = Path(parts[1].strip()).expanduser().resolve()
            try:
                shutil.copytree(src, dst, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".venv", "__pycache__", ".git", ".solynet*", "*.pyc"))
                stream.write(f"[#34d399]✓ Exported clean project to:[/] [bold #38bdf8]{core.rx_escape(str(dst))}[/]")
            except Exception as e:
                stream.write(f"[bold #f43f5e]Export failed: {core.rx_escape(str(e))}[/]")
            return
        if cmd == "/ghauth":
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                stream.write("[#fbbf24]Usage: /ghauth <github_personal_access_token>[/]")
                return
            self.state.config["github_token"] = parts[1].strip()
            self.state.save_config()
            stream.write("[#34d399]✓ Saved GitHub token to SolyNet config.[/]")
            return
        if cmd == "/github":
            import subprocess
            cwd = Path(getattr(self.state, "project_dir", core.WORKSPACE_ROOT / self.state.project_name)).resolve()
            args = text.split()[1:]
            if hasattr(core, "handle_github_push"):
                try:
                    core.handle_github_push(self.state, args)
                    stream.write("[#34d399]✓ GitHub push completed.[/]")
                except Exception as e:
                    stream.write(f"[bold #f43f5e]GitHub error: {core.rx_escape(str(e))}[/]")
            else:
                vis = "--private" if "private" in args else "--public"
                try:
                    subprocess.run("git init && git add -A && git commit -m 'SolyNet sync' || true", shell=True, cwd=str(cwd), check=False, capture_output=True)
                    r = subprocess.run(f"gh repo create {self.state.project_name} {vis} --source=. --remote=origin --push", shell=True, cwd=str(cwd), capture_output=True, text=True, timeout=45)
                    out = (r.stdout or "") + (r.stderr or "")
                    stream.write(core.rx_escape(out.strip()[:2000]) or "[#34d399]✓ GitHub sync finished.[/]")
                except Exception as e:
                    stream.write(f"[bold #f43f5e]GitHub push failed (ensure gh CLI is installed): {core.rx_escape(str(e))}[/]")
            return
        if cmd == "/copy":
            import subprocess
            hist = self.state.read_memory().get("threads", {}).get(self.state.chat_thread, [])
            last = next((h.get("result", "") for h in reversed(hist) if h.get("result")), "")
            if not last:
                stream.write("[#fbbf24]No reply in current thread to copy.[/]")
                return
            try:
                self.copy_to_clipboard(last)
            except Exception:
                pass
            for clip_cmd in (["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"], ["wl-copy"]):
                try:
                    subprocess.run(clip_cmd, input=last, text=True, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    break
                except Exception:
                    continue
            stream.write(f"[#34d399]✓ Copied last reply ({len(last)} chars) to clipboard.[/]")
            return
        if cmd == "/effort":
            lvl = (arg or "").strip().lower()
            cur = getattr(self.state, "effort", "medium")
            if lvl not in ("low", "medium", "high"):
                stream.write(f"[bold #c9a84c]Current effort:[/] [bold #f43f5e]{cur.upper()}[/]  [dim](usage: /effort low | medium | high)[/]")
                return
            self.state.effort = lvl
            desc = {
                "low": "fast single-pass, minimal thinking",
                "medium": "balanced default thinking",
                "high": "max thinking budget + hidden self-verification pass",
            }[lvl]
            stream.write(f"[#34d399]✓ Effort set to[/] [bold #f43f5e]{lvl.upper()}[/] [dim]— {desc}[/]")
            if hasattr(self, "refresh_panels"):
                self.refresh_panels()
            return
        if cmd == "/ping":
            tests = [
                ("groq", "qwen/qwen3.8-27b"),
                ("gemini", "gemini-3-flash-preview"),
                ("nvidia", "nvidia/nemotron-3-ultra-550b-a55b"),
                ("cohere", "command-a-03-2025"),
                ("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
            ]
            stream.write("[bold #38bdf8]▸ Pinging all 5 providers...[/]")
            for prov, mid in tests:
                key, url = core.get_provider_creds(self.state, prov)
                if not key or not url:
                    stream.write(f"  [#71717a]– {prov:<11} skipped (no key)[/]")
                    continue
                t0 = time.monotonic()
                try:
                    r = core.requests.post(
                        url, headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                        json={"model": mid, "messages": [{"role": "user", "content": "OK"}], "max_tokens": 8},
                        timeout=12,
                    )
                    ms = int((time.monotonic() - t0) * 1000)
                    color = "#34d399" if r.status_code == 200 else "#f43f5e"
                    stream.write(f"  [{color}]{'✓' if r.status_code == 200 else '✗'} {prov:<11} HTTP {r.status_code} ({ms}ms)[/]")
                except Exception as e:
                    stream.write(f"  [#f43f5e]✗ {prov:<11} {core.rx_escape(type(e).__name__)}[/]")
            return
        if cmd == "/resume":
            self.action_open_resume()
            return
        if cmd == "/mention":
            self.action_open_file_picker()
            return
        if cmd == "/new":
            self.session_id = self.db.create_session(self.state.project_name)
            stream.show_welcome_rake(self.state.project_name)
            stream.write(f"[#34d399]✓ Started fresh session[/] [bold #c9a84c]{self.session_id}[/]")
            return
        if cmd == "/fork":
            self.session_id = self.db.fork_session(self.session_id, self.state.project_name)
            stream.write(f"[#a78bfa]⛧ Forked into new session[/] [bold #c9a84c]{self.session_id}[/]")
            return
        if cmd == "/rename":
            parts = text.split(maxsplit=1)
            if len(parts) < 2 or not parts[1].strip():
                stream.write("[#fbbf24]Usage: /rename <new title>[/]")
                return
            self.db.rename_session(self.session_id, parts[1].strip())
            stream.write(f"[#34d399]✓ Session renamed to:[/] {core.rx_escape(parts[1].strip())}")
            return
        if cmd == "/permissions":
            parts = text.split()
            if len(parts) == 1:
                stream.write(f"[bold #c9a84c]Permissions:[/] sandbox=[#38bdf8]{self.sandbox_mode}[/] · approval=[#a78bfa]{self.approval_policy}[/]\n[dim]Usage: /permissions <read-only|workspace-write|danger-full-access> [untrusted|on-request|never][/]")
                return
            if parts[1] in ("read-only", "workspace-write", "danger-full-access"):
                self.sandbox_mode = parts[1]
                self.state.sandbox_locked = (self.sandbox_mode == "read-only")
            if len(parts) >= 3 and parts[2] in ("untrusted", "on-request", "never"):
                self.approval_policy = parts[2]
            stream.write(f"[#34d399]✓ Permissions updated:[/] sandbox=[#38bdf8]{self.sandbox_mode}[/] · approval=[#a78bfa]{self.approval_policy}[/]")
            self.refresh_panels()
            return
        if cmd == "/init":
            ap = self.state.project_dir / "AGENTS.md"
            if ap.exists():
                stream.write("[#fbbf24]AGENTS.md already exists in this workspace.[/]")
            else:
                ap.write_text("# AGENTS.md\n\n## Build & Test\n- Run syntax check: `python3 -m py_compile <file>`\n- Run tests: `python3 -m unittest discover`\n\n## Conventions\n- Keep edits minimal and well-tested.\n", encoding="utf-8")
                stream.write("[#34d399]✓ Scaffolded AGENTS.md in workspace root.[/]")
                tree = self.query_one("#file-tree", GothicTree)
                tree.reload()
                tree.root.expand()
            return
        if cmd == "/repomap":
            rm = build_repo_map(self.state.project_dir, budget_tokens=1024)
            stream.write(Markdown(f"### ⸸ Repository Map (1,024-token PageRank)\n```text\n{rm or '(no code files found)'}\n```"))
            return
        if cmd == "/compact":
            self.is_busy = True
            self._busy_start = time.monotonic()
            self.busy_stage = "compacting context..."
            self._run_compact_turn()
            return
        if cmd == "/doctor":
            d = check_bwrap_doctor()
            color = "#34d399" if d["ok"] else "#fbbf24"
            profs = ", ".join(d["existing_profiles"]) or "none"
            msg = (
                f"[bold {color}]⛧ SolyNet Sandbox Doctor[/]\n"
                f"  bwrap binary      : {d['bwrap'] or 'MISSING'}\n"
                f"  userns restricted : {d['userns_restricted']}\n"
                f"  existing profiles : {profs}\n"
                f"  status            : {core.rx_escape(d['detail'])}"
            )
            if not d["ok"]:
                if d["existing_profiles"]:
                    msg += "\n[bold #f43f5e]⚠ Existing /usr/bin/bwrap AppArmor profile detected — avoid creating a duplicate profile (causes attachment collision).[/]"
                else:
                    msg += "\n[#94a3b8]Fix on Pop!_OS / Ubuntu 24.04: add /etc/apparmor.d/bwrap with `abi <abi/4.0>,` and `profile bwrap /usr/bin/bwrap flags=(unconfined) { userns, }` then `sudo apparmor_parser -r /etc/apparmor.d/bwrap`.[/]"
            stream.write(msg)
            return
        if cmd == "/memories":
            items = self.db.search_memories(self.state.project_name, arg, limit=12)
            if not items:
                stream.write("[#94a3b8]No saved project memories yet.[/]")
            else:
                lines = [f"[bold #c9a84c]⛧ Project Memories ({len(items)})[/]"]
                for m in items:
                    lines.append(f"  [{m['id']}] [#38bdf8]{m['kind']}[/] ({m['confirmation_state']}) — [bold]{core.rx_escape(m['title'])}[/]")
                stream.write("\n".join(lines))
            return
        if cmd == "/skills":
            from skills import discover_skills
            sk = discover_skills(self.state.project_dir)
            if not sk:
                stream.write("[#94a3b8]No SKILL.md files found in ~/.solynet/skills or .solynet/skills.[/]")
            else:
                lines = [f"[bold #c9a84c]⛧ Available Skills ({len(sk)})[/]"] + [f"  • [bold]{s.name}[/]: {core.rx_escape(s.description)}" for s in sk.values()]
                stream.write("\n".join(lines))
            return
        if cmd == "/help":
            stream.write(Markdown(
                "### ⛧ SolyNet Commands & Shortcuts\n"
                "* `/auto` · `/search` · `/plan` · `/coder` — Switch mode (or `Ctrl+O`)\n"
                "* `/chats` · `/chat <name>` · `/history` — List, resume, or view past chats\n"
                "* `/projects` · `/project <name>` — List or switch workspaces\n"
                "* `!<cmd>` · `/cat <file>` · `/copy` · `/ping` — Shell, file viewer, clipboard & health check\n"
                "* `/swap <role> <model>` · `/lock` · `/unlock` · `/export <dir>`\n"
                "* `/delchat <name>` · `/delproject <name>` · `/ghauth` · `/github`\n"
                "* `!<cmd>` · `/cat <file>` · `/copy` · `/ping` — Shell, file viewer, clipboard & health check\n"
                "* `/swap <role> <model>` · `/lock` · `/unlock` · `/export <dir>`\n"
                "* `/delchat <name>` · `/delproject <name>` · `/ghauth` · `/github`\n"
                "* `/clear` · `/files` · `/notes` · `/models` · `/undo` · `/exit`\n"
                "* **Keys:** `Enter` send · `Ctrl+J` newline · `F3`/`F4` sidebars · `Ctrl+L` clear · `Ctrl+D` quit"
            ))
            return
        if self.is_busy:
            stream.write("[#fbbf24]⟳ Wait for the current task to finish.[/]")
            return

        stream.write(f"\n[bold #f43f5e]┃[/] [bold #ffffff]{core.rx_escape(text)}[/]")
        self.is_busy = True
        self._busy_start = time.monotonic()
        self.busy_stage = "routing agents..."
        self.refresh_panels()
        pane_w = max(64, (stream.size.width or 100) - 6)
        if self.state.mode == "PLAN":
            self._run_stream_turn(text)
        elif self.state.mode in ("AUTO", "CODER"):
            self._run_coding_turn(text)
        elif self.state.mode == "SEARCH":
            self._run_search_turn(text)
        elif self.state.mode == "SEARCH":
            self._run_search_turn(text)
        else:
            self.run_worker(lambda: self._execute_query(text, pane_w), thread=True, group="agent", exclusive=True, exit_on_error=False)

    def _snapshot_files(self) -> dict[str, float]:
        snap = {}
        try:
            for f in self.state.project_dir.rglob("*"):
                if f.is_file() and ".git" not in f.parts and "__pycache__" not in f.parts and not f.name.startswith(".solynet"):
                    snap[f.relative_to(self.state.project_dir).as_posix()] = f.stat().st_mtime
        except Exception:
            pass
        return snap

    def _stream_ansi_line(self, ansi_line: str) -> None:
        stream = self.query_one("#chat-stream", ChatStream)
        plain = Text.from_ansi(ansi_line).plain
        if "Executing on NVIDIA NIM" in plain:
            return
        if "<tool_call>" in plain or "</tool_call>" in plain:
            ansi_line = re.sub(r"</?tool_call>", "", ansi_line)
        if "[RECON]" in plain:
            self.busy_stage = "recon · searching web..."
            self._update_topbar()
        elif "[ARCHITECT]" in plain or "PLANNER" in plain:
            self.busy_stage = "architect · planning..."
            self._update_topbar()
        elif any(k in plain for k in ("[ENGINEER]", "CODER", "Wrote ", "python3 ")):
            self.busy_stage = "engineer · writing & testing..."
            self._update_topbar()
        stream.write(Text.from_ansi(ansi_line))

    def _execute_query(self, query: str, pane_w: int) -> None:
        before = self._snapshot_files()
        writer = LiveStreamWriter(self)
        live_console = core.Console(file=writer, force_terminal=True, color_system="truecolor", width=pane_w)
        orig = core.console
        core.console = live_console
        err_msg = ""
        try:
            core.run_autonomous_relay(self.state, query)
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
        finally:
            writer.flush()
            core.console = orig
        after = self._snapshot_files()
        changed = [k for k, mt in after.items() if k not in before or before[k] != mt]
        self.call_from_thread(self._finish_query, changed, err_msg)

    def _finish_query(self, changed_files: list[str], err_msg: str) -> None:
        stream = self.query_one("#chat-stream", ChatStream)
        self.is_busy = False
        self.busy_stage = ""
        if err_msg:
            stream.write(f"\n[bold #f43f5e]✗ Error:[/] [#fca5a5]{core.rx_escape(err_msg)}[/]")
        if changed_files:
            stream.write("\n[bold #34d399]✦ Files Created / Modified:[/]")
            for rel in changed_files:
                fpath = self.state.project_dir / rel
                try:
                    code_txt = fpath.read_text(encoding="utf-8", errors="replace")[:3500]
                    stream.write(f"  [#38bdf8]▸ {rel}[/] [#71717a]({len(code_txt.splitlines())} lines)[/]")
                    stream.write(Markdown(f"```{fpath.suffix.lstrip('.') or 'text'}\n{code_txt}\n```"))
                except Exception:
                    stream.write(f"  [#38bdf8]▸ {rel}[/]")
        tree = self.query_one("#file-tree", GothicTree)
        tree.reload()
        tree.root.expand()
        self.refresh_panels()


if __name__ == "__main__":
    SolyNetGothicTUI().run()
