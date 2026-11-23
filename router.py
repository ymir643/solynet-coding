import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import AsyncIterator
import httpx


def parse_cooldown(headers: dict, default: float = 30.0) -> float:
    raw = (
        headers.get("retry-after")
        or headers.get("x-ratelimit-reset-after")
        or headers.get("x-ratelimit-reset-requests")
        or ""
    ).strip().lower()
    if not raw:
        return default
    try:
        return max(5.0, min(float(raw), 180.0))
    except ValueError:
        m = re.findall(r"(\d+(?:\.\d+)?)\s*(ms|s|m)", raw)
        if not m:
            return default
        sec = sum(float(v) * (0.001 if u == "ms" else 60.0 if u == "m" else 1.0) for v, u in m)
        return max(5.0, min(sec, 180.0))


@dataclass
class CircuitBreaker:
    state: str = "CLOSED"
    open_until: float = 0.0
    half_open_busy: bool = False
    last_error: str = ""

    def allow(self) -> bool:
        now = time.monotonic()
        if self.state == "CLOSED":
            return True
        if self.state == "OPEN":
            if now >= self.open_until:
                self.state = "HALF_OPEN"
                self.half_open_busy = True
                return True
            return False
        if not self.half_open_busy:
            self.half_open_busy = True
            return True
        return False

    def record_success(self) -> None:
        self.state, self.open_until, self.half_open_busy, self.last_error = "CLOSED", 0.0, False, ""

    def record_failure(self, reason: str, cooldown: float = 30.0) -> None:
        self.state, self.open_until, self.half_open_busy, self.last_error = "OPEN", time.monotonic() + cooldown, False, reason[:80]


@dataclass
class LatencyStats:
    ewma_ttft_s: float = 1.5
    arrivals: deque = field(default_factory=deque)

    def record_arrival(self) -> None:
        now = time.monotonic()
        self.arrivals.append(now)
        while self.arrivals and now - self.arrivals[0] > 60.0:
            self.arrivals.popleft()

    def update_ttft(self, ttft_s: float, alpha: float = 0.3) -> None:
        self.ewma_ttft_s = self.ewma_ttft_s + alpha * (ttft_s - self.ewma_ttft_s)

    def score(self) -> float:
        now = time.monotonic()
        while self.arrivals and now - self.arrivals[0] > 60.0:
            self.arrivals.popleft()
        norm_ttft = min(1.0, max(0.0, (self.ewma_ttft_s - 1.0) / 3.0))
        norm_rate = min(1.0, max(0.0, (len(self.arrivals) / 60.0) / 8.0))
        return 0.7 * norm_ttft + 0.3 * norm_rate


def normalize_payload(provider: str, model_id: str, messages: list[dict], temp: float, effort: str, stream: bool = True, tools: list[dict] | None = None) -> dict:
    clean_msgs = []
    for m in messages:
        cm = {"role": m["role"], "content": m.get("content", "")}
        if m["role"] == "assistant" and m.get("tool_calls"):
            cm["tool_calls"] = m["tool_calls"]
            if not cm["content"]:
                cm["content"] = None
        if m["role"] == "tool":
            if m.get("tool_call_id"):
                cm["tool_call_id"] = m["tool_call_id"]
            if provider == "gemini" and m.get("name"):
                cm["name"] = m["name"]
        clean_msgs.append(cm)
    if provider == "groq" and temp == 0:
        temp = 1e-8
    if provider == "gemini":
        max_tok = 32768 if effort == "high" else 16384
    else:
        max_tok = 8192
    payload = {"model": model_id, "messages": clean_msgs, "temperature": temp, "max_tokens": max_tok, "stream": stream}
    lvl = effort if effort in ("low", "medium", "high") else "medium"
    if provider == "groq" and "gpt-oss" in model_id.lower():
        payload["reasoning_effort"] = lvl
    elif provider == "gemini":
        payload["reasoning_effort"] = lvl
    for bad in ("logprobs", "logit_bias", "top_logprobs", "prompt_cache_key"):
        payload.pop(bad, None)
    if tools:
        from tool_wire import sanitize_tools_for_provider
        payload["tools"] = sanitize_tools_for_provider(tools, provider)
        payload["tool_choice"] = "auto"
        # Never send parallel_tool_calls to Cohere (HTTP 422)
    return payload


class SmartRouter:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self.breakers: dict[str, CircuitBreaker] = {}
        self.latency: dict[str, LatencyStats] = {}
        self.last_provider: str = ""
        self.last_model: str = ""
        self.last_latency_ms: int = 0
        self.last_cached_tokens: int = 0
        self.last_prompt_tokens: int = 0

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            limits = httpx.Limits(max_connections=200, max_keepalive_connections=40, keepalive_expiry=30.0)
            timeout = httpx.Timeout(connect=12.0, read=120.0, write=15.0, pool=15.0)
            self._client = httpx.AsyncClient(
                http2=(self._transport is None),
                limits=limits,
                timeout=timeout,
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    def breaker(self, provider: str) -> CircuitBreaker:
        return self.breakers.setdefault(provider, CircuitBreaker())

    def stats(self, key: str) -> LatencyStats:
        return self.latency.setdefault(key, LatencyStats())

    def status_summary(self) -> dict[str, str]:
        now = time.monotonic()
        return {
            p: (f"OPEN ({int(b.open_until - now)}s)" if b.state == "OPEN" and now < b.open_until else b.state)
            for p, b in self.breakers.items()
        }

    def _extract_cache_usage(self, usage: dict) -> None:
        if not isinstance(usage, dict):
            return
        pt = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
        ct = (
            (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
            or usage.get("total_cached_tokens")
            or usage.get("cache_read_input_tokens")
            or 0
        )
        if pt:
            self.last_prompt_tokens = int(pt)
        if ct is not None:
            self.last_cached_tokens = int(ct)

    async def stream_chat(
        self, core, state, role: str, messages: list[dict], temp: float = 0.2, session_id: str = ""
    ) -> AsyncIterator[str]:
        effort = getattr(state, "effort", "medium")
        raw_cands = list(core.MODELS[role]["candidates"])
        ranked = sorted(enumerate(raw_cands), key=lambda pair: (round(self.stats(pair[1]).score(), 3), pair[0]))
        read_t = 120.0 if effort == "high" else 60.0
        req_timeout = httpx.Timeout(connect=12.0, read=read_t, write=15.0, pool=15.0)
        client = self._get_client()
        errors = []

        for _, raw_id in ranked:
            provider, model_id = raw_id.split("::", 1) if "::" in raw_id else ("nvidia", raw_id)
            api_key, url = core.get_provider_creds(state, provider)
            if not api_key or not url:
                continue
            cb = self.breaker(provider)
            if not cb.allow():
                errors.append(f"{provider}: circuit OPEN")
                continue

            st = self.stats(raw_id)
            st.record_arrival()
            payload = normalize_payload(provider, model_id, messages, temp, effort, stream=True)
            body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            if provider == "cloudflare" and session_id:
                headers["x-session-affinity"] = session_id

            t0 = time.monotonic()
            emitted = False
            reasoning_buf = []
            try:
                async with client.stream("POST", url, headers=headers, content=body, timeout=req_timeout) as resp:
                    if resp.status_code != 200:
                        err_body = (await resp.aread()).decode("utf-8", "replace")[:120]
                        cd = 300.0 if resp.status_code in (401, 403) else parse_cooldown(dict(resp.headers), 30.0)
                        cb.record_failure(f"HTTP {resp.status_code}", cooldown=cd)
                        errors.append(f"{provider}/{model_id}: HTTP {resp.status_code} ({err_body})")
                        continue
                    async for line in resp.aiter_lines():
                        s = line.strip()
                        if not s.startswith("data:"):
                            continue
                        data_str = s[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("usage"):
                            self._extract_cache_usage(chunk["usage"])
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        tok = delta.get("content")
                        if tok:
                            if not emitted:
                                ttft = time.monotonic() - t0
                                st.update_ttft(ttft)
                                self.last_provider, self.last_model = provider, model_id
                                self.last_latency_ms = int(ttft * 1000)
                                emitted = True
                            yield tok
                        elif delta.get("reasoning_content"):
                            reasoning_buf.append(delta["reasoning_content"])
                if emitted:
                    cb.record_success()
                    return
                if reasoning_buf:
                    ttft = time.monotonic() - t0
                    st.update_ttft(ttft)
                    self.last_provider, self.last_model = provider, model_id
                    self.last_latency_ms = int(ttft * 1000)
                    cb.record_success()
                    yield "".join(reasoning_buf)
                    return
                cb.record_failure("empty stream", cooldown=20.0)
            except Exception as e:
                if emitted:
                    return
                cb.record_failure(type(e).__name__, cooldown=30.0)
                errors.append(f"{provider}/{model_id}: {type(e).__name__}")

        raise RuntimeError("All providers failed:\n" + "\n".join(errors))

    async def stream_turn(
        self, core, state, role: str, messages: list[dict], tools: list[dict] | None = None,
        temp: float = 0.2, session_id: str = "", on_text=None,
    ) -> dict:
        from tool_wire import StreamingToolAssembler, extract_fallback_tool_calls, recover_groq_failed_generation
        effort = getattr(state, "effort", "medium")
        raw_cands = list(core.MODELS[role]["candidates"])
        ranked = sorted(enumerate(raw_cands), key=lambda pair: (round(self.stats(pair[1]).score(), 3), pair[0]))
        req_timeout = httpx.Timeout(connect=12.0, read=120.0 if effort == "high" else 60.0, write=15.0, pool=15.0)
        client = self._get_client()
        errors = []

        for _, raw_id in ranked:
            provider, model_id = raw_id.split("::", 1) if "::" in raw_id else ("nvidia", raw_id)
            api_key, url = core.get_provider_creds(state, provider)
            if not api_key or not url:
                continue
            cb = self.breaker(provider)
            if not cb.allow():
                errors.append(f"{provider}: circuit OPEN")
                continue

            st = self.stats(raw_id)
            st.record_arrival()
            payload = normalize_payload(provider, model_id, messages, temp, effort, stream=True, tools=tools)
            body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            if provider == "cloudflare" and session_id:
                headers["x-session-affinity"] = session_id

            t0 = time.monotonic()
            text_parts, reasoning_parts, asm = [], [], StreamingToolAssembler()
            first_seen = False
            try:
                async with client.stream("POST", url, headers=headers, content=body, timeout=req_timeout) as resp:
                    if resp.status_code != 200:
                        err_body = (await resp.aread()).decode("utf-8", "replace")
                        if provider == "groq" and resp.status_code == 400:
                            rec_calls, rec_txt = recover_groq_failed_generation(err_body)
                            if rec_calls or rec_txt:
                                self.last_provider, self.last_model = provider, model_id
                                self.last_latency_ms = int((time.monotonic() - t0) * 1000)
                                cb.record_success()
                                return {"text": rec_txt, "tool_calls": rec_calls, "tier": 2, "provider": provider, "model": model_id}
                        cd = 300.0 if resp.status_code in (401, 403) else parse_cooldown(dict(resp.headers), 30.0)
                        cb.record_failure(f"HTTP {resp.status_code}", cooldown=cd)
                        errors.append(f"{provider}/{model_id}: HTTP {resp.status_code} ({err_body[:120]})")
                        continue
                    async for line in resp.aiter_lines():
                        s = line.strip()
                        if not s.startswith("data:"):
                            continue
                        data_str = s[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
                        if chunk.get("usage"):
                            self._extract_cache_usage(chunk["usage"])
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue
                        delta = choices[0].get("delta") or {}
                        if delta.get("tool_calls"):
                            if not first_seen:
                                first_seen = True
                                st.update_ttft(time.monotonic() - t0)
                            asm.feed(delta["tool_calls"])
                        tok = delta.get("content")
                        if tok:
                            if not first_seen:
                                first_seen = True
                                st.update_ttft(time.monotonic() - t0)
                            text_parts.append(tok)
                            if on_text is not None:
                                await on_text(tok)
                        elif delta.get("reasoning_content"):
                            reasoning_parts.append(delta["reasoning_content"])

                native_calls = asm.finalize()
                full_text = "".join(text_parts).strip() or ("".join(reasoning_parts).strip() if not native_calls else "")
                if native_calls or full_text:
                    self.last_provider, self.last_model = provider, model_id
                    self.last_latency_ms = int((time.monotonic() - t0) * 1000)
                    cb.record_success()
                    if native_calls:
                        return {"text": full_text, "tool_calls": native_calls, "tier": 1, "provider": provider, "model": model_id}
                    fb_calls = extract_fallback_tool_calls(full_text)
                    return {"text": full_text, "tool_calls": fb_calls, "tier": (3 if fb_calls else 1), "provider": provider, "model": model_id}
                cb.record_failure("empty stream", cooldown=20.0)
            except Exception as e:
                if text_parts:
                    return {"text": "".join(text_parts).strip(), "tool_calls": [], "tier": 1, "provider": provider, "model": model_id}
                cb.record_failure(type(e).__name__, cooldown=30.0)
                errors.append(f"{provider}/{model_id}: {type(e).__name__}")

        raise RuntimeError("All providers failed:\n" + "\n".join(errors))


def classify_complexity(user_prompt: str, mode: str = "AUTO", effort: str = "medium", retry_count: int = 0) -> str:
    """Zero-latency 4-tier heuristic router on raw user prompt (strips harness boilerplate)."""
    if retry_count >= 2 or effort == "high":
        return "REASONING"
    q = (user_prompt or "").strip().lower()
    if mode == "SEARCH":
        return "SIMPLE"
    at_refs = len(re.findall(r"@[A-Za-z0-9_./-]+", user_prompt or ""))
    complex_kw = ("refactor", "redesign", "architect", "migrate", "concurrency", "deadlock", "race condition", "multi-file")
    if at_refs >= 3 or any(k in q for k in complex_kw) or len(q) > 450:
        return "COMPLEX"
    if mode == "PLAN" and at_refs == 0 and len(q) < 120:
        return "SIMPLE"
    return "MEDIUM"
