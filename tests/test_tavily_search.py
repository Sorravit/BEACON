"""web_search: Tavily first, explicit fallback, and fetch_page."""
import asyncio
import types

import httpx
import pytest

from tools.web import tavily_search as t


class FakeResp:
    def __init__(self, code=200, body=None):
        self.status_code, self._b = code, body or {}

    def json(self):
        return self._b


def _client(resp=None, exc=None):
    class C:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def post(self, url, json=None, headers=None):
            if exc: raise exc
            return resp
    return C


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")


def run(c):
    return asyncio.run(c)


def test_search_formats_answer_and_results(monkeypatch):
    body = {"answer": "It is X.", "results": [
        {"title": "T1", "url": "https://a", "content": "snip " * 200, "published_date": "2026-01-01"}]}
    monkeypatch.setattr(t.httpx, "AsyncClient", _client(FakeResp(200, body)))
    text, why = run(t.search("q"))
    assert why is None and "Summary: It is X." in text
    assert "1. T1 (2026-01-01)" in text and "https://a" in text and "fetch_page" in text


@pytest.mark.parametrize("code,reason", [(401, "invalid"), (429, "rate limit"), (432, "usage limit")])
def test_http_errors_report_reason(monkeypatch, code, reason):
    monkeypatch.setattr(t.httpx, "AsyncClient", _client(FakeResp(code)))
    text, why = run(t.search("q"))
    assert text is None and reason in why


def test_missing_key_and_network_error_and_empty(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "")
    assert run(t.search("q")) == (None, "TAVILY_API_KEY not set")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-test")
    monkeypatch.setattr(t.httpx, "AsyncClient", _client(exc=RuntimeError("boom")))
    assert "boom" in run(t.search("q"))[1]
    monkeypatch.setattr(t.httpx, "AsyncClient", _client(FakeResp(200, {"results": []})))
    assert run(t.search("q")) == (None, "no results")


def test_news_queries_use_news_topic(monkeypatch):
    seen = {}
    class C(_client(FakeResp(200, {"results": [{"url": "u"}]}))):
        async def post(self, url, json=None, headers=None):
            seen.update(json); return FakeResp(200, {"results": [{"url": "u"}]})
    monkeypatch.setattr(t.httpx, "AsyncClient", C)
    run(t.search("latest AI news")); assert seen["topic"] == "news"
    run(t.search("what is a monad")); assert seen["topic"] == "general"


def test_extract_truncates_and_reports_failures(monkeypatch):
    monkeypatch.setattr(t.httpx, "AsyncClient",
                        _client(FakeResp(200, {"results": [{"raw_content": "x" * 50}]})))
    assert run(t.extract("https://a", max_chars=10)).count("truncated") == 1
    monkeypatch.setattr(t.httpx, "AsyncClient",
                        _client(FakeResp(200, {"results": [], "failed_results": [{"error": "nope"}]})))
    assert "nope" in run(t.extract("https://a"))


def test_web_search_falls_back_and_says_why(monkeypatch):
    from tools.base.system_tools import SystemToolsMixin

    async def no_tavily(q): return None, "rate limit reached"
    monkeypatch.setattr(t, "search", no_tavily)

    class M(SystemToolsMixin):
        async def _web_search_legacy(self, q): return "legacy-result"

    out = run(M()._web_search("q"))
    assert out.startswith("[Tavily unavailable: rate limit reached") and "legacy-result" in out
