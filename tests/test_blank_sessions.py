"""
Blank "New Chat" sessions must never reach disk or the session list.

Prevention, not cleanup: a chat only becomes real once it has a message
(or is pinned / manually renamed).
"""
import asyncio

import pytest

from web import state
from web import helpers
from web.routers import sessions as sessions_router


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(state, "_sessions", {})
    monkeypatch.setattr(state, "_bg", {})
    monkeypatch.setattr(state, "_save_locks", {})
    monkeypatch.setattr(state, "_save_pending", {})
    return tmp_path


def _files(d):
    return sorted(p.name for p in d.glob("*.json"))


def test_create_session_writes_nothing(isolated):
    sid = helpers._create_session()
    assert sid in state._sessions
    assert _files(isolated) == []


def test_saving_blank_session_writes_nothing(isolated):
    sid = helpers._create_session()
    helpers._save_session(sid)
    asyncio.run(helpers._save_session_async(sid))
    assert _files(isolated) == []


def test_post_sessions_many_times_leaves_no_files_and_no_list_entries(isolated):
    for _ in range(10):
        asyncio.run(sessions_router.create_session())
    assert _files(isolated) == []
    assert asyncio.run(sessions_router.list_sessions())["sessions"] == []


def test_session_persists_once_it_has_a_message(isolated):
    sid = helpers._create_session()
    state._sessions[sid]["messages"].append({"role": "user", "content": "hi"})
    state._sessions[sid]["title"] = "hi"
    asyncio.run(helpers._save_session_async(sid))
    assert _files(isolated) == [f"{sid}.json"]
    listed = asyncio.run(sessions_router.list_sessions())["sessions"]
    assert [x["id"] for x in listed] == [sid]


def test_cleared_chat_with_an_earned_title_is_kept(isolated):
    sid = helpers._create_session()
    s = state._sessions[sid]
    s["messages"].append({"role": "user", "content": "x"})
    s["title"] = "x"
    asyncio.run(helpers._save_session_async(sid))
    s["messages"] = []          # cleared, but the title was earned -> keep
    asyncio.run(helpers._save_session_async(sid))
    assert _files(isolated) == [f"{sid}.json"]


def test_pinned_or_renamed_blank_chat_is_kept(isolated):
    a = helpers._create_session()
    b = helpers._create_session()
    state._sessions[a]["pinned"] = True
    state._sessions[b].update(manually_named=True, title="Mine")
    asyncio.run(helpers._save_session_async(a))
    asyncio.run(helpers._save_session_async(b))
    assert _files(isolated) == sorted([f"{a}.json", f"{b}.json"])


def test_startup_purge_removes_legacy_blank_files(isolated):
    keep = helpers._create_session()
    state._sessions[keep]["messages"].append({"role": "user", "content": "hi"})
    state._sessions[keep]["title"] = "hi"
    asyncio.run(helpers._save_session_async(keep))
    # legacy leftovers written by older versions
    for name in ("legacy1", "legacy2"):
        (isolated / f"{name}.json").write_text(
            '{"id": "%s", "title": "New Chat", "messages": []}' % name
        )
    state._sessions.clear()
    helpers._load_all_sessions()
    assert helpers._purge_empty_sessions() == 2
    assert _files(isolated) == [f"{keep}.json"]


def test_stale_blank_sessions_are_reaped_from_memory(isolated):
    old = helpers._create_session()
    state._sessions[old]["created_at"] = "2000-01-01T00:00:00"
    helpers._create_session()          # triggers the reaper
    assert old not in state._sessions
