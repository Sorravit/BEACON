#!/usr/bin/env python3
"""
core/agent/autocompact.py — Context auto-compact for Beacon.

Learned from Claude Code v2.1.280's --autocompact flag:
  --autocompact auto          trigger at ~95% context; Beacon uses 80% (safer)
  --autocompact 100000        trigger when token count exceeds 100k

Beacon already has _trim_conversation() which DROPS old messages.
Auto-compact is different: it SUMMARISES before dropping, so no context
is lost — the agent understands everything that happened, just in condensed form.

This is the key difference from Beacon's existing trim:
  _trim_conversation  → deletes messages once limit reached (loses context)
  auto_compact        → summarises history via LLM before compacting (keeps context)

Integration: response_mixin.py calls maybe_autocompact() just before
_trim_conversation(), so summarising gets the first chance and trim remains
the safety net if summarisation fails.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# ── Thresholds ────────────────────────────────────────────────────────────────
# Claude Code uses 95%; we trigger at 80% to leave room for the compact LLM call
_DEFAULT_COMPACT_RATIO = float(os.getenv("BEACON_COMPACT_THRESHOLD", "0.80"))
_RESUME_RATIO          = 0.55   # compact down to this level
_WARN_RATIO            = 0.70   # log a warning at this level

# Claude Code's exact summary focus instructions
_COMPACT_SYSTEM = (
    "Focus on: 1) Completed work and results "
    "2) Current status/location in task "
    "3) Important decisions/constraints "
    "4) Next steps. "
    "Omit: tool call details, intermediate steps, failed attempts unless relevant."
)

# ── In-process snapshot store (mirrors Claude Code's shell-snapshots dir) ─────
_snapshots: dict[str, list] = {}
_KEEP_SNAPSHOTS = 5


def _snapshot(messages: list) -> str:
    """Deep-copy messages into memory. Returns snapshot ID (timestamp ms)."""
    sid = str(int(time.time() * 1000))
    _snapshots[sid] = json.loads(json.dumps(messages))
    # Keep only last N
    keys = sorted(_snapshots)
    while len(keys) > _KEEP_SNAPSHOTS:
        del _snapshots[keys.pop(0)]
    return sid


def get_snapshot(snapshot_id: str) -> Optional[list]:
    snap = _snapshots.get(snapshot_id)
    return json.loads(json.dumps(snap)) if snap else None


def list_snapshot_ids() -> list[str]:
    return sorted(_snapshots)


def _estimate_tokens(messages: list) -> int:
    """Rough token estimate: 1 token ≈ 4 chars (same heuristic as Claude Code)."""
    total = 0
    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, list):
            content = json.dumps(content)
        total += len(str(content)) // 4
    return total


async def _summarise(
    messages: list,
    system_prompt: str,
    client,
    model: str,
) -> str:
    """Ask the LLM to summarise conversation history for compaction."""
    history_json = json.dumps(messages, ensure_ascii=False)
    req = [{
        "role": "user",
        "content": (
            f"<task_history>\n{history_json}\n</task_history>\n\n"
            f"{system_prompt}\n\n"
            "Summarize the conversation above. Keep code snippets, file paths, "
            "key decisions, and next steps. Be concise but complete enough to continue the task."
        ),
    }]
    try:
        resp = await client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": _COMPACT_SYSTEM}] + req,
            temperature=0,
            max_tokens=int(os.getenv("BEACON_COMPACT_MAX_TOKENS", "4096")),
        )
        return (resp.choices[0].message.content or "").strip()
    except Exception as exc:
        logger.error("[autocompact] summarise failed: %s", exc)
        return ""


# Recent messages kept verbatim after compaction so the model still sees the
# exact latest exchange (the new user message, the last tool results).
_KEEP_RECENT = int(os.getenv("BEACON_COMPACT_KEEP_RECENT", "6"))


async def maybe_autocompact(
    conv: list,
    context_window: int,
    client,
    model: str,
    threshold_ratio: float = _DEFAULT_COMPACT_RATIO,
    count_tokens: Optional[Callable[[list], int]] = None,
) -> bool:
    """
    If token usage exceeds threshold_ratio * context_window, compact `conv`
    IN PLACE and return True.

    The system message (if first) and the last _KEEP_RECENT messages are kept
    verbatim; everything between is replaced by an LLM summary. A snapshot is
    taken first so the history can be restored via the snapshots endpoint.

    Pass the caller's `count_tokens` so this agrees with the trimmer's
    estimate — otherwise trim can fire first and compaction never runs.
    On summarisation failure `conv` is left untouched (trim still applies).
    """
    # Token counting (tiktoken) is CPU-bound — keep it off the event loop.
    token_count = await asyncio.to_thread(count_tokens or _estimate_tokens, conv)
    ratio = token_count / max(context_window, 1)

    if ratio >= _WARN_RATIO:
        logger.warning(
            "[autocompact] Context at %.0f%% (%d / %d tokens)",
            ratio * 100, token_count, context_window,
        )

    if ratio < threshold_ratio:
        return False

    head = conv[:1] if conv and conv[0].get("role") == "system" else []
    body = conv[len(head):]
    if len(body) <= _KEEP_RECENT:
        return False  # nothing old enough to summarise
    old, recent = body[:-_KEEP_RECENT], body[-_KEEP_RECENT:]

    snap_id = _snapshot(conv)
    logger.info(
        "[autocompact] Compacting at %.0f%% — snapshot %s",
        ratio * 100, snap_id,
    )

    summary = await _summarise(
        old,
        "Summarise this conversation for context compaction.",
        client,
        model,
    )
    if not summary:
        logger.warning("[autocompact] Summarisation failed — keeping full history")
        return False

    compacted = head + [
        {"role": "user", "content": f"[Summary of earlier conversation]\n{summary}"},
        {"role": "assistant", "content": "Understood. Continuing with compacted context."},
    ] + recent
    logger.info(
        "[autocompact] Compacted %d messages → %d (snapshot: %s)",
        len(conv), len(compacted), snap_id,
    )
    conv[:] = compacted
    return True
