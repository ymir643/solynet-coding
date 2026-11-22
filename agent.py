import json
import re
from pathlib import Path
from typing import Callable, Awaitable
from tools import WorkspaceTools, is_concurrency_safe
from context import build_repo_map, mask_old_observations

FENCE = "`" * 3
SYSTEM_PROMPT = (
    "You are SolyNet, an expert linear terminal coding agent.\n"
    "You have ONE unified workspace toolset. To invoke a tool, emit a fenced JSON block:\n"
    f"{FENCE}tool\n"
    '{"tool": "<name>", "args": { ... }}\n'
    f"{FENCE}\n"
    "Available tools:\n"
    '1. read_file: {"file_path": "rel/path", "start_line": 1, "end_line": 240}\n'
    '2. edit_file: {"file_path": "rel/path", "content": "..."} for new or <400-line files, '
    'OR {"file_path": "rel/path", "old_string": "...", "new_string": "..."} for targeted edits on larger files.\n'
    '3. glob_files: {"pattern": "*.py"}\n'
    '4. grep_files: {"query": "regex"}\n'
    '5. run_shell: {"command": "python3 script.py"}\n'
    '6. web_search: {"query": "search terms"}\n'
    '7. fetch_url: {"url": "https://..."}\n\n'
    "Rules:\n"
    "- Read files before editing existing code.\n"
    "- Make surgical edits and verify your code works before giving your final answer.\n"
    "- When project instructions or memories disagree with existing codebase code, existing code takes precedence; follow the code and report the conflict.\n"
    "- Always implement solutions to meet functional requirements while also being secure.\n"
    "- When the task is complete and no more tools are needed, answer clearly in concise Markdown with ZERO tool blocks."
)


def load_agents_md(root: Path) -> str:
    p = Path(root) / "AGENTS.md"
    if p.is_file():
        return f"\n\n### Project Rules (AGENTS.md)\n{p.read_text('utf-8', 'replace')[:4000]}"
    return ""


def inline_at_mentions(root: Path, prompt: str) -> str:
    root = Path(root).resolve()
    refs = re.findall(r"@([A-Za-z0-9_./-]+)", prompt)
    attached = []
    for rel in dict.fromkeys(refs):
        fp = (root / rel).resolve()
        if fp.is_file() and root in fp.parents:
            body = fp.read_text("utf-8", "replace")[:6000]
            attached.append(f"--- Attached @{rel} ---\n{body}")
    return prompt + ("\n\n" + "\n\n".join(attached) if attached else "")


def extract_tool_calls(text: str) -> list[dict]:
    blocks = re.findall(r"`{3}(?:tool|json)\s*(\{[\s\S]*?\})\s*`{3}", text)
    if not blocks:
        blocks = re.findall(r"<tool_call>\s*(\{[\s\S]*?\})\s*</tool_call>", text)
    calls = []
    for b in blocks:
        try:
            obj = json.loads(b)
            if isinstance(obj, dict) and "tool" in obj:
                args = obj.get("args") if isinstance(obj.get("args"), dict) else {k: v for k, v in obj.items() if k != "tool"}
                calls.append({"tool": str(obj["tool"]).strip(), "args": args})
        except json.JSONDecodeError:
            continue
    return calls


class CodingAgent:
    def __init__(self, core, state, router, sandbox_mode: str = "workspace-write", approval_policy: str = "on-request", approval_cb=None):
        self.core = core
        self.state = state
        self.router = router
        self.tools = WorkspaceTools(state.project_dir, sandbox_mode=sandbox_mode)
        self.approval_policy = approval_policy
        self.approval_cb = approval_cb

    async def run(
        self,
        user_prompt: str,
        history: list[dict],
        on_event: Callable[[str, dict], Awaitable[None]],
        max_steps: int = 8,
        session_id: str = "",
    ) -> str:
        sys_msg = SYSTEM_PROMPT + load_agents_md(self.state.project_dir)
        rmap = build_repo_map(self.state.project_dir, budget_tokens=1024) if not history else ""
        rmap_blk = f"### Repository Map (PageRank Top Symbols)\n{rmap}\n\n" if rmap else ""
        messages = [{"role": "system", "content": sys_msg}]
        for h in history[-8:]:
            messages.append({"role": h["role"], "content": h["content"][:4000]})
        messages.append({"role": "user", "content": rmap_blk + inline_at_mentions(self.state.project_dir, user_prompt)})

        recent_sigs: list[str] = []
        fix_rounds = 0
        final_reply = ""

        for step in range(1, max_steps + 1):
            await on_event("status", {"stage": f"coding · step {step}/{max_steps}"})
            chunks = []
            eff_msgs = mask_old_observations(messages, keep_last_turns=10, batch_size=10)
            async for tok in self.router.stream_chat(self.core, self.state, "coder", eff_msgs, session_id=session_id):
                chunks.append(tok)
            raw = "".join(chunks).strip()
            calls = extract_tool_calls(raw)

            if not calls:
                if self.tools.edited_files and fix_rounds < 3:
                    passed, report = self.tools.verify_workspace()
                    await on_event("verify", {"passed": passed, "report": report})
                    if not passed:
                        fix_rounds += 1
                        messages.append({"role": "assistant", "content": raw})
                        messages.append({"role": "user", "content": f"Automated verification failed (attempt {fix_rounds}/3). Fix these errors:\n{report}"})
                        continue
                final_reply = raw
                break

            messages.append({"role": "assistant", "content": raw})
            tool_outputs = []
            for call in calls:
                tname, targs = call["tool"], call["args"]
                sig = f"{tname}:{json.dumps(targs, sort_keys=True)}"
                recent_sigs.append(sig)
                if len(recent_sigs) >= 3 and recent_sigs[-1] == recent_sigs[-2] == recent_sigs[-3]:
                    await on_event("doom", {"tool": tname})
                    return f"Stopped by doom-loop breaker: `{tname}` repeated 3 identical times.\n\nLast draft:\n{raw}"

                needs_ask = (not is_concurrency_safe(tname, targs)) and (
                    self.approval_policy == "untrusted" or (self.approval_policy == "on-request" and tname == "run_shell")
                )
                if needs_ask and self.approval_cb is not None:
                    ok_ap, ap_reason = await self.approval_cb(tname, targs)
                    if not ok_ap:
                        res = {"ok": False, "output": f"Permission denied for {tname}: {ap_reason}"}
                        await on_event("tool", {"tool": tname, "args": targs, "result": res})
                        tool_outputs.append(f"[{tname} -> DENIED]\n{res['output']}")
                        continue
                fn = getattr(self.tools, tname, None)
                res = fn(**targs) if callable(fn) else {"ok": False, "output": f"Unknown tool: {tname}"}
                await on_event("tool", {"tool": tname, "args": targs, "result": res})
                tool_outputs.append(f"[{tname} -> {'OK' if res.get('ok') else 'ERR'}]\n{res.get('output', '')[:3500]}")

            messages.append({"role": "user", "content": "Tool results:\n" + "\n\n".join(tool_outputs)})
            final_reply = raw

        return final_reply
