"""Agent Task Mode + multi-agent orchestration routes."""

import asyncio
import json
import uuid
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from web import state
from web.schemas import AgentTaskRequest, OrchestrateRequest, TaskAnswerRequest
from web.helpers import _auto_title, _build_conversation, _schedule_save
from web.telemetry import (
    _TELEMETRY_AVAILABLE,
    SessionReporter,
    session_span_context,
    set_session_context,
    clear_session_context,
)
from web.logging_setup import logger

# AgentExecutor task routes
from api.agent_executor import AgentExecutor, Task, TaskStatus  # noqa: F401
from core.orchestration import Orchestrator

router = APIRouter()


async def _evict_task_later(task_id: str, delay: int = 600):
    """Phase 9 / #9: evict finished agent tasks from memory after `delay` seconds."""
    await asyncio.sleep(delay)
    state._agent_tasks.pop(task_id, None)
    logger.debug("Evicted agent task %s from memory", task_id)


def _safe_task_text(text):
    """Remove UTF-8 surrogates so session JSON serialises cleanly."""
    if not text:
        return ""
    try:
        return str(text).encode("utf-8", errors="replace").decode("utf-8")
    except Exception:
        return ""


def _make_task_callback(task_id, session_id=None):
    """Build the SSE/event callback shared by AgentExecutor and the Orchestrator.

    Buffers every phase event for streaming and persists only the final result
    (or failure) to the session's chat history.
    """
    state_obj = state._agent_tasks[task_id]

    def _cb(event, data):
        now = datetime.now().isoformat()
        # Ensure every event has a timestamp for real-time UI rendering
        event_data = {"type": event, "ts": now, **data}
        state_obj["event_buf"].append(event_data)
        if event in ("task_completed", "task_failed", "task_cancelled"):
            state_obj["done"] = True

        if not (session_id and session_id in state._sessions):
            return
        s = state._sessions[session_id]

        if event == "task_completed":
            result = _safe_task_text(data.get("result", ""))
            if result:
                s["messages"].append({
                    "role": "assistant",
                    "content": "🏁 **Task Complete**\n\n" + result,
                    "ts": now,
                })
                s["updated_at"] = now
                _schedule_save(session_id)
        elif event in ("task_failed", "task_cancelled"):
            error = _safe_task_text(data.get("error", "unknown error"))
            s["messages"].append({
                "role": "assistant",
                "content": "❌ **Task Failed**\n\n" + error,
                "ts": now,
            })
            s["updated_at"] = now
            _schedule_save(session_id)

    return _cb


def _make_agent_executor(task_id, session_id=None):
    cb = _make_task_callback(task_id, session_id)
    # Build session conversation context so Task Mode planning/execution is
    # aware of everything discussed in regular chat before activation.
    session_conv = None
    if session_id:
        session_conv = _build_conversation(state._shared_agent, session_id)

    return AgentExecutor(state._shared_agent, step_callback=cb, session_conversation=session_conv)


@router.post("/agent/task")
async def agent_submit_task(req: AgentTaskRequest):
    """DEPRECATED single-agent Task Mode (research→plan→act→verify with one model).

    Superseded by POST /agent/orchestrate, which runs the same pipeline as a
    multi-agent team with per-agent model selection, dynamic specialist spawning
    and spec-aware verification. Kept for backward compatibility / task recovery;
    the web UI no longer calls this endpoint.
    """
    if state._shared_agent is None: raise HTTPException(status_code=503, detail="Agent not initialised")
    task_id = "agt_" + uuid.uuid4().hex[:12]
    session_id = req.session_id or None
    state._agent_tasks[task_id] = {"event_buf": [], "done": False, "asyncio_task": None,
                              "description": req.description}

    # Save task command as a user message IMMEDIATELY on submission so it always
    # appears in chat history regardless of whether the task succeeds or fails.
    if session_id and session_id in state._sessions:
        s = state._sessions[session_id]
        now = datetime.now().isoformat()
        # Avoid duplicate if already present (e.g. page reload)
        already_saved = any(
            m.get("role") == "user" and m.get("content") == f"[Task Mode] {req.description}"
            for m in s["messages"][-3:] if s["messages"]
        )
        if not already_saved:
            s["messages"].append({
                "role": "user",
                "content": f"[Task Mode] {req.description}",
                "ts": now,
            })
            if not s.get("manually_named") and len([m for m in s["messages"] if m["role"] == "user"]) == 1:
                s["title"] = _auto_title(req.description)
            s["updated_at"] = now
            _schedule_save(session_id)
            logger.info(f"Saved task command to session {session_id}: {req.description[:60]}")

    executor = _make_agent_executor(task_id, session_id=session_id)
    state._agent_tasks[task_id]["executor"] = executor  # stored so /answer can call submit_answer()
    async def _run():
        try:
            await executor.execute_task(req.description, task_id=task_id)
        except Exception as exc:
            state._agent_tasks[task_id]["event_buf"].append({"type": "task_failed", "task_id": task_id, "error": str(exc)})
            state._agent_tasks[task_id]["done"] = True
        finally:
            buf = state._agent_tasks[task_id]["event_buf"]
            # Bug 4 fix: only append stream_done AFTER a terminal event exists.
            # Appending it unconditionally caused a race where stream_done reached
            # the client before task_completed, silently cutting off the task UI.
            _terminal_types = {"task_completed", "task_failed", "task_cancelled"}
            _has_terminal = any(e.get("type") in _terminal_types for e in buf)
            if not _has_terminal:
                # No terminal event — mark as failed so UI doesn't hang
                buf.append({"type": "task_failed", "task_id": task_id,
                            "error": "Task ended without a result"})
            if not buf or buf[-1].get("type") != "stream_done":
                buf.append({"type": "stream_done", "task_id": task_id})
            state._agent_tasks[task_id]["done"] = True
            # Phase 9: schedule eviction after 10 minutes
            asyncio.create_task(_evict_task_later(task_id, delay=600))
    state._agent_tasks[task_id]["asyncio_task"] = asyncio.create_task(_run())
    return {"task_id": task_id, "status": "started"}


@router.get("/agent/task/{task_id}")
async def agent_get_task(task_id: str):
    st = state._agent_tasks.get(task_id)
    if not st: raise HTTPException(status_code=404, detail="Task not found")
    buf = st["event_buf"]
    done = st["done"]
    # Derive a human-readable status string
    if done:
        last_type = buf[-1].get("type") if buf else None
        if last_type == "task_completed":
            status = "completed"
        elif last_type in ("task_failed", "task_cancelled"):
            status = "failed"
        else:
            status = "done"
    else:
        status = "running"
    # Extract steps list from the task_planned event if present
    steps = []
    result = None
    current_step = None
    for ev in buf:
        if ev.get("type") == "task_planned" and ev.get("steps"):
            steps = ev["steps"]
        if ev.get("type") == "step_started":
            current_step = ev.get("step_id") or (ev.get("step", {}) or {}).get("step_id")
        if ev.get("type") == "task_completed":
            result = ev.get("result")
    return {
        "task_id": task_id,
        "done": done,
        "status": status,
        "steps": steps,
        "current_step": current_step,
        "result": result,
        "event_count": len(buf),
    }


@router.get("/agent/task/{task_id}/stream")
async def agent_stream_task(task_id: str, request: Request):
    st = state._agent_tasks.get(task_id)
    if not st: raise HTTPException(status_code=404, detail="Task not found")
    async def _gen():
        cursor = 0
        idle_ticks = 0
        try:
            while True:
                if await request.is_disconnected(): break
                buf = st["event_buf"]
                while cursor < len(buf):
                    yield "data: " + json.dumps(buf[cursor]) + "\n\n"
                    cursor += 1
                if st["done"] and cursor >= len(st["event_buf"]): break
                await asyncio.sleep(0.2)
                idle_ticks += 1
                if idle_ticks % 15 == 0:  # keepalive every ~3 s
                    yield ": keepalive\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            # Disconnect / shutdown — the task itself keeps running, client can re-stream.
            return
    return StreamingResponse(_gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/agent/task/{task_id}/cancel")
async def agent_cancel_task(task_id: str):
    st = state._agent_tasks.get(task_id)
    if not st: raise HTTPException(status_code=404, detail="Task not found")
    at = st.get("asyncio_task")
    if at and not at.done():
        # If the agent is paused waiting for an answer, release it first so the
        # awaiting coroutine unblocks before we cancel the task.
        target = st.get("executor") or st.get("orchestrator")
        if target is not None and getattr(target, "awaiting_answer", False):
            try:
                target.submit_answer(task_id, "")
            except Exception:
                pass
        at.cancel()
        # Surface a cancelled event so the UI stops showing "running".
        buf = st["event_buf"]
        buf.append({"type": "task_cancelled", "task_id": task_id,
                    "error": "Cancelled by user"})
        if not buf or buf[-1].get("type") != "stream_done":
            buf.append({"type": "stream_done", "task_id": task_id})
        state._agent_tasks[task_id]["done"] = True
        return {"status": "cancelled", "task_id": task_id}
    return {"status": "already_done", "task_id": task_id}


@router.post("/agent/task/{task_id}/answer")
async def agent_task_answer(task_id: str, req: TaskAnswerRequest):
    """
    Submit the user's answer to a clarifying question that the agent emitted
    via the ``task_question`` SSE event during the PLAN phase.

    The executor is paused on an asyncio.Event waiting for this call.
    On receipt, execution resumes immediately with the answer injected into
    the task context so subsequent phases (ACT, VERIFY) are aware of it.
    """
    st = state._agent_tasks.get(task_id)
    if not st:
        raise HTTPException(status_code=404, detail="Task not found")

    # Works for both single-agent Task Mode (executor) and multi-agent
    # Orchestrate / Agent Mode (orchestrator) — both expose submit_answer().
    target = st.get("executor") or st.get("orchestrator")
    if target is None:
        raise HTTPException(status_code=409, detail="No agent attached to task")

    resumed = target.submit_answer(task_id, req.answer.strip())
    if not resumed:
        raise HTTPException(
            status_code=409,
            detail="Task is not currently waiting for an answer"
        )

    return {"status": "resumed", "task_id": task_id}


# ── Multi-agent orchestration ─────────────────────────────────────────────────
def _save_task_command(session_id: str, description: str, prefix: str):
    """Persist the submitted task as a user message so it always shows in chat."""
    if not (session_id and session_id in state._sessions):
        return
    s = state._sessions[session_id]
    now = datetime.now().isoformat()
    content = f"{prefix} {description}"
    already = any(
        m.get("role") == "user" and m.get("content") == content
        for m in s["messages"][-3:] if s["messages"]
    )
    if not already:
        s["messages"].append({"role": "user", "content": content, "ts": now})
        if not s.get("manually_named") and len([m for m in s["messages"] if m["role"] == "user"]) == 1:
            s["title"] = _auto_title(description)
        s["updated_at"] = now
        _schedule_save(session_id)


@router.post("/agent/orchestrate")
async def agent_orchestrate(req: OrchestrateRequest):
    """Run a goal through the multi-agent orchestrator (research → plan →
    specialist → verify, looping on failure). Streams the same event types as
    Task Mode via /agent/task/{id}/stream."""
    if state._shared_agent is None:
        raise HTTPException(status_code=503, detail="Agent not initialised")
    task_id = "orch_" + uuid.uuid4().hex[:12]
    session_id = req.session_id or None
    state._agent_tasks[task_id] = {"event_buf": [], "done": False, "asyncio_task": None,
                              "description": req.description}
    _save_task_command(session_id, req.description, "[Orchestrate]")

    cb = _make_task_callback(task_id, session_id)
    session_conv = _build_conversation(state._shared_agent, session_id) if session_id else None

    async def _run():
        tools = None
        # ── Telemetry ─────────────────────────────────────────────────────────
        _orch_reporter = SessionReporter(session_id=session_id) if (_TELEMETRY_AVAILABLE and session_id) else None
        _orch_ctx_tokens = None
        _orch_span_cm = None
        _orch_span = None
        if _TELEMETRY_AVAILABLE and session_id:
            if _orch_reporter:
                _orch_ctx_tokens = set_session_context(session_id, _orch_reporter)
            _orch_span_cm = session_span_context(session_id)
            try:
                _orch_span = _orch_span_cm.__enter__()
                _orch_span.set_attribute("session.mode", "orchestrate")
            except Exception:
                _orch_span_cm = None
        try:
            from main import ToolManager
            # Phase 6 / #2: per-session browser context from the pool (LAZY —
            # resolved on the first browser tool call, not at task start, so
            # non-browser orchestrations never open a window).
            def _orch_ctx_provider(_sid=session_id):
                pool = state._shared_agent.browser_pool if state._shared_agent else None
                return pool.get_context(_sid) if (_sid and pool) else None

            tools = ToolManager(
                vector_memory=state._shared_agent.vector_memory,
                mcp_manager=state._shared_agent.mcp_manager,
                context_provider=_orch_ctx_provider,
                skill_manager=state._shared_agent.skill_manager,
            )
            await tools.initialize()
            if session_id:
                tools.session_id = session_id
            orchestrator = Orchestrator(
                state._shared_agent,
                tools=tools,
                max_rounds=max(1, min(req.max_rounds, 5)),
                model_overrides=req.model_overrides,
                emit=cb,
                session_conversation=session_conv,
            )
            # Store so POST /agent/task/{id}/answer can resume it on a question.
            state._agent_tasks[task_id]["orchestrator"] = orchestrator
            await orchestrator.run(req.description, task_id=task_id)
        except Exception as exc:
            state._agent_tasks[task_id]["event_buf"].append(
                {"type": "task_failed", "task_id": task_id, "error": str(exc)})
            state._agent_tasks[task_id]["done"] = True
        finally:
            if tools:
                try:
                    await tools.cleanup()
                except Exception:
                    pass
            # ── Telemetry teardown ────────────────────────────────────────────
            if _orch_span_cm:
                try:
                    _orch_span_cm.__exit__(None, None, None)
                except Exception:
                    pass
            if _TELEMETRY_AVAILABLE and _orch_ctx_tokens:
                try:
                    clear_session_context(*_orch_ctx_tokens)
                except Exception:
                    pass
            if _orch_reporter:
                try:
                    _orch_reporter.mark_ended()
                    _orch_reporter.log_summary()
                    _orch_reporter.save()
                except Exception:
                    pass
            buf = state._agent_tasks[task_id]["event_buf"]
            # Bug 4 fix: guard against stream_done arriving before task_completed
            _terminal_types = {"task_completed", "task_failed", "task_cancelled"}
            _has_terminal = any(e.get("type") in _terminal_types for e in buf)
            if not _has_terminal:
                buf.append({"type": "task_failed", "task_id": task_id,
                            "error": "Task ended without a result"})
            if not buf or buf[-1].get("type") != "stream_done":
                buf.append({"type": "stream_done", "task_id": task_id})
            state._agent_tasks[task_id]["done"] = True
            # Phase 9: schedule eviction after 10 minutes
            asyncio.create_task(_evict_task_later(task_id, delay=600))

    state._agent_tasks[task_id]["asyncio_task"] = asyncio.create_task(_run())
    return {"task_id": task_id, "status": "started"}


# ── Claude Code-inspired endpoints ───────────────────────────────────────────
# Learned from Claude Code v2.1.280 CLI features mapped to REST.

@router.post("/agent/plan")
async def set_plan_mode(request: Request):
    """
    Enable or disable plan mode — mirrors Claude Code's --permission-mode plan.
    In plan mode, non-read-only tools describe their action without executing.

    Body: {"enabled": true|false}
    """
    body = await request.json()
    enabled = body.get("enabled", True)
    try:
        from core.agent.plan_mode import set_plan_mode, is_plan_mode
        set_plan_mode(enabled)
        return JSONResponse({
            "plan_mode": is_plan_mode(),
            "message": "Plan mode enabled — mutating tools will describe actions without executing" if enabled
                       else "Plan mode disabled — tools execute normally",
        })
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.get("/agent/plan")
async def get_plan_mode():
    """Get current plan mode status."""
    try:
        from core.agent.plan_mode import is_plan_mode, _READ_ONLY_TOOLS
        return JSONResponse({
            "plan_mode": is_plan_mode(),
            # Everything else (including all MCP tools) is described, not run.
            "allowed_tools": sorted(_READ_ONLY_TOOLS),
        })
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.post("/agent/compact")
async def compact_context(request: Request):
    """
    Manually compact a conversation — mirrors Claude Code's /compact slash command.
    Summarises history via LLM and returns the compacted messages.

    Body: {"messages": [...], "model": "optional-override"}
    """
    body = await request.json()
    messages = body.get("messages", [])
    if not messages:
        raise HTTPException(400, "messages required")

    agent = state._shared_agent
    if not agent:
        raise HTTPException(503, "Agent not initialized")

    model = body.get("model") or getattr(agent.config, "model", "")

    try:
        from core.agent.autocompact import _summarise, _snapshot
        snap_id = _snapshot(messages)

        # Use the agent's client
        summary = await _summarise(
            messages,
            system_prompt="Summarise this conversation for context compaction.",
            client=agent.client,
            model=model,
        )
        if not summary:
            raise HTTPException(500, "Compaction failed — LLM returned empty summary")

        compacted = [
            {"role": "user",      "content": summary},
            {"role": "assistant", "content": "Understood. Continuing with compacted context."},
        ]
        return JSONResponse({
            "compacted_messages": compacted,
            "snapshot_id": snap_id,
            "original_count": len(messages),
            "compacted_count": len(compacted),
        })
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.get("/agent/snapshots")
async def list_snapshots():
    """List available context snapshots (created by auto-compact)."""
    try:
        from core.agent.autocompact import list_snapshot_ids
        return JSONResponse({"snapshots": list_snapshot_ids()})
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.post("/agent/snapshots/restore")
async def restore_snapshot(request: Request):
    """Restore a previous context snapshot by ID."""
    body = await request.json()
    sid = body.get("snapshot_id")
    if not sid:
        raise HTTPException(400, "snapshot_id required")
    try:
        from core.agent.autocompact import get_snapshot
        msgs = get_snapshot(sid)
        if msgs is None:
            raise HTTPException(404, f"Snapshot '{sid}' not found")
        return JSONResponse({"messages": msgs, "count": len(msgs)})
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, str(exc))


@router.get("/agent/config")
async def get_agent_config():
    """
    Show current agent configuration — effort level, fallback models, plan mode.
    Mirrors `claude config list`.
    """
    agent = state._shared_agent
    cfg = getattr(agent, "config", None) if agent else None
    try:
        from core.agent.plan_mode import is_plan_mode
        _plan = is_plan_mode()
    except Exception:
        _plan = False

    return JSONResponse({
        "model":                getattr(cfg, "model", "?"),
        "effort_level":         getattr(cfg, "effort_level", None),
        "fallback_models":      getattr(cfg, "fallback_models", []),
        "autocompact_threshold": getattr(cfg, "autocompact_threshold", 0.80),
        "plan_mode":            _plan,
        "max_tokens":           getattr(cfg, "max_tokens", None),
        "context_window":       int(__import__('os').getenv("BEACON_MAX_CONTEXT_TOKENS", "200000")),
    })
