"""web/routers/brainstorm.py — Brainstorm SSE endpoint"""

import asyncio
import json
import logging
from datetime import datetime
from typing import Dict, List, Optional

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import web.state as state
from core.brainstorm import run_brainstorm, BrainstormConfig, BRAINSTORM_CFG

logger = logging.getLogger(__name__)
router = APIRouter()

_active: Dict[str, asyncio.Task] = {}


class BrainstormRequest(BaseModel):
    session_id: str
    question:   str
    model_ids:  List[str] = []


class SelectAnswerRequest(BaseModel):
    session_id:     str
    question:       str
    answer:         str
    winner:         str
    model_label:    Optional[str] = None
    all_answers:    Optional[Dict[str, str]] = {}
    all_labels:     Optional[Dict[str, str]] = {}
    selected_model: Optional[str] = None


class UpdateSelectionRequest(BaseModel):
    session_id:     str
    message_ts:     str
    selected_model: str
    answer:         str


# ── /brainstorm/select ────────────────────────────────────────────────────────

@router.post("/brainstorm/select")
async def brainstorm_select(req: SelectAnswerRequest):
    if req.session_id not in state._sessions:
        return {"status": "error", "message": "Session not found"}

    s   = state._sessions[req.session_id]
    now = datetime.now().isoformat()

    msgs      = s.get("messages", [])
    last_user = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
    if not last_user or last_user.get("content", "").strip() != req.question.strip():
        s["messages"].append({"role": "user", "content": req.question, "ts": now})

    label          = req.model_label or req.winner
    selected_model = req.selected_model or req.winner
    all_answers    = req.all_answers or {req.winner: req.answer}
    all_labels     = req.all_labels  or {req.winner: label}

    if selected_model not in all_answers:
        all_answers[selected_model] = req.answer

    s["messages"].append({
        "role":             "assistant",
        "content":          req.answer,
        "ts":               now,
        "model":            selected_model,
        "model_label":      label,
        "brainstorm":       True,
        "brainstorm_model": label,
        "all_answers":      all_answers,
        "all_labels":       all_labels,
        "selected_model":   selected_model,
        "winner":           req.winner,
    })

    if not s.get("manually_named"):
        user_msgs = [m for m in s["messages"] if m["role"] == "user"]
        if len(user_msgs) == 1:
            s["title"] = req.question[:60] + ("…" if len(req.question) > 60 else "")

    try:
        from web.routers.sessions import _schedule_save
        _schedule_save(req.session_id)
    except Exception as e:
        logger.warning("brainstorm_select: could not schedule save: %s", e)

    return {
        "status":        "saved",
        "session_id":    req.session_id,
        "message_count": len(s["messages"]),
        "message_ts":    now,
    }


# ── /brainstorm/update_selection ──────────────────────────────────────────────

@router.post("/brainstorm/update_selection")
async def brainstorm_update_selection(req: UpdateSelectionRequest):
    if req.session_id not in state._sessions:
        return {"status": "error", "message": "Session not found"}

    s       = state._sessions[req.session_id]
    updated = False
    for msg in s.get("messages", []):
        if (
            msg.get("role") == "assistant"
            and msg.get("brainstorm")
            and msg.get("ts") == req.message_ts
        ):
            msg["content"]        = req.answer
            msg["selected_model"] = req.selected_model
            msg["model"]          = req.selected_model
            updated = True
            break

    if not updated:
        return {"status": "error", "message": "Message not found"}

    try:
        from web.routers.sessions import _schedule_save
        _schedule_save(req.session_id)
    except Exception as e:
        logger.warning("brainstorm_update_selection: could not schedule save: %s", e)

    return {"status": "updated"}


# ── /brainstorm/stream ────────────────────────────────────────────────────────

@router.post("/brainstorm/stream")
async def brainstorm_stream(req: BrainstormRequest):
    session_id = req.session_id
    question   = req.question.strip()

    # ── Validation ────────────────────────────────────────────────────────
    async def _err(msg):
        yield json.dumps({"type": "bs_error", "message": msg}) + "\n\n"

    if not question:
        return StreamingResponse(_err("Empty question"), media_type="text/event-stream")

    if session_id not in state._sessions:
        return StreamingResponse(_err("Session not found"), media_type="text/event-stream")

    if state._shared_agent is None:
        return StreamingResponse(_err("Agent not ready"), media_type="text/event-stream")

    config = state._shared_agent.config

    # ── Model resolution ──────────────────────────────────────────────────
    try:
        all_models = [m["id"] for m in config.models.to_public_list()]
    except Exception:
        all_models = list(getattr(config.models, "_models", {}).keys())

    if req.model_ids:
        model_ids = [m for m in req.model_ids if m in all_models]
        if not model_ids:
            logger.warning("brainstorm: all requested model_ids invalid — using all")
            model_ids = all_models
    else:
        model_ids = all_models

    # ── Context from session history ──────────────────────────────────────
    session      = state._sessions[session_id]
    raw_msgs     = session.get("messages", [])
    context_msgs = []
    for m in raw_msgs:
        role = m.get("role")
        if role == "user":
            context_msgs.append({"role": "user",      "content": m.get("content", "")})
        elif role == "assistant" and not m.get("notification"):
            context_msgs.append({"role": "assistant", "content": m.get("content", "")})

    # ── BrainstormConfig ──────────────────────────────────────────────────
    bs_cfg = BrainstormConfig(**{
        k: v for k, v in BRAINSTORM_CFG.__dict__.items()
        if not k.startswith("_")
    })

    # ── Async generator — yields SSE lines directly ───────────────────────
    async def _stream():
        if len(model_ids) > 5:
            yield json.dumps({
                "type":    "bs_warning",
                "message": f"Running brainstorm across {len(model_ids)} models — this may take a while",
            }) + "\n\n"

        try:
            async for event in run_brainstorm(
                question  = question,
                model_ids = model_ids,
                client    = state._shared_agent.client,
                config    = config,
                context   = context_msgs,
                bs_cfg    = bs_cfg,
            ):
                yield json.dumps(event) + "\n\n"
        except asyncio.CancelledError:
            yield json.dumps({"type": "bs_cancelled"}) + "\n\n"
        except Exception as e:
            logger.error("brainstorm pipeline error [session=%s]: %s", session_id[:8], e, exc_info=True)
            yield json.dumps({"type": "bs_error", "message": str(e)}) + "\n\n"

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control":     "no-cache",
            "X-Accel-Buffering": "no",
            "Connection":        "keep-alive",
        },
    )


# ── /brainstorm/cancel ────────────────────────────────────────────────────────

@router.delete("/brainstorm/cancel/{session_id}")
async def brainstorm_cancel(session_id: str):
    task = _active.get(session_id)
    if task and not task.done():
        task.cancel()
        return {"status": "cancelled"}
    return {"status": "not_running"}


# ── /brainstorm/status ────────────────────────────────────────────────────────

@router.get("/brainstorm/status/{session_id}")
async def brainstorm_status(session_id: str):
    task = _active.get(session_id)
    if task and not task.done():
        return {"status": "running"}
    return {"status": "idle"}