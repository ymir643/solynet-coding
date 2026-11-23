import asyncio
import json
import re
from pathlib import Path
from typing import Callable, Awaitable
from tools import WorkspaceTools, is_concurrency_safe
from context import build_repo_map, mask_old_observations
from tool_wire import TOOL_SCHEMAS, partition_tool_calls
from skills import format_skills_catalog
from explore import run_explore_subagent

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

    async def _exec_one(self, call, on_event) -> dict:
        tname, targs = call.name, call.args
        needs_ask = (not is_concurrency_safe(tname, targs)) and (
            self.approval_policy == "untrusted" or (self.approval_policy == "on-request" and tname == "run_shell")
        )
        if needs_ask and self.approval_cb is not None:
            ok_ap, ap_reason = await self.approval_cb(tname, targs)
            if not ok_ap:
                res = {"ok": False, "output": f"Permission denied for {tname}: {ap_reason}"}
                await on_event("tool", {"tool": tname, "args": targs, "result": res})
                return res
        if tname == "explore_codebase":
            out = await run_explore_subagent(self.core, self.state, self.router, targs.get("question", ""), targs.get("scope", ""))
            res = {"ok": True, "output": out}
        else:
            fn = getattr(self.tools, tname, None)
            res = await asyncio.to_thread(fn, **targs) if callable(fn) else {"ok": False, "output": f"Unknown tool: {tname}"}
        await on_event("tool", {"tool": tname, "args": targs, "result": res})
        return res

    async def run(self, user_prompt: str, history: list[dict], on_event: Callable[[str, dict], Awaitable[None]], max_steps: int = 8, session_id: str = "") -> str:
        sk_cat = format_skills_catalog(self.state.project_dir)
        sys_msg = SYSTEM_PROMPT + load_agents_md(self.state.project_dir) + (f"\n\n{sk_cat}" if sk_cat else "")
        rmap = build_repo_map(self.state.project_dir, budget_tokens=1024) if not history else ""
        rmap_blk = f"### Repository Map (PageRank Top Symbols)\n{rmap}\n\n" if rmap else ""
        messages = [{"role": "system", "content": sys_msg}]
        for h in history[-8:]:
            messages.append({"role": h["role"], "content": h["content"][:4000]})
        messages.append({"role": "user", "content": rmap_blk + inline_at_mentions(self.state.project_dir, user_prompt)})

        recent_sigs: list[str] = []
        fix_rounds, final_reply = 0, ""

        for step in range(1, max_steps + 1):
            await on_event("status", {"stage": f"coding · step {step}/{max_steps}"})
            eff_msgs = mask_old_observations(messages, keep_last_turns=10, batch_size=10)
            turn = await self.router.stream_turn(self.core, self.state, "coder", eff_msgs, tools=TOOL_SCHEMAS, session_id=session_id)
            raw, calls, tier = turn["text"], turn["tool_calls"], turn["tier"]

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

            # Doom-loop guard before running batch
            for c in calls:
                sig = f"{c.name}:{json.dumps(c.args, sort_keys=True)}"
                recent_sigs.append(sig)
                if len(recent_sigs) >= 3 and recent_sigs[-1] == recent_sigs[-2] == recent_sigs[-3]:
                    await on_event("doom", {"tool": c.name})
                    return f"Stopped by doom-loop breaker: `{c.name}` repeated 3 identical times.\n\nLast draft:\n{raw}"

            # Execute partitioned batches: READ_ONLY in parallel, WRITE/UNSAFE strictly serial
            results_map: dict[str, dict] = {}
            for is_parallel, batch in partition_tool_calls(calls, is_concurrency_safe):
                if is_parallel and len(batch) > 1:
                    batch_res = await asyncio.gather(*(self._exec_one(c, on_event) for c in batch))
                    for c, r in zip(batch, batch_res):
                        results_map[c.id] = r
                else:
                    for c in batch:
                        results_map[c.id] = await self._exec_one(c, on_event)

            if tier in (1, 2):
                messages.append({
                    "role": "assistant",
                    "content": raw or None,
                    "tool_calls": [{k: v for k, v in {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.args, sort_keys=True)}, "extra_content": getattr(c, "extra_content", None)}.items() if v is not None} for c in calls],
                })
                for c in calls:
                    r = results_map[c.id]
                    messages.append({"role": "tool", "tool_call_id": c.id, "name": c.name, "content": str(r.get("output", ""))[:3500]})
            else:
                messages.append({"role": "assistant", "content": raw})
                fb_out = "\n\n".join(f"[{c.name} -> {'OK' if results_map[c.id].get('ok') else 'ERR'}]\n{str(results_map[c.id].get('output', ''))[:3500]}" for c in calls)
                messages.append({"role": "user", "content": "Tool results:\n" + fb_out})
            final_reply = raw

        return final_reply
