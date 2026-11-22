import asyncio, hashlib, json, sys
from pathlib import Path
import httpx

ROOT = Path.home() / "solynet"
sys.path.insert(0, str(ROOT))
import solynet as core
from context import mask_old_observations, should_compact
from router import SmartRouter


def sha(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def test_batched_masking_prefix_invariance():
    msgs = [{"role": "system", "content": "STATIC_SYS"}]
    prev_prefix = None
    for t in range(1, 20):
        msgs.append({"role": "user", "content": f"Tool results:\n[read_file -> OK]\nline {t}\n" * 10})
        masked = mask_old_observations(msgs, keep_last_turns=10, batch_size=10)
        assert not any("[Masked:" in m["content"] for m in masked), f"Premature mask at turn {t}"
        if prev_prefix is not None:
            assert sha(masked[:-1]) == prev_prefix, f"Prefix mutated before turn {t}"
        prev_prefix = sha(masked)

    # Turn 20 triggers first 10-turn block eviction; turns 20..29 must stay byte-identical
    msgs.append({"role": "user", "content": "Tool results:\n[read_file -> OK]\nline 20\n" * 10})
    m20 = mask_old_observations(msgs, keep_last_turns=10, batch_size=10)
    assert sum(1 for m in m20 if "[Masked:" in m["content"]) == 10
    p20 = sha(m20)
    msgs.append({"role": "user", "content": "Tool results:\n[read_file -> OK]\nline 21\n" * 10})
    m21 = mask_old_observations(msgs, keep_last_turns=10, batch_size=10)
    assert sha(m21[:-1]) == p20, "Prefix broke between turn 20 and turn 21!"
    assert not should_compact(turn=10, cached_tokens=20000, stale_tokens=1000)
    assert should_compact(turn=25, cached_tokens=20000, stale_tokens=12000)
    print("  [✓] 1. Batched 10-turn masking preserves byte-identical prefixes (turns 1-19 & 20-29)")


async def test_router_pool_ewma_and_affinity():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        seen.append((req.url.host, body["model"], req.headers.get("x-session-affinity")))
        sse = (
            'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
            'data: {"choices":[],"usage":{"prompt_tokens":2000,"prompt_tokens_details":{"cached_tokens":1800}}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())

    st = core.SolyNetState()
    router = SmartRouter(transport=httpx.MockTransport(handler))
    try:
        # Simulate slow primary candidate -> EWMA should rank healthy faster candidate first
        cands = core.MODELS["planner"]["candidates"]
        router.stats(cands[0]).ewma_ttft_s = 3.9
        router.stats(cands[1]).ewma_ttft_s = 0.4
        out = "".join([t async for t in router.stream_chat(core, st, "planner", [{"role": "user", "content": "hi"}], session_id="sess-42")])
        assert out == "OK" and router.last_cached_tokens == 1800 and router.last_prompt_tokens == 2000
        assert seen[0][1] == cands[1].split("::", 1)[-1], f"EWMA did not promote faster model: {seen}"
        c_id = id(router._client)
        # Verify persistent client reuse + Cloudflare x-session-affinity header
        orig = core.MODELS["planner"]["candidates"]
        core.MODELS["planner"]["candidates"] = ["cloudflare::@cf/meta/llama-3.3-70b-instruct-fp8-fast"]
        try:
            _ = [t async for t in router.stream_chat(core, st, "planner", [{"role": "user", "content": "hi"}], session_id="sess-42")]
        finally:
            core.MODELS["planner"]["candidates"] = orig
        assert id(router._client) == c_id, "AsyncClient was not reused!"
        assert seen[-1][2] == "sess-42", f"Missing Cloudflare x-session-affinity: {seen[-1]}"
    finally:
        await router.aclose()
    print("  [✓] 2. Persistent pool, EWMA TTFT re-ranking, cache telemetry & Cloudflare x-session-affinity passed")


if __name__ == "__main__":
    print("=== SOLYNET v4 TRACK 1 OFFLINE REPLAY ===")
    test_batched_masking_prefix_invariance()
    asyncio.run(test_router_pool_ewma_and_affinity())
    print("[✓] PHASE 1 OFFLINE REPLAY ALL GREEN!")
