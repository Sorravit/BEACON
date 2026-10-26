#!/usr/bin/env python3
"""
core/agent/base.py — the AIAgent class.

Composes the topic mixins and defines the agent lifecycle methods (init,
MCP loading, clear, shutdown, interactive/CLI run). Behaviour is identical to
the original monolithic ``main.py`` AIAgent class.
"""

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.agent.runtime import (
    logger,
    AsyncOpenAI,
    MCPManager,
    SkillManager,
    VectorMemory,
    ToolManager,
    MCP_CONFIG_FILE,
    VERSION,
)
from core.agent.config import Config
from core.agent.prompts import SYSTEM_PROMPT
from core.agent.memory_mixin import MemoryMixin
from core.agent.skills_mixin import SkillsMixin
from core.agent.tooling_mixin import ToolingMixin
from core.agent.response_mixin import ResponseMixin
from core.agent.conversation_mixin import ConversationMixin


class AIAgent(MemoryMixin, SkillsMixin, ToolingMixin, ResponseMixin, ConversationMixin):
    """Main AI agent that handles conversations and tool execution."""

    def __init__(self, config: Config):
        """Initialize the AI agent with configuration."""
        self.config = config
        self.client: Optional[AsyncOpenAI] = None
        self.conversation: List[Dict[str, Any]] = []
        self.tools: Optional[ToolManager] = None
        self.mcp_manager: Optional[MCPManager] = None
        self.tools_available = False
        self.vector_memory: Optional[VectorMemory] = None
        self.memory_available = False
        self.skill_manager: Optional[SkillManager] = None
        self.memory_worker = None  # MemoryWorker (Phase 2)
        self.browser_pool = None  # BrowserPool  (Phase 6)
        self._last_dispatched_skill: str = ""
        # Cache for the (expensive, ~80k-char) tools prompt. Invalidated when the
        # available tool/MCP set changes (keyed on tool-name signature).
        self._tools_prompt_cache: Optional[str] = None
        self._tools_prompt_key: Optional[tuple] = None


    async def _get_browser_context(self, session_id: str = ""):
        """Return the BrowserContext for session_id from the shared pool."""
        if self.browser_pool is None:
            from core.browser_pool import BrowserPool
            self.browser_pool = BrowserPool()
        return await self.browser_pool.get_context(session_id or "default")

    async def initialize(self) -> bool:
        """
        Initialize the AI agent and its tools.
        
        Returns:
            bool: True if initialization successful, False otherwise.
        """
        try:
            # Phase 5 / #3: AsyncOpenAI client — no worker threads for LLM calls.
            # The SDK's own (httpx) timeout must be generous enough not to pre-empt
            # long, legitimately-streaming responses. Per-call inactivity limits are
            # enforced in get_response (LLM_STREAM_IDLE_TIMEOUT for streaming, a total
            # wall-clock guard for non-streaming), so here we set a large ceiling.
            _llm_timeout = float(os.getenv("LLM_REQUEST_TIMEOUT", "0"))
            _llm_retries = int(os.getenv("LLM_MAX_RETRIES", "2"))
            self.client = AsyncOpenAI(
                api_key=self.config.api_key,
                base_url=self.config.base_url,
                timeout=_llm_timeout if _llm_timeout > 0 else None,
                max_retries=_llm_retries,
                # Override SDK default User-Agent: IBM SE flags it as Coding Agent
                # blocking models like claude-opus-5-5 with E003 error.
                default_headers={"User-Agent": "BEACON/1.0"},
            )

            # Initialize MCP manager
            self.mcp_manager = MCPManager()

            # Load MCP servers from config
            await self._load_mcp_servers()

            # Discover Agent Skills (SKILL.md playbooks) — progressive disclosure
            self.skill_manager = SkillManager.load()
            if self.skill_manager.has_skills():
                logger.info("✅ %d skill(s) available: %s",
                            len(self.skill_manager), ", ".join(self.skill_manager.names()))

            # Initialize vector memory (Weaviate) — optional, graceful if unavailable
            weaviate_port = int(os.getenv("WEAVIATE_PORT", "8099"))
            self.vector_memory = VectorMemory(
                openai_api_key=self.config.api_key,
                weaviate_url=f"http://localhost:{weaviate_port}",
                openai_base_url=self.config.base_url,
            )
            self.memory_available = await self.vector_memory.initialize()
            if self.memory_available:
                logger.info("✅ Vector memory (Weaviate) available")
                # Phase 2 / auto-memory: start the background extraction worker
                from core.memory_worker import MemoryWorker
                self.memory_worker = MemoryWorker(self)
                self.memory_worker.start()
            else:
                logger.info("ℹ️  Vector memory unavailable — running without persistent memory")
            # Phase 6 / #2: create browser pool (lazy — Chromium launched on first use)
            from core.browser_pool import BrowserPool
            self.browser_pool = BrowserPool()

            if self.config.enable_tools:
                self.tools = ToolManager(vector_memory=self.vector_memory, mcp_manager=self.mcp_manager, skill_manager=self.skill_manager)
                self.tools_available = await self.tools.initialize()

                # mcp_manager already loaded above — update reference in ToolManager
                if self.tools:
                    self.tools.mcp_manager = self.mcp_manager

                # Add system message establishing tool usage context
                if self.tools_available:
                    # Ensure output/temp directories exist for AI-generated files
                    Path("output").mkdir(exist_ok=True)
                    Path("temp").mkdir(exist_ok=True)
                    system_message = {"role": "system", "content": SYSTEM_PROMPT}
                    # Progressive disclosure: append the skills catalog (names +
                    # descriptions only) so the model knows what playbooks exist
                    # and can load the full body on demand via load_skill.
                    if self.skill_manager and self.skill_manager.has_skills():
                        system_message["content"] += self.skill_manager.system_prompt_block()
                    self.conversation.append(system_message)

            logger.info("Agent initialized successfully")
            return True
        except Exception as e:
            logger.error(f"Agent initialization failed: {e}")
            return False

    async def _load_mcp_servers(self):
        """Load MCP servers from config file"""
        try:
            config_file = Path(MCP_CONFIG_FILE)
            if not config_file.exists():
                logger.info(f"No {MCP_CONFIG_FILE} found, skipping MCP servers")
                return

            with open(config_file) as f:
                mcp_config = json.load(f)

            servers = mcp_config.get("servers", {})
            for server_name, server_config in servers.items():
                command = server_config.get("command")
                args = server_config.get("args", [])
                env = server_config.get("env", None)
                # "lazy": true → register the server (tools visible to the model)
                # but don't spawn its process until a tool of that server is
                # actually called. Keeps browser-backed servers (Playwright)
                # from opening Chrome at boot.
                lazy = bool(server_config.get("lazy", False))

                if command and self.mcp_manager:
                    logger.info(f"Loading MCP server: {server_name}{' (lazy)' if lazy else ''}")
                    success = await self.mcp_manager.add_server(server_name, command, args, env=env, lazy=lazy)
                    if success:
                        logger.info(f"✅ MCP server {server_name} loaded")
                    else:
                        logger.warning(f"⚠️  Failed to load MCP server {server_name}")

        except Exception as e:
            logger.error(f"Error loading MCP servers: {e}")


    def clear(self):
        """Clear all conversation history"""
        self.conversation.clear()

    async def shutdown(self):
        """Shut down agent resources: worker, browser pool, tools, memory."""
        # Stop the auto-memory background worker first
        try:
            if self.memory_worker:
                await self.memory_worker.stop()
        except Exception as e:
            logger.debug(f"MemoryWorker shutdown failed: {e}")

        try:
            if self.tools:
                await self.tools.cleanup()
        except Exception as e:
            logger.debug(f"Tool cleanup during shutdown failed: {e}")

        # Phase 6 / #2: shut down the browser pool
        try:
            if self.browser_pool:
                await self.browser_pool.shutdown()
                self.browser_pool = None
        except Exception as e:
            logger.debug(f"BrowserPool shutdown failed: {e}")

        # Always attempt vector memory shutdown last so loky resources are released.
        try:
            if self.vector_memory:
                await self.vector_memory.close()
        except Exception as e:
            logger.debug(f"Vector memory shutdown failed: {e}")

    async def run(self, mode: str = "chat", task: Optional[str] = None):
        """
        Run the agent in specified mode.
        
        Args:
            mode: "chat" for interactive chat, "agent" for programmatic/task mode
            task: Optional task to run immediately in agent mode
        """
        if mode == "agent":
            # Agent mode - programmatic/task interface
            from api.agent_api import AgentAPI
            api = AgentAPI(self)

            if task:
                from datetime import datetime
                start_time = datetime.now()
                timestamp = start_time.strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
                print(f"\n{timestamp} - 🚀 Running task: {task}")
                print("=" * 60)
                result = await api.run_task(task)

                end_time = datetime.now()
                timestamp = end_time.strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]

                # Calculate total elapsed time in human-readable format
                duration_secs = result.get('duration_seconds') or (end_time - start_time).total_seconds()
                hours, remainder = divmod(int(duration_secs), 3600)
                minutes, seconds = divmod(remainder, 60)
                if hours > 0:
                    duration_str = f"{hours}h {minutes}m {seconds}s"
                elif minutes > 0:
                    duration_str = f"{minutes}m {seconds}s"
                else:
                    duration_str = f"{duration_secs:.2f}s"

                print("\n" + "=" * 60)
                print(f"{timestamp} - 🏁 TASK COMPLETED")
                print(f"⏱️  Total time: {duration_str}")
                print("=" * 60)
                print(f"Status: {result.get('status', 'unknown')}")
                print(f"Success: {result.get('success', False)}")

                if result.get('result'):
                    print("\nRESULT:")
                    print("-" * 20)
                    print(result['result'])
                    print("-" * 20)
                elif result.get('error'):
                    print(f"\nERROR: {result['error']}")

                print("=" * 60 + "\n")

                await self.shutdown()
                return result

            print("=" * 60)
            print("🤖 AGENT MODE - Programmatic Interface")
            print("=" * 60)
            print("Agent is ready for programmatic task execution.")
            print("Use the AgentAPI to run tasks programmatically.")
            print("See example_agent_usage.py for examples.")
            print("-" * 60)
            print("\nTo run a task directly from CLI:")
            print(f"  python {sys.argv[0]} --mode agent \"your task here\"")
            print("-" * 60)
            return api

        # Chat mode - interactive conversation
        print("=" * 60)
        print(f"🤖 AUTONOMOUS AI AGENT (v{VERSION}) - CHAT MODE")
        print("=" * 60)
        self.config.display()
        if self.tools_available:
            tool_count = 0
            if self.tools:
                tool_count += len(self.tools.tools)
            if self.mcp_manager:
                tool_count += len(self.mcp_manager.get_all_tools_for_openai())
            print(f"🔧 Tools: {tool_count} available")
            print("⚡ I take action immediately - just ask!")
            print("🕐 Time/Date | 🔍 Web Search | 📁 Files | 🌐 Browser | 💻 Commands")
        print("\nCommands: help, clear, quit, agent")
        print("-" * 60)

        # Use prompt_toolkit for rich input: arrow keys, history recall (↑), no length limit
        try:
            from prompt_toolkit import PromptSession
            from prompt_toolkit.history import FileHistory
            session = PromptSession(history=FileHistory(".chat_history"))
        except ImportError:
            session = None

        while True:
            try:
                from datetime import datetime
                prompt_label = f"\n👤 You [{datetime.now().strftime('%H:%M:%S')}]: "
                if session:
                    user_input = await asyncio.get_event_loop().run_in_executor(
                        None, lambda: session.prompt(prompt_label)
                    )
                else:
                    user_input = input(prompt_label)
                user_input = user_input.strip()
                if not user_input:
                    continue

                if user_input.lower() in ['quit', 'exit', 'q']:
                    print("\n👋 Goodbye!")
                    break

                if user_input.lower() in ['clear', 'reset']:
                    self.clear()
                    print("🔄 Cleared!")
                    continue

                if user_input.lower() == 'agent':
                    print("\n🤖 Switching to Agent Mode...")
                    print("To use agent mode programmatically, see example_agent_usage.py")
                    print("Agent mode allows you to:")
                    print("  - Run tasks programmatically")
                    print("  - Execute multi-step workflows")
                    print("  - Monitor task progress")
                    print("  - Get detailed reports")
                    continue

                if user_input.lower() == 'help':
                    print("\n📖 I'm an autonomous agent - I act immediately!")
                    print("\nExamples:")
                    print("  'what time is it?' → I'll get the time")
                    print("  'latest aviation accidents' → I'll search Google")
                    print("  'list files here' → I'll list directory")
                    print("  'open google.com' → I'll launch browser")
                    print("\nCommands:")
                    print("  quit/exit - Exit")
                    print("  clear - Clear history")
                    print("  agent - Info about agent mode")
                    continue

                print("\n🔄 Agent working...")
                response = await self.get_response(user_input)
                if response:
                    timestamp = datetime.now().strftime("%H:%M:%S")
                    print(f"\n✅ [{timestamp}] {response}")
                else:
                    print("❌ Failed to get response")

            except (KeyboardInterrupt, EOFError):
                print("\n\n👋 Goodbye!")
                break
            except Exception as e:
                logger.error(f"Error: {e}")
                print("❌ An error occurred")

        await self.shutdown()
