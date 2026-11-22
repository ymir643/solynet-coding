import asyncio
import json
from tools import WorkspaceTools, READ_ONLY_TOOLS
from tool_wire import TOOL_SCHEMAS, partition_tool_calls

EXPLORE_TOOLS = [s for s in TOOL_SCHEMAS if s["function"]["name"] in READ_ONLY_TOOLS and s["function"]["name"] not in ("web_search", "fetch_url")]

EXPLORE_PROMPT = (
    "You are SolyNet Explore, a fast strictly read-only codebase investigator.\n"
    "Use glob_files, grep_files, list_symbols, read_symbol, read_file, and LSP tools to answer the question.\n"
    "You CANNOT edit files or run shell commands.\n"
    "Finish within 6 turns and return a concise structured report with exact file paths, line ranges, and key symbol names."
)


async def run_explore_subagent(core, state, router, question: str, scope: str = "", max_turns: int = 6) -> str:
    wt = WorkspaceTools(state.project_dir, sandbox_mode="read-only")
    q_text = f"Scope: {scope}\nQuestion: {question}" if scope else question
    messages = [
        {"role": "system", "content": EXPLORE_PROMPT},
        {"role": "user", "content": q_text},
    ]

    for _ in range(max_turns):
        turn = await router.stream_turn(core, state, "search", messages, tools=EXPLORE_TOOLS, temp=0.1)
        raw, calls, tier = turn["text"], turn["tool_calls"], turn["tier"]
        if not calls:
            return raw or "(Explore subagent returned no findings.)"

        safe_calls = [c for c in calls if c.name in READ_ONLY_TOOLS]
        if not safe_calls:
            return raw or "(Explore subagent attempted non-read-only action and stopped.)"

        results_map = {}
        for _, batch in partition_tool_calls(safe_calls, lambda n, a=None: True):
            res_list = await asyncio.gather(*(asyncio.to_thread(getattr(wt, c.name), **c.args) for c in batch if hasattr(wt, c.name)))
            for c, r in zip(batch, res_list):
                results_map[c.id] = r

        if tier in (1, 2):
            messages.append({
                "role": "assistant",
                "content": raw or None,
                "tool_calls": [{"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.args, sort_keys=True)}} for c in safe_calls],
            })
            for c in safe_calls:
                messages.append({"role": "tool", "tool_call_id": c.id, "name": c.name, "content": str(results_map.get(c.id, {}).get("output", ""))[:3000]})
        else:
            messages.append({"role": "assistant", "content": raw})
            fb = "\n\n".join(f"[{c.name}]\n{str(results_map.get(c.id, {}).get('output', ''))[:3000]}" for c in safe_calls)
            messages.append({"role": "user", "content": "Tool results:\n" + fb})

    return "Explore subagent reached max_turns=6 without final summary."
