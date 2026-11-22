import json
import re
from pathlib import Path
import httpx

PROVIDERS_FILE = Path.home() / "solynet" / ".providers.json"


def _load_web_keys() -> dict:
    if PROVIDERS_FILE.exists():
        try:
            return json.loads(PROVIDERS_FILE.read_text("utf-8"))
        except Exception:
            pass
    return {}


def fetch_page_markdown(url: str, max_chars: int = 5000) -> dict:
    """Fetch clean article/docs Markdown via Jina Reader (r.jina.ai) -> local trafilatura fallback."""
    keys = _load_web_keys()
    jina_key = keys.get("jina", "").strip()
    headers = {"Accept": "text/plain", "User-Agent": "SolyNet/3.0"}
    if jina_key:
        headers["Authorization"] = f"Bearer {jina_key}"

    try:
        r = httpx.get(f"https://r.jina.ai/{url}", headers=headers, timeout=18.0, follow_redirects=True)
        if r.status_code == 200 and len(r.text.strip()) > 120:
            return {"ok": True, "source": "jina-reader", "content": r.text.strip()[:max_chars]}
    except Exception:
        pass

    try:
        r = httpx.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15.0, follow_redirects=True)
        html = r.text
        try:
            import trafilatura
            extracted = trafilatura.extract(html, include_links=True, output_format="markdown") or ""
            if extracted.strip():
                return {"ok": True, "source": "trafilatura", "content": extracted.strip()[:max_chars]}
        except Exception:
            pass
        plain = re.sub(r"<[^>]+>", " ", html)
        plain = re.sub(r"\s+", " ", plain).strip()
        return {"ok": bool(plain), "source": "raw-html", "content": plain[:max_chars]}
    except Exception as e:
        return {"ok": False, "source": "error", "content": f"Fetch failed: {e}"}


def resilient_web_search(query: str, max_results: int = 5) -> dict:
    """Tiered search: Tavily (free key) -> Jina Search (free key) -> local ddgs fallback."""
    keys = _load_web_keys()
    tavily_key = keys.get("tavily", "").strip()
    if tavily_key:
        try:
            r = httpx.post(
                "https://api.tavily.com/search",
                json={"api_key": tavily_key, "query": query, "max_results": max_results, "search_depth": "basic"},
                timeout=15.0,
            )
            if r.status_code == 200:
                items = r.json().get("results", [])
                if items:
                    out = "\n\n".join(f"TITLE: {x.get('title','')}\nURL: {x.get('url','')}\nSNIPPET: {x.get('content','')[:500]}" for x in items)
                    return {"ok": True, "provider": "tavily", "output": out}
        except Exception:
            pass

    jina_key = keys.get("jina", "").strip()
    if jina_key:
        try:
            r = httpx.get(
                f"https://s.jina.ai/{httpx.URL('', params={'q': query}).query.decode()[2:]}",
                headers={"Authorization": f"Bearer {jina_key}", "Accept": "application/json"},
                timeout=15.0,
            )
            if r.status_code == 200:
                items = (r.json().get("data") or [])[:max_results]
                if items:
                    out = "\n\n".join(f"TITLE: {x.get('title','')}\nURL: {x.get('url','')}\nSNIPPET: {x.get('description') or x.get('content','')[:500]}" for x in items)
                    return {"ok": True, "provider": "jina-search", "output": out}
        except Exception:
            pass

    try:
        from ddgs import DDGS
        rows = list(DDGS().text(query, max_results=max_results))
        if rows:
            out = "\n\n".join(f"TITLE: {x.get('title','')}\nURL: {x.get('href','')}\nSNIPPET: {x.get('body','')[:500]}" for x in rows)
            return {"ok": True, "provider": "ddgs", "output": out}
    except Exception as e:
        return {"ok": False, "provider": "ddgs", "output": f"Search error: {e}"}
    return {"ok": False, "provider": "none", "output": "No web results returned."}
