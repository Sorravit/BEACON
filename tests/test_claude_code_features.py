"""Tests for the Claude Code-inspired agent features: effort, fallback,
plan mode and autocompact."""
import asyncio
from types import SimpleNamespace

import pytest

from core.agent import autocompact, plan_mode
from core.agent.effort import build_thinking_param
from core.agent.fallback import try_with_fallback
from core.models import ModelRegistry


# ── effort ────────────────────────────────────────────────────────────────────

def test_thinking_disabled_without_level_or_support():
    assert build_thinking_param(None, True) is None
    assert build_thinking_param("high", False) is None


def test_thinking_budget_capped_below_max_tokens():
    assert build_thinking_param("max", True, max_tokens=8_000) == {
        "type": "enabled", "budget_tokens": 7_999,
    }


def test_thinking_skipped_when_max_tokens_too_small():
    assert build_thinking_param("high", True, max_tokens=1_000) is None


def test_models_yaml_supports_thinking_parsed():
    models = ModelRegistry._parse_models([
        {"id": "a", "supports_thinking": True},
        {"id": "b"},
    ])
    assert [m.supports_thinking for m in models] == [True, False]


# ── fallback ──────────────────────────────────────────────────────────────────

class _HTTPError(Exception):
    def __init__(self, status_code, msg=""):
        super().__init__(msg)
        self.status_code = status_code


def test_fallback_on_529():
    calls = []

    async def call(model):
        calls.append(model)
        if model == "primary":
            raise _HTTPError(529)
        return model

    assert asyncio.run(try_with_fallback(call, "primary", ["backup"])) == "backup"
    assert calls == ["primary", "backup"]


def test_no_fallback_on_other_errors_even_if_message_contains_503():
    async def call(model):
        raise _HTTPError(400, "prompt is 15030 tokens, too long")

    with pytest.raises(_HTTPError):
        asyncio.run(try_with_fallback(call, "primary", ["backup"]))


# ── plan mode ─────────────────────────────────────────────────────────────────

def test_plan_mode_blocks_writes_and_unknown_mcp_tools():
    assert plan_mode.PlanMode.intercept("write_file", {"file_path": "x"}, enabled=True)
    assert plan_mode.PlanMode.intercept("some_mcp_tool", {}, enabled=True)
    assert plan_mode.PlanMode.intercept("read_file", {"file_path": "x"}, enabled=True) is None


def test_plan_mode_off_by_default():
    assert plan_mode.PlanMode.intercept("write_file", {}, enabled=False) is None


def test_tool_manager_enforces_plan_mode(tmp_path):
    from tools.manager import ToolManager

    tm = ToolManager()
    asyncio.run(tm.initialize())
    tm.plan_mode = True
    target = tmp_path / "out.txt"
    result = asyncio.run(tm.execute_tool(
        "write_file", {"file_path": str(target), "content": "hi"},
    ))
    assert result.startswith("[PLAN]")
    assert not target.exists()


# ── autocompact ───────────────────────────────────────────────────────────────

def _client(summary):
    async def create(**kw):
        msg = SimpleNamespace(content=summary)
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


def _conv(n):
    conv = [{"role": "system", "content": "SYS"}]
    for i in range(n):
        conv.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i} " + "x" * 400})
    return conv


def test_autocompact_keeps_system_and_recent():
    conv = _conv(20)
    recent = conv[-autocompact._KEEP_RECENT:]
    done = asyncio.run(autocompact.maybe_autocompact(
        conv, context_window=100, client=_client("SUMMARY"), model="m",
    ))
    assert done
    assert conv[0] == {"role": "system", "content": "SYS"}
    assert "SUMMARY" in conv[1]["content"]
    assert conv[-len(recent):] == recent


def test_autocompact_noop_under_threshold():
    conv = _conv(20)
    before = list(conv)
    done = asyncio.run(autocompact.maybe_autocompact(
        conv, context_window=10_000_000, client=_client("S"), model="m",
    ))
    assert not done and conv == before


def test_autocompact_failure_leaves_conv_untouched():
    conv = _conv(20)
    before = list(conv)
    done = asyncio.run(autocompact.maybe_autocompact(
        conv, context_window=100, client=_client(""), model="m",
    ))
    assert not done and conv == before
