import json
import re
from dataclasses import dataclass

ALIASES = {"path": "file_path", "old_str": "old_string", "new_str": "new_string", "cmd": "command"}
ALLOWED_KEYS = {
    "read_file": {"file_path", "start_line", "end_line"},
    "edit_file": {"file_path", "content", "old_string", "new_string"},
    "glob_files": {"pattern"},
    "grep_files": {"query"},
    "run_shell": {"command", "timeout", "allow_net"},
    "web_search": {"query", "max_results"},
    "fetch_url": {"url"},
    "list_symbols": {"file_path"},
    "read_symbol": {"file_path", "symbol_name"},
    "lsp_definition": {"file_path", "line", "column"},
    "lsp_references": {"file_path", "line", "column"},
    "lsp_diagnostics": {"file_path"},
    "memory_search": {"query"},
    "memory_save": {"kind", "title", "content"},
    "read_skill": {"name"},
    "explore_codebase": {"question", "scope"},
}

def _fn(name: str, desc: str, props: dict, req: list[str]) -> dict:
    return {
        "type": "function",
        "function": {"name": name, "description": desc, "parameters": {"type": "object", "properties": props, "required": req}},
    }

TOOL_SCHEMAS = [
    _fn("read_file", "Read lines from a workspace file.", {"file_path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, ["file_path"]),
    _fn("edit_file", "Write a new/small file with content, or patch an existing file with old_string+new_string.", {"file_path": {"type": "string"}, "content": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"}}, ["file_path"]),
    _fn("glob_files", "List workspace files matching a glob pattern.", {"pattern": {"type": "string"}}, ["pattern"]),
    _fn("grep_files", "Search workspace files using a regex query.", {"query": {"type": "string"}}, ["query"]),
    _fn("run_shell", "Run a shell command inside the Bubblewrap sandbox.", {"command": {"type": "string"}, "timeout": {"type": "integer"}, "allow_net": {"type": "boolean"}}, ["command"]),
    _fn("web_search", "Search the live web for documentation or facts.", {"query": {"type": "string"}, "max_results": {"type": "integer"}}, ["query"]),
    _fn("fetch_url", "Fetch clean Markdown from an http(s) URL.", {"url": {"type": "string"}}, ["url"]),
    _fn("list_symbols", "List classes and functions with line ranges in a Python file.", {"file_path": {"type": "string"}}, ["file_path"]),
    _fn("read_symbol", "Read the exact source of a named class or function.", {"file_path": {"type": "string"}, "symbol_name": {"type": "string"}}, ["file_path", "symbol_name"]),
    _fn("lsp_definition", "Go to definition via Python LSP.", {"file_path": {"type": "string"}, "line": {"type": "integer"}, "column": {"type": "integer"}}, ["file_path", "line"]),
    _fn("lsp_references", "Find all references via Python LSP.", {"file_path": {"type": "string"}, "line": {"type": "integer"}, "column": {"type": "integer"}}, ["file_path", "line"]),
    _fn("lsp_diagnostics", "Get Python LSP type diagnostics for a file.", {"file_path": {"type": "string"}}, ["file_path"]),
    _fn("memory_search", "Search cross-session project memories.", {"query": {"type": "string"}}, ["query"]),
    _fn("memory_save", "Save a reusable project memory or bug-prevention directive.", {"kind": {"type": "string"}, "title": {"type": "string"}, "content": {"type": "string"}}, ["title", "content"]),
    _fn("read_skill", "Load full instructions for an available SKILL.md.", {"name": {"type": "string"}}, ["name"]),
    _fn("explore_codebase", "Delegate wide read-only codebase search to a fast Explore subagent.", {"question": {"type": "string"}, "scope": {"type": "string"}}, ["question"]),
]


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict
    extra_content: dict | None = None


def normalize_tool_args(name: str, raw: dict) -> dict:
    if not isinstance(raw, dict):
        return {}
    mapped = {ALIASES.get(k, k): v for k, v in raw.items()}
    allowed = ALLOWED_KEYS.get(name)
    return {k: v for k, v in mapped.items() if k in allowed} if allowed else mapped


def peel_json_objects(raw: str) -> list[dict]:
    s, dec, pos, objs = raw.strip(), json.JSONDecoder(), 0, []
    while pos < len(s):
        while pos < len(s) and s[pos].isspace():
            pos += 1
        if pos >= len(s):
            break
        try:
            val, nxt = dec.raw_decode(s, pos)
            if isinstance(val, dict):
                objs.append(val)
            pos = nxt
        except json.JSONDecodeError:
            break
    return objs


class StreamingToolAssembler:
    """Assembles OpenAI/Groq/Gemini/NIM/Cohere/CF streaming tool_calls deltas safely."""
    def __init__(self):
        self._slots: list[dict] = []
        self._idx_map: dict[int, int] = {}

    def feed(self, deltas: list[dict]) -> None:
        for tc in deltas or []:
            idx = tc.get("index")
            tc_id = (tc.get("id") or "").strip()
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            arg_part = fn.get("arguments") or ""

            slot = None
            if idx is not None and idx in self._idx_map:
                cand = self._slots[self._idx_map[idx]]
                if (tc_id and cand["id"] and tc_id != cand["id"]) or (not tc_id and name and cand["name"] and cand["args"].strip().endswith("}")):
                    slot = {"id": "", "name": "", "args": "", "extra": None}
                    self._slots.append(slot)
                    self._idx_map[idx] = len(self._slots) - 1
                else:
                    slot = cand
            elif idx is None:
                if tc_id and self._slots and self._slots[-1]["id"] == tc_id:
                    slot = self._slots[-1]
                elif not tc_id and not name and self._slots:
                    slot = self._slots[-1]
                else:
                    slot = {"id": "", "name": "", "args": "", "extra": None}
                    self._slots.append(slot)
            else:
                slot = {"id": "", "name": "", "args": "", "extra": None}
                self._slots.append(slot)
                self._idx_map[idx] = len(self._slots) - 1

            if tc.get("extra_content") and not slot.get("extra"):
                slot["extra"] = tc["extra_content"]
            if tc_id:
                slot["id"] = tc_id
            if name:
                slot["name"] += name if not slot["name"] else ("" if slot["name"] == name else name)
            if arg_part:
                slot["args"] += arg_part

    def finalize(self) -> list[ToolCall]:
        calls = []
        for i, s in enumerate(self._slots):
            name = s["name"].strip()
            if not name:
                continue
            raw = s["args"].strip()
            if not raw:
                objs = [{}]
            else:
                try:
                    parsed = json.loads(raw)
                    objs = [parsed] if isinstance(parsed, dict) else []
                except json.JSONDecodeError:
                    objs = peel_json_objects(raw)
            for k, obj in enumerate(objs):
                base_id = s["id"] or f"call_{i}_{name}"
                cid = f"{base_id}_{k}" if len(objs) > 1 else base_id
                calls.append(ToolCall(id=cid, name=name, args=normalize_tool_args(name, obj), extra_content=s.get("extra")))
        return calls


def extract_fallback_tool_calls(text: str) -> list[ToolCall]:
    """Tier 3 content parser for fenced ```tool / ```json, <tool_call>, and <invoke>."""
    calls, blocks = [], re.findall(r"`{3}(?:tool|json)\s*(\{[\s\S]*?\})\s*`{3}", text)
    if not blocks:
        blocks = re.findall(r"<tool_call>\s*(\{[\s\S]*?\})\s*</tool_call>", text)
    for i, b in enumerate(blocks):
        try:
            obj = json.loads(b)
            if isinstance(obj, dict) and "tool" in obj:
                name = str(obj["tool"]).strip()
                raw_a = obj.get("args") if isinstance(obj.get("args"), dict) else {k: v for k, v in obj.items() if k != "tool"}
                calls.append(ToolCall(id=f"fb_{i}_{name}", name=name, args=normalize_tool_args(name, raw_a)))
        except json.JSONDecodeError:
            continue
    if not calls:
        for i, (name, raw_j) in enumerate(re.findall(r"<(?:function|invoke)[=\s]+[\"']?([A-Za-z0-9_]+)[\"']?\s*>\s*(\{[\s\S]*?\})\s*</(?:function|invoke)>", text)):
            for obj in peel_json_objects(raw_j):
                calls.append(ToolCall(id=f"xml_{i}_{name}", name=name, args=normalize_tool_args(name, obj)))
    return calls


def recover_groq_failed_generation(err_body: str) -> tuple[list[ToolCall], str]:
    """Tier 2 recovery for Groq HTTP 400 tool_use_failed without assuming valid JSON."""
    try:
        err = json.loads(err_body).get("error") or {}
    except Exception:
        return [], ""
    if err.get("code") != "tool_use_failed":
        return [], ""
    fg = str(err.get("failed_generation") or "").strip()
    if not fg:
        return [], ""
    calls = extract_fallback_tool_calls(fg)
    if not calls:
        for i, obj in enumerate(peel_json_objects(fg)):
            name = str(obj.get("name") or obj.get("tool") or "").strip()
            if name:
                raw_a = obj.get("arguments") or obj.get("args") or {}
                if isinstance(raw_a, str):
                    raw_a = (peel_json_objects(raw_a) or [{}])[0]
                calls.append(ToolCall(id=f"groq_{i}_{name}", name=name, args=normalize_tool_args(name, raw_a)))
    return calls, ("" if calls else fg)


def partition_tool_calls(calls: list[ToolCall], is_safe_fn) -> list[tuple[bool, list[ToolCall]]]:
    """Fail-closed partitioning: consecutive READ_ONLY calls parallelize; writes/shell serialize."""
    batches: list[tuple[bool, list[ToolCall]]] = []
    for c in calls:
        safe = bool(is_safe_fn(c.name, c.args))
        if safe and batches and batches[-1][0]:
            batches[-1][1].append(c)
        else:
            batches.append((safe, [c]))
    return batches


def sanitize_tools_for_provider(tools: list[dict] | None, provider: str) -> list[dict] | None:
    if not tools or provider != "cohere":
        return tools
    bad_keys = {"allOf", "oneOf", "not", "minimum", "maximum", "minItems", "maxItems", "minLength", "maxLength"}
    def _clean(obj):
        if isinstance(obj, dict):
            return {k: _clean(v) for k, v in obj.items() if k not in bad_keys}
        if isinstance(obj, list):
            return [_clean(x) for x in obj]
        return obj
    return _clean(tools)
