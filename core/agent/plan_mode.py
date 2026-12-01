#!/usr/bin/env python3
"""
core/agent/plan_mode.py — Plan mode for Beacon.

Learned from Claude Code v2.1.280's --permission-mode plan:
  In plan mode, non-read-only tools describe what they WOULD do without executing.
  The agent can still read files and search the web, but cannot write files,
  run commands, or make HTTP mutations.

Claude Code's plan mode is one of six permission modes:
  acceptEdits | auto | bypassPermissions | manual | dontAsk | plan

Beacon has no permission system at all. This adds a lightweight, focused
plan mode that is the most useful single mode for safe agent preview.

Usage:
    from core.agent.plan_mode import PlanMode, is_plan_mode, set_plan_mode
    set_plan_mode(True)                    # enable
    result = PlanMode.intercept("write_file", {"file_path": "x.py", "content": "..."})
    # Returns PlanResult if intercepted, None if tool should run normally

Enforced in ToolsManager.execute_tool, so every caller (chat loop,
orchestration, telemetry reporters) is covered.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)

# ── Global state (process-scoped, per-request override via API body) ──────────
_plan_mode: bool = False


def is_plan_mode() -> bool:
    return _plan_mode


def set_plan_mode(enabled: bool) -> None:
    global _plan_mode
    _plan_mode = enabled
    logger.info("[plan_mode] %s", "ENABLED" if enabled else "disabled")


# ── Read-only tools — the only ones that run in plan mode ─────────────────────
# An allowlist, like Claude Code: anything not known to be safe is described
# instead of executed. That includes every MCP tool, whose side effects
# Beacon cannot know.
_READ_ONLY_TOOLS = frozenset({
    "get_current_time",
    "read_file",
    "list_files",
    "web_search",
    "fetch_page",
    "http_get",
    # Browsing is reading; clicking and typing are not.
    "browser_navigate",
    "browser_get_text",
    "browser_screenshot",
    "browser_close",
    "background_task_status",
    "mcp_list_servers",
    "memory_list_facts",
    "list_skills",
    "load_skill",
    "extract_pptx_style",
    "comfyui_check_job",
    "comfyui_list_models",
    "comfyui_get_queue_status",
    "comfyui_system_stats",
})


def is_read_only(tool_name: str) -> bool:
    return tool_name in _READ_ONLY_TOOLS


@dataclass
class PlanResult:
    """Returned by PlanMode.intercept() when a tool is blocked in plan mode."""
    tool_name: str
    tool_args: dict
    description: str


class PlanMode:
    """
    Static helper for plan-mode tool interception.

    In plan mode, any tool outside _READ_ONLY_TOOLS returns a description of
    what it would do instead of executing.
    """

    @staticmethod
    def intercept(
        tool_name: str, tool_args: dict, enabled: Optional[bool] = None,
    ) -> Optional[PlanResult]:
        """
        If plan mode is active and the tool is not read-only, return a PlanResult.
        Otherwise return None (tool should execute normally).

        `enabled` overrides the process-wide flag (per-session/per-request).
        """
        active = _plan_mode if enabled is None else enabled
        if not active or is_read_only(tool_name):
            return None

        # Build a human-readable description of what would have happened
        desc = PlanMode._describe(tool_name, tool_args)
        logger.info("[plan_mode] WOULD run: %s(%s)", tool_name, json.dumps(tool_args)[:120])
        return PlanResult(
            tool_name=tool_name,
            tool_args=tool_args,
            description=desc,
        )

    @staticmethod
    def _describe(tool_name: str, args: dict) -> str:
        """Generate a readable description for a blocked tool call."""
        if tool_name == "execute_command":
            return f"[PLAN] Would run shell command: `{args.get('command', '')}`"
        if tool_name == "execute_long_command":
            return f"[PLAN] Would run long command: `{args.get('command', '')}`"
        if tool_name == "write_file":
            path = args.get("file_path", "?")
            chars = len(str(args.get("content", "")))
            return f"[PLAN] Would write {chars:,} chars to: {path}"
        if tool_name == "delete_file":
            return f"[PLAN] Would delete file: {args.get('file_path', '?')}"
        if tool_name in ("browser_click", "browser_type"):
            return f"[PLAN] Would perform browser action: {tool_name}({json.dumps(args)[:80]})"
        if tool_name == "http_post":
            return f"[PLAN] Would make HTTP POST request to: {args.get('url', '?')}"
        if tool_name == "delegate_background_task":
            return f"[PLAN] Would start background task '{args.get('name', '?')}': {args.get('command', '')[:60]}"
        if tool_name == "stop_background_task":
            return f"[PLAN] Would stop background task: {args.get('name', '?')}"
        if tool_name.startswith("memory_"):
            return f"[PLAN] Would modify memory: {tool_name}({json.dumps(args)[:80]})"
        # Generic fallback
        return f"[PLAN] Would execute: {tool_name}({json.dumps(args)[:120]})"
