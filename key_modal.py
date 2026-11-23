import json
from pathlib import Path
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label

PROVIDERS_FILE = Path.home() / "solynet" / ".providers.json"

class KeyManagerModal(ModalScreen[str]):
    BINDINGS = [Binding("escape", "cancel", "Close"), Binding("ctrl+s", "save_keys", "Save")]
    CSS = """
    KeyManagerModal { align: center middle; background: rgba(0, 0, 0, 0.78); }
    #key-box { width: 74; height: 85%; max-height: 32; background: #101016; border: round #5C1924; padding: 1 2; }
    #key-title { color: #C8A253; text-style: bold; }
    #key-sub { color: #71717a; padding-bottom: 1; }
    #key-list { height: 1fr; }
    .key-row { height: 3; align: left middle; }
    .key-lbl { width: 16; color: #cbd5e1; padding-top: 1; }
    .key-inp { width: 1fr; background: #050507; color: #f4f4f5; border: solid #27272a; }
    .key-inp:focus { border: solid #38bdf8; }
    #key-btns { height: 3; margin-top: 1; align: right middle; }
    Button { margin-left: 1; }
    """

    def __init__(self, state):
        super().__init__()
        self.state = state
        self.saved = json.loads(PROVIDERS_FILE.read_text("utf-8")) if PROVIDERS_FILE.exists() else {}

    def compose(self) -> ComposeResult:
        with Vertical(id="key-box"):
            yield Label("⛧ Free API Keys (6 Providers)", id="key-title")
            yield Label("Click any field to paste · Ctrl+S or Save & Exit to save · Esc to cancel.", id="key-sub")
            rows = [
                ("NVIDIA NIM", "nvidia", self.state.api_key or "", "nvapi-...", True),
                ("Groq", "groq", self.saved.get("groq", ""), "gsk_...", True),
                ("Gemini", "gemini", self.saved.get("gemini", ""), "AIza...", True),
                ("Cloudflare Key", "cf_token", self.saved.get("cf_token", ""), "CF Token...", True),
                ("Cloudflare ID", "cf_account", self.saved.get("cf_account", ""), "Account ID...", False),
                ("Cohere", "cohere", self.saved.get("cohere", ""), "Trial key...", True),
                ("Hugging Face", "huggingface", self.saved.get("huggingface", ""), "hf_...", True),
            ]
            with VerticalScroll(id="key-list"):
                for label, pid, val, ph, pwd in rows:
                    with Horizontal(classes="key-row"):
                        yield Label(label, classes="key-lbl")
                        yield Input(value=val, placeholder=ph, password=pwd, id=f"k-{pid}", classes="key-inp")
            with Horizontal(id="key-btns"):
                yield Button("Cancel", id="btn-cancel", variant="default")
                yield Button("Save & Exit", id="btn-save", variant="success")

    def action_cancel(self) -> None:
        self.dismiss("")

    def action_save_keys(self) -> None:
        self._do_save()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-cancel":
            self.dismiss("")
            return
        self._do_save()

    def _do_save(self) -> None:
        nv = self.query_one("#k-nvidia", Input).value.strip()
        if nv:
            self.state.api_key = nv
            self.state.save_config()
        keys = ("groq", "gemini", "cf_token", "cf_account", "cohere", "huggingface")
        data = {p: self.query_one(f"#k-{p}", Input).value.strip() for p in keys}
        PROVIDERS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
        active = (["nvidia"] if self.state.api_key else []) + [k for k in ("groq", "gemini", "cohere", "huggingface") if data.get(k)]
        if data.get("cf_token") and data.get("cf_account"):
            active.append("cloudflare")
        self.dismiss(", ".join(active) if active else "none")
