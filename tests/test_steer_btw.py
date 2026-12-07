"""Mid-turn steering (/chat/steer) and /btw side questions."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tests.test_get_response_resilience import _FakeStream, _fake_response, _make_agent
from web import state
from web.routers import chat as chat_router
from web.schemas import BtwRequest, ChatRequest


# ── agent loop ────────────────────────────────────────────────────────────────

def test_late_message_is_folded_into_same_turn():
    """A message queued while the final answer streams triggers one more round."""
    seen = []
    pending = [["actually make it short"], []]  # first poll returns it, second is empty

    async def create(**kwargs):
        seen.append([m["content"] for m in kwargs["messages"]])
        return _FakeStream(["first"] if len(seen) == 1 else ["second"])

    agent = _make_agent(create)
    tokens = []
    result = asyncio.run(agent.get_response(
        "hello", token_callback=tokens.append,
        inject_callback=lambda: pending.pop(0) if pending else [],
    ))
    assert len(seen) == 2
    assert any("actually make it short" in c for c in seen[1])
    assert "first" in result and "second" in result
    assert "".join(tokens).count("first") == 1  # nothing streamed twice


def test_no_inject_callback_is_unchanged():
    async def create(**kwargs):
        return _FakeStream(["only"])

    agent = _make_agent(create)
    assert asyncio.run(agent.get_response("hi", token_callback=lambda t: None)) == "only"


def test_broken_inject_callback_does_not_break_turn():
    async def create(**kwargs):
        return _FakeStream(["ok"])

    def boom():
        raise RuntimeError("nope")

    agent = _make_agent(create)
    assert asyncio.run(agent.get_response("hi", token_callback=lambda t: None, inject_callback=boom)) == "ok"


# ── side question ─────────────────────────────────────────────────────────────

def test_side_question_has_no_tools_and_leaves_history_alone():
    captured = {}

    async def create(**kwargs):
        captured.update(kwargs)
        return _fake_response("because reasons")

    agent = _make_agent(create)
    ctx = [{"role": "user", "content": "build X"}, {"role": "assistant", "content": "on it"}]
    before = list(ctx)
    out = asyncio.run(agent.side_question("why?", ctx, progress_note="Currently: run_command"))
    assert out == "because reasons"
    assert ctx == before
    assert "tools" not in captured
    assert "Currently: run_command" in captured["messages"][0]["content"]
    assert captured["messages"][-1] == {"role": "user", "content": "why?"}


# ── endpoints ─────────────────────────────────────────────────────────────────

@pytest.fixture
def sess(monkeypatch):
    monkeypatch.setattr(state, "_sessions", {"s1": {"messages": [{"role": "user", "content": "hi"}]}})
    monkeypatch.setattr(state, "_bg", {})
    return "s1"


def test_steer_queues_only_while_running(sess):
    r = asyncio.run(chat_router.chat_steer(ChatRequest(message="x", session_id=sess)))
    assert r["status"] == "not_running"

    async def go():
        bg = state._bg_state(sess)
        bg["task"] = asyncio.create_task(asyncio.sleep(5))
        try:
            r = await chat_router.chat_steer(ChatRequest(message="  change course ", session_id=sess))
            assert r == {"status": "queued", "session_id": sess, "queued": 1}
            assert bg["pending"] == ["change course"]
        finally:
            bg["task"].cancel()
    asyncio.run(go())


def test_steer_rejects_empty_and_unknown(sess):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        asyncio.run(chat_router.chat_steer(ChatRequest(message="  ", session_id=sess)))
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        asyncio.run(chat_router.chat_steer(ChatRequest(message="x", session_id="nope")))
    assert e.value.status_code == 404


def test_btw_endpoint_passes_progress_and_does_not_save(sess, monkeypatch):
    got = {}

    class A:
        async def side_question(self, q, ctx, model=None, progress_note=""):
            got.update(q=q, ctx=ctx, note=progress_note)
            return "answer"

    monkeypatch.setattr(state, "_shared_agent", A())

    async def go():
        bg = state._bg_state(sess)
        bg["task"] = asyncio.create_task(asyncio.sleep(5))
        bg["activity"] = "run_command(ls)"
        bg["event_buf"] = [{"type": "tool", "name": "run_command", "args": "ls"}]
        try:
            return await chat_router.chat_btw(BtwRequest(question="what now?", session_id=sess))
        finally:
            bg["task"].cancel()
    r = asyncio.run(go())
    assert r["answer"] == "answer" and r["main_running"] is True
    assert "run_command" in got["note"]
    assert len(state._sessions[sess]["messages"]) == 1  # history untouched
