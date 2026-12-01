"""Tavily-backed web search and page fetch.

Tavily is a search API built for LLM agents: ranked results with content
snippets, an optional synthesized answer, and URL extraction. It needs only
TAVILY_API_KEY (free tier, no credit card).

These helpers never raise: they return ``None`` (search) or an error string so
the caller can fall back to another backend and report *why* this one failed.
"""

import logging
import os
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

_SEARCH_URL = "https://api.tavily.com/search"
_EXTRACT_URL = "https://api.tavily.com/extract"
_TIMEOUT = 20.0
# Queries that are about "now" get the news topic so results are date-ranked.
_NEWS_KW = ("latest", "recent", "news", "today", "tonight", "this week",
            "this month", "right now", "breaking", "just ", "happened",
            "trending", "update")


def api_key() -> str:
    return os.getenv("TAVILY_API_KEY", "").strip()


def is_configured() -> bool:
    return bool(api_key())


def _headers() -> dict:
    return {"Content-Type": "application/json", "Authorization": f"Bearer {api_key()}"}


def _explain(resp: httpx.Response) -> str:
    """Human-readable reason for a non-200 Tavily response."""
    reasons = {
        401: "invalid or missing TAVILY_API_KEY",
        429: "rate limit reached",
        432: "plan/usage limit exceeded",
        433: "plan/usage limit exceeded",
    }
    return reasons.get(resp.status_code, f"HTTP {resp.status_code}")


async def search(query: str, max_results: int = 6) -> tuple[Optional[str], Optional[str]]:
    """Run a Tavily search.

    Returns ``(formatted_text, None)`` on success, or ``(None, reason)`` when the
    backend is unconfigured, fails or returns nothing, so the caller can fall back.
    """
    if not is_configured():
        return None, "TAVILY_API_KEY not set"
    payload = {
        "query": query,
        "max_results": max_results,
        "include_answer": True,
        "search_depth": "basic",
        "topic": "news" if any(k in query.lower() for k in _NEWS_KW) else "general",
    }
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            resp = await client.post(_SEARCH_URL, json=payload, headers=_headers())
        if resp.status_code != 200:
            return None, _explain(resp)
        data = resp.json()
    except Exception as exc:  # network, timeout, bad JSON
        return None, f"{type(exc).__name__}: {exc}"

    results = data.get("results") or []
    if not results and not data.get("answer"):
        return None, "no results"

    lines = [f"Web search results for '{query}' (via Tavily):", ""]
    if data.get("answer"):
        lines += [f"Summary: {data['answer']}", ""]
    for i, r in enumerate(results, 1):
        title = (r.get("title") or "").strip() or r.get("url", "")
        snippet = " ".join((r.get("content") or "").split())[:500]
        date = r.get("published_date")
        lines.append(f"{i}. {title}" + (f" ({date})" if date else ""))
        lines.append(f"   {r.get('url', '')}")
        if snippet:
            lines.append(f"   {snippet}")
    lines += ["", "Use fetch_page(url) to read the full text of any result before relying on it."]
    return "\n".join(lines), None


async def extract(url: str, max_chars: int = 12000) -> str:
    """Fetch readable text for a URL via Tavily Extract. Returns text or an error string."""
    if not is_configured():
        return "Error: TAVILY_API_KEY not set - fetch_page needs it (or use browser_navigate)."
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(_EXTRACT_URL, json={"urls": [url]}, headers=_headers())
        if resp.status_code != 200:
            return f"Error: Tavily extract failed ({_explain(resp)})"
        data = resp.json()
    except Exception as exc:
        return f"Error: {type(exc).__name__}: {exc}"

    ok = data.get("results") or []
    if not ok:
        failed = (data.get("failed_results") or [{}])[0]
        return f"Error: could not read {url}: {failed.get('error', 'no content returned')}"
    text = (ok[0].get("raw_content") or "").strip()
    if not text:
        return f"Error: {url} returned no readable text"
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n\n...[truncated, {len(text) - max_chars} more chars]"
    return f"Content of {url}:\n\n{text}"
