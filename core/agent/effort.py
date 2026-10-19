#!/usr/bin/env python3
"""
core/agent/effort.py — Extended thinking (effort level) support.

Learned from Claude Code v2.1.280's --effort flag:
  low    → minimal thinking budget
  medium → moderate
  high   → generous
  xhigh  → large
  max    → maximum (model's cap)

Claude Code uses these to set the `thinking.budget_tokens` in the API
request when calling models that support extended thinking.

Opt a model in with `supports_thinking: true` in models.yaml, then set
BEACON_EFFORT_LEVEL. Beacon talks to every provider through AsyncOpenAI,
which rejects unknown kwargs, so the param must travel in `extra_body`:

    thinking = build_thinking_param(effort_level, supports, max_tokens)
    if thinking:
        params.setdefault("extra_body", {})["thinking"] = thinking
        params["temperature"] = 1   # required while thinking is enabled
"""
from __future__ import annotations

import os
from typing import Optional


# Maps Claude Code effort levels to Anthropic thinking budget tokens.
# Values chosen to match Claude Code's internal mapping (observed behaviour).
_EFFORT_BUDGETS: dict[str, int] = {
    "low":    1_024,
    "medium": 4_096,
    "high":   10_000,
    "xhigh":  20_000,
    "max":    32_000,
}

# Environment override: BEACON_EFFORT_BUDGET=<tokens>
_ENV_BUDGET = os.getenv("BEACON_EFFORT_BUDGET")


def thinking_budget(effort_level: str) -> int:
    """Return the token budget for a given effort level string."""
    if _ENV_BUDGET:
        try:
            return int(_ENV_BUDGET)
        except ValueError:
            pass
    return _EFFORT_BUDGETS.get(effort_level.lower(), 0)


# Anthropic rejects budgets below this.
_MIN_BUDGET = 1_024


def build_thinking_param(
    effort_level: Optional[str],
    supports_thinking: bool,
    max_tokens: Optional[int] = None,
) -> Optional[dict]:
    """
    Build the `thinking` parameter dict for an Anthropic API call,
    or return None if extended thinking should not be used.

    Rules (mirrors Claude Code behaviour):
      - Only activates when both effort_level is set AND model supports thinking
      - Budget must be > 0, and strictly below max_tokens (API requirement);
        if max_tokens leaves no room for a minimum budget, thinking is skipped
      - Caller must also set temperature=1

    Returns:
      {"type": "enabled", "budget_tokens": N}  or  None
    """
    if not effort_level or not supports_thinking:
        return None
    budget = thinking_budget(effort_level)
    if budget <= 0:
        return None
    if max_tokens:
        budget = min(budget, max_tokens - 1)
        if budget < _MIN_BUDGET:
            return None
    return {"type": "enabled", "budget_tokens": budget}
