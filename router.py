import json
import re
import time
from dataclasses import dataclass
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
        self.state = "CLOSED"
        self.open_until = 0.0
        self.half_open_busy = False
        self.last_error = ""

    def record_failure(self, reason: str, cooldown: float = 30.0) -> None:
        self.state = "OPEN"
        self.open_until = time.monotonic() + cooldown
        self.half_open_busy = False
        self.last_error = reason[:80]


def normalize_payload(provider: str, model_id: str, messages: list[dict], temp: float, effort: str, stream: bool = True) -> dict:
    clean_msgs = [{"role": m["role"], "content": m["content"]} for m in messages]
    if provider == "groq" and temp == 0:
        temp = 1e-8
    max_tok = 16384 if (provider == "gemini" and effort in ("medium", "high")) else 8192
    payload = {"model": model_id, "messages": clean_msgs, "temperature": temp, "max_tokens": max_tok, "stream": stream}
    lvl = effort if effort in ("low", "medium", "high") else "medium"
    if provider == "groq" and "gpt-oss" in model_id.lower():
        payload["reasoning_effort"] = lvl
    elif provider == "gemini":
        payload["reasoning_effort"] = lvl
    return payload


class SmartRouter:
    def __init__(self):
        self.breakers: dict[str, CircuitBreaker] = {}
        self.last_provider: str = ""
        self.last_model: str = ""
        self.last_latency_ms: int = 0

    def breaker(self, provider: str) -> CircuitBreaker:
        return self.breakers.setdefault(provider, CircuitBreaker())

    def status_summary(self) -> dict[str, str]:
        now = time.monotonic()
        out = {}
        for p, b in self.breakers.items():
            if b.state == "OPEN" and now < b.open_until:
                out[p] = f"OPEN ({int(b.open_until - now)}s)"
            else:
                out[p] = b.state
        return out

    async def stream_chat(self, core, state, role: str, messages: list[dict], temp: float = 0.2) -> AsyncIterator[str]:
        effort = getattr(state, "effort", "medium")
        candidates = core.MODELS[role]["candidates"]
        errors = []
        timeout = httpx.Timeout(connect=12.0, read=120.0 if effort == "high" else 60.0, write=15.0, pool=15.0)

        async with httpx.AsyncClient(timeout=timeout) as client:
            for raw_id in candidates:
                provider, model_id = raw_id.split("::", 1) if "::" in raw_id else ("nvidia", raw_id)
                api_key, url = core.get_provider_creds(state, provider)
                if not api_key or not url:
                    continue
                cb = self.breaker(provider)
                if not cb.allow():
                    errors.append(f"{provider}: circuit OPEN")
                    continue

                payload = normalize_payload(provider, model_id, messages, temp, effort, stream=True)
                headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
                t0 = time.monotonic()
                emitted = False
                reasoning_buf = []
                try:
                    async with client.stream("POST", url, headers=headers, json=payload) as resp:
                        if resp.status_code != 200:
                            body = (await resp.aread()).decode("utf-8", "replace")[:120]
                            cd = 300.0 if resp.status_code in (401, 403) else parse_cooldown(dict(resp.headers), 30.0)
                            cb.record_failure(f"HTTP {resp.status_code}", cooldown=cd)
                            errors.append(f"{provider}/{model_id}: HTTP {resp.status_code} ({body})")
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
                            choices = chunk.get("choices") or []
                            if not choices:
                                continue
                            delta = choices[0].get("delta") or {}
                            tok = delta.get("content")
                            if tok:
                                if not emitted:
                                    self.last_provider, self.last_model = provider, model_id
                                    self.last_latency_ms = int((time.monotonic() - t0) * 1000)
                                    emitted = True
                                yield tok
                            elif delta.get("reasoning_content"):
                                reasoning_buf.append(delta["reasoning_content"])
                    if emitted:
                        cb.record_success()
                        return
                    if reasoning_buf:
                        self.last_provider, self.last_model = provider, model_id
                        self.last_latency_ms = int((time.monotonic() - t0) * 1000)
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
