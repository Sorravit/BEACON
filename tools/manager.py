"""Central tool manager composed from category-specific tool modules.

Telemetry: every call to execute_tool() is automatically wrapped in an
OpenTelemetry child span (``tool/<name>``) with a ``tool.duration_ms``
attribute so traces show per-tool latency.
"""

import inspect
import json
import logging
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from tools.base.command_tools import CommandToolsMixin
from tools.base.system_tools import SystemToolsMixin
from tools.base.task_tools import TaskToolsMixin
from tools.base.file_tools import FileToolsMixin
from tools.browser.browser_tools import BrowserToolsMixin
from tools.mcp.mcp_tools import MCPToolsMixin
from tools.memory.memory_tools import MemoryToolsMixin
from tools.skill.skill_tools import SkillToolsMixin
from tools.pptx.smart_pptx_tools import SmartPptxToolsMixin
from tools.web.http_tools import HttpToolsMixin
from tools.image.comfyui_tools import ComfyUIToolsMixin

logger = logging.getLogger(__name__)

# Character caps for telemetry previews of tool parameters / results.
_MAX_PARAM_CHARS = 1024
_MAX_RESULT_CHARS = 512


def _params_preview(args: Dict) -> str:
    """JSON-render tool arguments for a span attribute, truncated for safety."""
    try:
        text = json.dumps(args or {}, ensure_ascii=False, default=str)
    except Exception:
        text = repr(args)
    return text if len(text) <= _MAX_PARAM_CHARS else text[:_MAX_PARAM_CHARS] + "...[truncated]"


def _result_preview(result: Any) -> str:
    """Stringify a tool result for a span attribute, truncated for safety."""
    text = str(result)
    return text if len(text) <= _MAX_RESULT_CHARS else text[:_MAX_RESULT_CHARS] + "...[truncated]"



class ToolManager(
    SystemToolsMixin,
    CommandToolsMixin,
    FileToolsMixin,
    BrowserToolsMixin,
    HttpToolsMixin,
    TaskToolsMixin,
    MCPToolsMixin,
    MemoryToolsMixin,
    SkillToolsMixin,
    SmartPptxToolsMixin,
    ComfyUIToolsMixin,
):
    """Manages all agent tools, split by domain modules."""

    # Tools that WRITE durable, long-term memory. These are blocked when the
    # manager is in ephemeral (temporary chat) mode so a session the user marked
    # as "nothing saved" never persists new memory — even via an explicit call.
    # Read tools (memory_list_facts) and delete/cleanup tools are intentionally
    # NOT blocked: they leave no lasting trace of the temporary conversation.
    _EPHEMERAL_BLOCKED_TOOLS = frozenset({"memory_add_fact"})

    def __init__(self, vector_memory=None, mcp_manager=None, shared_browser=None,
                 skill_manager=None, shared_context=None, context_provider=None):
        self.tools: List[Dict[str, Any]] = []
        self.tool_handlers: Dict[str, Callable] = {}
        self._shared_browser = shared_browser
        # Phase 6 / #2: per-session BrowserContext from the pool
        self._shared_context = shared_context
        # If a shared_context is provided, pre-populate self._context so
        # _ensure_browser skips launching / creating a new context.
        self.browser = None
        self.page = None
        self._context = shared_context  # None or a BrowserContext from BrowserPool
        # Lazy alternative to shared_context: a (possibly async) zero-arg callable
        # returning a pooled BrowserContext. Resolved on the FIRST actual browser
        # tool call, so a plain text chat turn never launches Chromium.
        self._context_provider = context_provider
        self.playwright = None
        self.vector_memory = vector_memory
        self.mcp_manager = mcp_manager
        self.skill_manager = skill_manager
        self.session_id: str = str(uuid.uuid4())
        # Temporary/incognito turn: when True, memory-writing tools are refused.
        self.ephemeral: bool = False
        # Plan mode override for this session; None follows the process-wide flag.
        self.plan_mode: Optional[bool] = None

    async def initialize(self):
        try:
            await self._register_tools()
            logger.debug("Initialized with %d tools", len(self.tools))
            return True
        except Exception as exc:
            logger.error("Failed to initialize: %s", exc)
            return False

    async def _register_tools(self):
        tools_config = [
            ("get_current_time", "Returns the current date and time. Use this whenever the user asks about time, date, today, now, etc.", {}, self._get_current_time),
            ("execute_command", "Executes a shell command and returns its output. Use this to get system info, run programs, etc.", {"command": "string"}, self._execute_command),
            ("execute_long_command", "Execute a long-running shell command such as Maven builds (mvn test, mvn package), Gradle builds, Docker image builds, full test suite runs, or any command expected to take more than 1 minutes. Uses LONG_COMMAND_TIMEOUT env var (default: 7200s = 2 hours).", {"command": "string"}, self._execute_long_command),
            ("read_file", "Returns the contents of a file at the specified path", {"file_path": "string"}, self._read_file),
            ("write_file", "Writes content to a file at the specified path. Unless otherwise specified, always put the file in the 'output/' folder.", {"file_path": "string", "content": "string"}, self._write_file),
            ("list_files", "Returns a list of files and directories in the specified directory path", {"directory": "string"}, self._list_files),
            ("web_search", "Searches the web and returns ranked results with snippets and URLs. Use for current info, news, facts, definitions. Follow up with fetch_page on the best results.", {"query": "string"}, self._web_search),
            ("browser_navigate", "Opens a web browser and navigates to the specified URL", {"url": "string"}, self._browser_navigate),
            ("browser_click", "Clicks on an element in the browser using a CSS selector", {"selector": "string"}, self._browser_click),
            ("browser_type", "Types text into an input field in the browser using a CSS selector", {"selector": "string", "text": "string"}, self._browser_type),
            ("browser_screenshot", "Takes a screenshot of the current browser window and saves it to a file. ALWAYS save the screenshot in the 'output/' folder unless otherwise specified.", {"filename": "string"}, self._browser_screenshot),
            ("browser_get_text", "Gets the text content from an element in the browser using a CSS selector", {"selector": "string"}, self._browser_get_text),
            ("browser_close", "Closes the browser window", {}, self._browser_close),
            ("fetch_page", "Fetches a web page and returns its readable text (up to ~12k chars). Use on URLs found by web_search to read the full source.", {"url": "string"}, self._fetch_page),
            ("http_get", "Makes an HTTP GET request to the specified URL and returns the response", {"url": "string"}, self._http_get),
            ("http_post", "Makes an HTTP POST request to the specified URL with data and returns the response", {"url": "string", "data": "string"}, self._http_post),
            ("delegate_background_task", "Delegates a long-running or infinite-loop task to a background process. Use this when a task needs to run continuously (e.g. monitoring, watching a course, polling). The task runs independently and won't block the chat.", {"name": "string", "command": "string", "interval_seconds": "string"}, self._delegate_background_task),
            ("stop_background_task", "Stops a running background task by name.", {"name": "string"}, self._stop_background_task),
            ("background_task_status", "Shows status of all background tasks or a specific one by name.", {"name": "string"}, self._background_task_status),
            ("mcp_list_servers", "Lists all MCP servers and their current status (running/stopped) and tool count. Use when asked about MCP servers.", {}, self._mcp_list_servers),
            ("mcp_restart_server", "Restarts a specific MCP server by name. Use when an MCP server is unresponsive or the user asks to restart it.", {"server_name": "string"}, self._mcp_restart_server),
            ("mcp_restart_all", "Restarts ALL MCP servers. Use when the user asks to restart all MCP servers or when multiple servers are unresponsive.", {}, self._mcp_restart_all),
            ("memory_list_facts", "Lists all personal facts stored in memory about the user. Use this when asked 'what do you know about me' or 'show my memory'.", {}, self._memory_list_facts),
            ("memory_add_fact", "Manually adds a personal fact to memory. Use this when the user explicitly asks you to remember something specific about them.", {"topic": "string", "fact": "string"}, self._memory_add_fact),
            ("memory_delete_fact", "Deletes personal facts from memory that match a keyword. Use this when the user asks to forget or remove something about themselves.", {"keyword": "string"}, self._memory_delete_fact),
            ("memory_delete_research", "Deletes research memory entries that match a keyword. Use this when the user asks to forget research about a topic.", {"keyword": "string"}, self._memory_delete_research),
            ("memory_clear_research", "Clears ALL research memory entries. Use only when user explicitly asks to clear all research memory.", {}, self._memory_clear_research),
            ("list_skills", "Lists all installed Agent Skills (specialised playbooks) with their names and descriptions. Use when deciding whether a skill applies to the user's request.", {}, self._list_skills),
            ("generate_pptx", "Generate a beautiful PowerPoint (.pptx) on any topic using AI. Optionally provide template_pptx path to match brand style (colors, fonts, layouts). Saves to output/ folder. Use when user asks to create slides, a presentation, a PowerPoint, or a deck.", {"topic": "string", "outline": "string", "template_pptx": "string", "output_path": "string", "slide_count": "string"}, self._generate_pptx),
            ("extract_pptx_style", "Inspect an existing .pptx and display its Style DNA: colors, fonts, slide size, logo positions. Use when user wants to see the style of a template before generating new slides.", {"pptx_path": "string"}, self._extract_pptx_style),
            ("load_skill", "Loads the full instruction body of an installed skill by name. Call this BEFORE acting on a task that matches a skill, then follow the returned instructions.", {"name": "string"}, self._load_skill),
            ("comfyui_check_job", "Check the status of a ComfyUI image generation job submitted with comfyui_generate_image. Poll every ~10 seconds until status is completed or failed. When done, the PNG is auto-downloaded to output/.", {"prompt_id": "string"}, self._comfyui_check_job),
            ("comfyui_list_models", "List all Stable Diffusion checkpoint models available in ComfyUI. Call this when user asks what models are available for image generation.", {}, self._comfyui_list_models),
            ("comfyui_generate_image", "Generate an image using Stable Diffusion via the local ComfyUI instance (192.168.1.176:8188). Use when user asks to generate, draw, create, or imagine an image. Saves PNG to output/ folder. 'model' sets the UNET/diffusion model (e.g. z_image_turbo_bf16.safetensors). Call comfyui_list_models first to see available UNETLoader models.", {"prompt": "string", "negative_prompt": "string", "model": "string", "width": "string", "height": "string", "steps": "string", "cfg": "string", "seed": "string", "sampler": "string", "scheduler": "string", "output_path": "string"}, self._comfyui_generate_image),
            ("comfyui_get_queue_status", "Check ComfyUI job queue - how many images are currently generating or pending.", {}, self._comfyui_get_queue_status),
            ("comfyui_system_stats", "Get hardware stats from the ComfyUI host (GPU/MPS VRAM, RAM, ComfyUI version).", {}, self._comfyui_system_stats),
        ]

        for name, desc, params, handler in tools_config:
            self.tools.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": desc,
                        "parameters": {
                            "type": "object",
                            "properties": {k: {"type": v, "description": k.replace("_", " ")} for k, v in params.items()},
                            "required": list(params.keys()),
                        },
                    },
                }
            )
            self.tool_handlers[name] = handler

    async def execute_tool(self, name: str, args: Dict):
        """Execute a named tool and return its result.

        Telemetry: every call is wrapped in one OTel child span ``tool/<name>``
        carrying:
          - ``tool.name``         : tool identifier
          - ``session.id``        : owning session (never None — set in __init__)
          - ``tool.parameters``   : JSON preview of the call arguments
          - ``tool.duration_ms``  : wall-clock execution time in milliseconds
          - ``tool.result_preview``: truncated preview of the return value
          - ``error.type`` / ``error.message`` : set on exception
        """
        # ── OTel span setup ────────────────────────────────────────────────
        try:
            from opentelemetry import trace
            from opentelemetry.trace import Status, StatusCode

            tracer = trace.get_tracer("beacon.tools")
            # session_id is always a valid UUID string (set in __init__).
            span_attrs: Dict[str, Any] = {
                "tool.name": name,
                "session.id": self.session_id,
                "tool.parameters": _params_preview(args),
            }
        except Exception:
            tracer = None  # OTel not initialised — run without tracing

        t0 = time.perf_counter()

        async def _run():
            # Temporary/incognito turn: refuse memory-writing tools so nothing
            # from this session is persisted to long-term memory.
            if self.ephemeral and name in self._EPHEMERAL_BLOCKED_TOOLS:
                logger.info("[Temporary] blocked memory-writing tool '%s' in ephemeral turn", name)
                return json.dumps({
                    "error": "temporary_chat",
                    "message": (
                        f"'{name}' is disabled in temporary chat — nothing is saved to "
                        "long-term memory in this mode. Turn off temporary chat first if "
                        "you want to remember this."
                    ),
                })

            from core.agent.plan_mode import PlanMode
            plan = PlanMode.intercept(name, args, enabled=self.plan_mode)
            if plan is not None:
                return plan.description

            if name not in self.tool_handlers:
                if self.mcp_manager:
                    result = await self.mcp_manager.call_tool(name, args)
                    if result is None:
                        return json.dumps({"error": f"Unknown tool: {name}"})
                    return result
                return f"Unknown tool: {name}"

            normalized_args = self._normalize_tool_args(name, args)

            handler = self.tool_handlers[name]
            sig = inspect.signature(handler)

            missing = [
                p
                for p, v in sig.parameters.items()
                if p != "self"
                and v.kind not in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
                and v.default is inspect.Parameter.empty
                and p not in normalized_args
            ]
            if missing:
                return f"Error: tool '{name}' missing required parameter(s): {', '.join(missing)}"

            accepted = {
                p for p, v in sig.parameters.items() if p != "self" and v.kind not in (inspect.Parameter.VAR_POSITIONAL,)
            }
            has_var_keyword = any(v.kind == inspect.Parameter.VAR_KEYWORD for v in sig.parameters.values())
            if not has_var_keyword:
                normalized_args = {k: v for k, v in normalized_args.items() if k in accepted}

            return await self.tool_handlers[name](**normalized_args)

        if tracer is None:
            return await _run()

        with tracer.start_as_current_span(
            f"tool/{name}",
            attributes=span_attrs,
            kind=trace.SpanKind.INTERNAL,
        ) as span:
            try:
                result = await _run()
                duration_ms = round((time.perf_counter() - t0) * 1000, 2)
                span.set_attribute("tool.duration_ms", duration_ms)
                span.set_attribute("tool.result_preview", _result_preview(result))
                span.set_status(Status(StatusCode.OK))
                logger.debug("[telemetry] tool=%s duration=%.1fms", name, duration_ms)
                return result
            except Exception as exc:
                duration_ms = round((time.perf_counter() - t0) * 1000, 2)
                span.set_attribute("tool.duration_ms", duration_ms)
                span.set_attribute("error.type", type(exc).__name__)
                span.set_attribute("error.message", str(exc)[:400])
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR, description=str(exc)))
                raise

    def _normalize_tool_args(self, tool_name: str, args: Dict) -> Dict:
        param_mappings = {
            "read_file": {"path": "file_path", "filename": "file_path", "file": "file_path"},
            "write_file": {"path": "file_path", "filename": "file_path", "file": "file_path"},
            "list_files": {"path": "directory", "dir": "directory", "folder": "directory"},
            "execute_command": {
                "cmd": "command",
                "shell_command": "command",
                "shell": "command",
                "code": "command",
                "script": "command",
                "bash": "command",
                "input": "command",
            },
            "execute_long_command": {
                "cmd": "command",
                "shell_command": "command",
                "shell": "command",
                "code": "command",
                "script": "command",
                "bash": "command",
                "input": "command",
            },
        }
        if tool_name not in param_mappings:
            return args

        normalized = {}
        mapping = param_mappings[tool_name]
        for key, value in args.items():
            normalized_key = mapping.get(key, key)
            normalized[normalized_key] = value
        return normalized

    async def cleanup(self):
        try:
            if self._context and self._context is not self._shared_context:
                # Only close contexts we own (not the shared pool context)
                await self._context.close()
                self._context = None
                self.page = None
            elif self._shared_context:
                # Pooled context — just drop our page reference, pool owns lifecycle
                self.page = None
            elif self._context:
                await self._context.close()
                self._context = None
                self.page = None
        except Exception:
            pass

        if not self._shared_browser and not self._shared_context:
            try:
                if self.browser:
                    await self.browser.close()
                    self.browser = None
            except Exception:
                pass
            try:
                if self.playwright:
                    await self.playwright.stop()
                    self.playwright = None
            except Exception:
                pass
