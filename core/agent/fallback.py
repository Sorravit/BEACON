#!/usr/bin/env python3
"""
core/agent/fallback.py — Model fallback on 529 (overloaded).

Learned from Claude Code v2.1.280's --fallback-model flag:
  --fallback-model claude-haiku-4-5
  --fallback-model "claude-haiku-4-5,claude-sonnet-4-5"

When the primary model returns HTTP 529 (overloaded/unavailable), Claude Code
automatically retries with the next model in the fallback list.
At the start of each user turn, the primary model is tried again.

Beacon already retries on empty/timeout (LLM_REQUEST_MAX_RETRY) but does NOT
handle 529 or model switching. This module adds that.

Integration: wrap the API call in try_with_fallback() in response_mixin.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# Models to try when the primary returns 529.
# Configurable via env: BEACON_FALLBACK_MODELS=claude-haiku-4-5,claude-sonnet-4-5
_ENV_FALLBACKS = [
    m.strip()
    for m in os.getenv("BEACON_FALLBACK_MODELS", "").split(",")
    if m.strip()
]

# HTTP status codes that trigger a fallback (overloaded / service unavailable)
_FALLBACK_STATUS_CODES = {529, 503}


def _get_status(exc: Exception) -> Optional[int]:
    """Extract HTTP status code from various exception types."""
    for attr in ("status_code", "status", "http_status"):
        val = getattr(exc, attr, None)
        if val is not None:
            try:
                return int(val)
            except (TypeError, ValueError):
                pass
    # Some gateways surface overload only in the message. Match the wording
    # rather than a bare "503" substring, which would hit token counts etc.
    if "overloaded" in str(exc).lower():
        return 529
    return None


async def try_with_fallback(
    call_fn: Callable,
    primary_model: str,
    fallback_models: Optional[list[str]] = None,
    **kwargs: Any,
) -> Any:
    """
    Try calling call_fn with primary_model; on 529/503, try fallback_models.

    call_fn signature: call_fn(model=<str>, **kwargs) → response

    Mirrors Claude Code's --fallback-model behaviour:
      1. Try primary_model
      2. On 529/503: log + try each fallback in order
      3. On success: return result (note: next user turn retries primary again)
      4. If all models fail: raise the last exception
    """
    models_to_try = [primary_model] + list(fallback_models or _ENV_FALLBACKS)
    last_exc: Optional[Exception] = None

    for i, model in enumerate(models_to_try):
        try:
            result = await call_fn(model=model, **kwargs)
            if i > 0:
                logger.info(
                    "[fallback] Succeeded with fallback model '%s' (primary '%s' was unavailable)",
                    model, primary_model,
                )
            return result
        except Exception as exc:
            status = _get_status(exc)
            last_exc = exc

            if status in _FALLBACK_STATUS_CODES and i < len(models_to_try) - 1:
                logger.warning(
                    "[fallback] Model '%s' returned HTTP %s — trying '%s'",
                    model, status, models_to_try[i + 1],
                )
                continue

            # Not a fallback-triggering error, or no more models to try
            raise

    # Should be unreachable, but satisfy type checker
    if last_exc:
        raise last_exc
    raise RuntimeError("try_with_fallback: no models to try")
