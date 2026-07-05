#!/usr/bin/env python3
"""
web/routers/brainstorm.py — Brainstorm SSE endpoint

POST /brainstorm/stream
  Body: { "session_id": str, "question": str, "model_ids": [str] }

Events are streamed as standard SSE (leading-space framing consistent with
chat.py — client uses line.trim() so both sides are safe).

Review issues addressed here:
  - #7  cancel: DELETE /brainstorm/cancel/{session_id} kills the running task
  - #10 session-not-found: returns a proper SSE error event (not a silent 200)
  - #11 >N model warning event emitted before starting
  - #14 per-model error surfaced via bs_generated error field

FIX (router-model-list): model list resolution now uses to_public_list() —
  same logic as GET /models — instead of iterating private _models +
  broken get_provider check.  Old code:
    (a) accessed private _models attribute
    (b) excluded ALL models when providers block absent in models.yaml
        (get_provider returns None for every model in that case)
    (c) included models from disabled providers
  to_public_list() already handles all three cases correctly.
"""

from __future__ import annotations

import asyncio
import json
from typing import AsyncGenerator, List, Optional

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from web import state
from web.logging_setup import logger
from core.brainstorm import run_brainstorm, BrainstormConfig, BRAINSTORM_CFG

router = APIRouter()

# Tracks active brainstorm tasks per session so they can be cancelled
_bs_tasks: dict[str, asyncio.Task] = {}

# Warn when user submits more than this many models without explicit confirmation
MANY_MODELS_WARN_THRESHOLD = 5


# ── Request schema ──────────────────────────────────────────────

class BrainstormRequest(BaseModel):
    session_id: str
    question: str
    model_ids: List[str]          # empty list = all registered models
    # Optional per-request config overrides
    wall_budget: Optional[float] = None
    max_stabilise_rounds: Optional[int] = None


# ── SSE helpers ────────────────────────────────────────────────

def _sse(payload: dict) -> str:
    """SSE frame — leading-space framing consistent with chat.py.
    Client uses line.trim() so this is safe on both sides.
    """
    return " " + json.dumps(payload) + "\n\n"


async def _err_gen(message: str) -> AsyncGenerator[str, None]:
    """Async generator that yields a single bs_error SSE event."""
    yield _sse({"type": "bs_error", "message": message})


# ── Main endpoint ────────────────────────────────────────────────

@router.post("/brainstorm/stream")
async def brainstorm_stream(req: BrainstormRequest):
    """
    Start a brainstorm run and stream SSE events back to the client.
    The client can abort at any time via DELETE /brainstorm/cancel/{session_id}.
    """
    # #10 — guard session existence early, return SSE error (not silent 200)
    if req.session_id not in state._sessions:
        return StreamingResponse(
            _err_gen("Session not found. Please reload and try again."),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    if state._shared_agent is None:
        return StreamingResponse(
            _err_gen("Agent not initialised. Please try again shortly."),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    agent = state._shared_agent
    config = agent.config

    # FIX: Use to_public_list() — same source of truth as GET /models.
    # The old code used config.models._models (private) + get_provider() != None
    # which:
    #   (a) accessed a private attribute
    #   (b) excluded ALL models when providers block is absent in models.yaml
    #       because get_provider returns None for every model in that case
    #   (c) included models from disabled providers
    # to_public_list() already handles all three cases correctly.
    all_model_ids = [m["id"] for m in config.models.to_public_list()]

    if not all_model_ids:
        return StreamingResponse(
            _err_gen("No models available. Check your models.yaml configuration."),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # Validate requested model_ids against the enabled public list
    if req.model_ids:
        valid_set = set(all_model_ids)
        model_ids = [mid for mid in req.model_ids if mid in valid_set]
        if not model_ids:
            # All requested models were invalid/disabled — fall back to all
            logger.warning(
                "brainstorm: all requested model_ids %r invalid/disabled — using all models",
                req.model_ids,
            )
            model_ids = all_model_ids
    else:
        # Empty = all enabled models
        model_ids = all_model_ids

    # #11 — warn (don't block) when >THRESHOLD models selected
    warn_many = len(model_ids) > MANY_MODELS_WARN_THRESHOLD

    # Build a per-request BrainstormConfig if overrides supplied
    bs_cfg = BrainstormConfig(
        wall_budget=req.wall_budget if req.wall_budget is not None else BRAINSTORM_CFG.wall_budget,
        max_stabilise_rounds=(
            req.max_stabilise_rounds
            if req.max_stabilise_rounds is not None
            else BRAINSTORM_CFG.max_stabilise_rounds
        ),
        # inherit all other defaults
        generate_timeout=BRAINSTORM_CFG.generate_timeout,
        crosscheck_timeout=BRAINSTORM_CFG.crosscheck_timeout,
        merge_timeout=BRAINSTORM_CFG.merge_timeout,
        min_similarity_stable=BRAINSTORM_CFG.min_similarity_stable,
        peer_weight=BRAINSTORM_CFG.peer_weight,
        self_conf_tiebreak=BRAINSTORM_CFG.self_conf_tiebreak,
        answer_truncate=BRAINSTORM_CFG.answer_truncate,
        critique_truncate=BRAINSTORM_CFG.critique_truncate,
        merge_truncate=BRAINSTORM_CFG.merge_truncate,
        generation_temperature=BRAINSTORM_CFG.generation_temperature,
        scoring_temperature=BRAINSTORM_CFG.scoring_temperature,
        max_concurrent_models=BRAINSTORM_CFG.max_concurrent_models,
    )

    return StreamingResponse(
        _run_stream(req.session_id, req.question, model_ids, agent, bs_cfg, warn_many),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _run_stream(
    session_id: str,
    question: str,
    model_ids: List[str],
    agent,
    bs_cfg: BrainstormConfig,
    warn_many: bool,
) -> AsyncGenerator[str, None]:
    """
    Generator that runs the brainstorm pipeline and yields SSE frames.
    Each event from the pipeline is forwarded to the client immediately.
    """
    # Cancel any existing brainstorm for this session
    old_task = _bs_tasks.get(session_id)
    if old_task and not old_task.done():
        old_task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(old_task), timeout=2.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    event_queue: asyncio.Queue[dict | None] = asyncio.Queue()

    def emit(ev: dict):
        event_queue.put_nowait(ev)

    if warn_many:
        yield _sse({
            "type": "bs_warning",
            "message": (
                f"Running brainstorm across {len(model_ids)} models. "
                "This may take several minutes."
            ),
        })

    async def _pipeline():
        try:
            await run_brainstorm(
                question=question,
                model_ids=model_ids,
                client=agent.client,
                config=agent.config,
                emit=emit,
                bs_cfg=bs_cfg,
            )
        except asyncio.CancelledError:
            emit({"type": "bs_cancelled", "message": "Brainstorm cancelled by user."})
        except Exception as e:
            logger.error("brainstorm pipeline error [session=%s]: %s", session_id[:8], e)
            emit({"type": "bs_error", "message": str(e)[:300]})
        finally:
            event_queue.put_nowait(None)  # sentinel: stream is done

    task = asyncio.create_task(_pipeline(), name=f"brainstorm-{session_id[:8]}")
    _bs_tasks[session_id] = task

    try:
        while True:
            ev = await event_queue.get()
            if ev is None:
                break
            yield _sse(ev)
            # Flush keepalive comment between events so proxies don't buffer
            if ev.get("type") in ("bs_generated", "bs_crosscheck", "bs_stabilise"):
                yield ": keepalive\n\n"
    except asyncio.CancelledError:
        # Client disconnected (AbortController) — cancel the pipeline task
        if not task.done():
            task.cancel()
        raise
    finally:
        _bs_tasks.pop(session_id, None)


# ── Cancel endpoint ────────────────────────────────────────────────

@router.delete("/brainstorm/cancel/{session_id}")
async def brainstorm_cancel(session_id: str):
    """Cancel a running brainstorm for the given session. (#7)"""
    task = _bs_tasks.get(session_id)
    if task and not task.done():
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        return {"status": "cancelled", "session_id": session_id}
    return {"status": "not_running", "session_id": session_id}


# ── Status endpoint ────────────────────────────────────────────────

@router.get("/brainstorm/status/{session_id}")
async def brainstorm_status(session_id: str):
    """Check whether a brainstorm run is active for the given session."""
    task = _bs_tasks.get(session_id)
    running = task is not None and not task.done()
    return {"running": running, "session_id": session_id}
