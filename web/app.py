#!/usr/bin/env python3
# ── gRPC fork-safety (must be set BEFORE any grpc/otlp import) ─────────────
import os as _grpc_os
_grpc_os.environ.setdefault("GRPC_ENABLE_FORK_SUPPORT", "1")
_grpc_os.environ.setdefault("GRPC_POLL_STRATEGY", "poll")
_grpc_os.environ.setdefault("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "YES")
_grpc_os.environ.setdefault("GRPC_VERBOSITY", "ERROR")
# ────────────────────────────────────────────────────────────────────────────
# ── Load .env FIRST — before any project imports that build ModelRegistry ───
from dotenv import load_dotenv as _load_dotenv_early
_load_dotenv_early(dotenv_path=str(__import__('pathlib').Path(__file__).parent.parent / '.env'), override=True)
# ────────────────────────────────────────────────────────────────────────────
"""
AI Assistant - Web Application (app factory)
Serves a chat UI and exposes the AIAgent via FastAPI + SSE streaming.
"""

import asyncio
import logging
import os
import sys
import warnings
from contextlib import asynccontextmanager
from pathlib import Path

import atexit
import signal as _signal
import sys as _sys
_sys.stdout.reconfigure(line_buffering=True)

_rt_warning_rule = "ignore:resource_tracker:UserWarning"
_py_warnings = os.environ.get("PYTHONWARNINGS", "")
if _rt_warning_rule not in [w.strip() for w in _py_warnings.split(",") if w.strip()]:
    os.environ["PYTHONWARNINGS"] = (
        f"{_py_warnings},{_rt_warning_rule}" if _py_warnings else _rt_warning_rule
    )

warnings.filterwarnings(
    "ignore",
    message=r"resource_tracker: There appear to be \d+ leaked semaphore objects to clean up at shutdown:.*",
    category=UserWarning,
    module=r"multiprocessing\.resource_tracker",
)

_signal.signal(_signal.SIGHUP, _signal.SIG_IGN)


def _cleanup_loky():
    try:
        from joblib.externals.loky import get_reusable_executor
        executor = get_reusable_executor()
        try:
            executor.shutdown(wait=True, kill_workers=True)
        except TypeError:
            executor.shutdown(wait=True)
    except Exception:
        pass
    try:
        from joblib.externals.loky.backend import resource_tracker as _loky_rt
        tracker = getattr(_loky_rt, "_resource_tracker", None)
        if tracker is not None:
            tracker._stop()
    except Exception:
        pass

atexit.register(_cleanup_loky)

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from main import AIAgent, Config

from web.telemetry import (
    _TELEMETRY_AVAILABLE,
    _init_tracer,
    _shutdown_tracer,
    get_tracer,
    install_print_bridge,
)

if _TELEMETRY_AVAILABLE:
    _init_tracer()
    install_print_bridge()

tracer = get_tracer("beacon.web") if _TELEMETRY_AVAILABLE else None

from web import state
from web.auth import AuthMiddleware
from web.helpers import (
    _load_all_sessions,
    _purge_empty_sessions,
    _rotate_bg_logs,
    _rotate_log_if_needed,
    _save_session,
)
from web.routers.events import _events_producer
from web.routers import (
    agent_tasks as agent_tasks_router,
    brainstorm as brainstorm_router,
    chat as chat_router,
    events as events_router,
    sessions as sessions_router,
    system as system_router,
    tasks as tasks_router,
)

logger = logging.getLogger(__name__)


# ── Lifespan ──────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── Startup ───────────────────────────────────────────────────────────────
    state._config = Config()
    if not state._config.validate():
        logger.error("API key not configured - set OPENAI_API_KEY in .env")
        sys.exit(1)

    state._shared_agent = AIAgent(state._config)
    ok = await state._shared_agent.initialize()
    if not ok:
        logger.error("Failed to initialize AI agent")
        sys.exit(1)
    logger.info("AI Agent ready")
    _load_all_sessions()
    purged = _purge_empty_sessions()
    if purged:
        logger.info(f"Purged {purged} empty session(s) left over from previous runs")
    logger.info(f"Loaded {len(state._sessions)} session(s) from disk")

    os.makedirs("logs", exist_ok=True)
    for lf in Path("logs").glob("bg_*.log"):
        _rotate_log_if_needed(lf)
    _rotate_bg_logs()

    state._events_producer_task = asyncio.create_task(
        _events_producer(), name="events-producer"
    )

    logger.info("OTel tracer active ✓  (lifespan startup complete)")

    yield  # App runs here

    # ── Shutdown ──────────────────────────────────────────────────────────────
    if state._events_producer_task and not state._events_producer_task.done():
        state._events_producer_task.cancel()
        try:
            await asyncio.wait_for(state._events_producer_task, timeout=2)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass

    for sid in list(state._save_pending.keys()):
        h = state._save_pending.pop(sid, None)
        if h:
            h.cancel()
        _save_session(sid)

    _cleanup_loky()

    if state._shared_agent and hasattr(state._shared_agent, "shutdown"):
        await state._shared_agent.shutdown()
    elif state._shared_agent:
        if state._shared_agent.tools:
            await state._shared_agent.tools.cleanup()
        if state._shared_agent.vector_memory:
            await state._shared_agent.vector_memory.close()

    _shutdown_tracer()
    _cleanup_loky()


# ── FastAPI app ───────────────────────────────────────────────────────────────
app = FastAPI(title="Big's Personal AI Assistant", version="4.5.0", lifespan=lifespan)

if _TELEMETRY_AVAILABLE:
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        FastAPIInstrumentor().instrument_app(
            app,
            excluded_urls="events,chat/reconnect,chat/status,tasks/stream,tasks/notifications,health",
        )
        import logging as _l; _l.getLogger(__name__).info("FastAPIInstrumentor active")
    except Exception as _e:
        import logging as _l; _l.getLogger(__name__).warning("FastAPIInstrumentor failed: %s", _e)

static_dir = Path("static")
static_dir.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")

# ── Serve generated images inline in chat ─────────────────────────────────────
# ComfyUI tools save PNGs to output/ — exposed at /images/<filename> so any
# device on the network can load them directly via a relative URL in the chat.
_output_dir = Path("output")
_output_dir.mkdir(exist_ok=True)
app.mount("/images", StaticFiles(directory="output"), name="images")

# ── Auth middleware ───────────────────────────────────────────────────────────
# Pure-ASGI (not BaseHTTPMiddleware) so SSE streams aren't wrapped in an anyio
# memory-stream task group — that wrapper is what produced the noisy
# "CancelledError: timeout graceful shutdown exceeded" tracebacks on reload.
app.add_middleware(AuthMiddleware)

# ── Routers ───────────────────────────────────────────────────────────────────
app.include_router(system_router.router)
app.include_router(sessions_router.router)
app.include_router(chat_router.router)
app.include_router(events_router.router)
app.include_router(tasks_router.router)
app.include_router(agent_tasks_router.router)
app.include_router(brainstorm_router.router)
