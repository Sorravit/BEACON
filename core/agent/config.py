#!/usr/bin/env python3
"""
core/agent/config.py — configuration manager for the AI assistant.

Extracted verbatim from the original ``main.py``.
"""

import os
from pathlib import Path
from typing import Optional

from core.agent.runtime import (
    ModelRegistry,
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    DEFAULT_TEMPERATURE,
    DEFAULT_MAX_TOKENS,
)


class Config:
    """Configuration manager for the AI assistant."""

    def __init__(self):
        """Initialize configuration from environment variables and .env file."""
        self._load_env_file()
        self._load_config()

    def _load_env_file(self):
        """Load environment variables from .env file if it exists."""
        env_file = Path(".env")
        if not env_file.exists():
            return

        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue

            key, value = line.split("=", 1)
            key = key.strip()
            # Only set if not already in environment (env always wins over .env file)
            if key not in os.environ:
                os.environ[key] = value.strip().strip("\"'")

    def _load_config(self):
        """Load configuration values from environment."""
        self.api_key = os.getenv("OPENAI_API_KEY")
        self.base_url = os.getenv("OPENAI_BASE_URL", DEFAULT_BASE_URL)
        self.model = os.getenv("AI_MODEL", DEFAULT_MODEL)
        self.temperature = float(os.getenv("AI_TEMPERATURE", str(DEFAULT_TEMPERATURE)))
        self.max_tokens = int(os.getenv("AI_MAX_TOKENS", str(DEFAULT_MAX_TOKENS)))
        self.enable_tools = os.getenv("ENABLE_TOOLS", "true").lower() == "true"

        # ── Claude Code --effort → extended thinking budget ───────────────────
        # Values: low | medium | high | xhigh | max  (or None to disable)
        # Only activates on models with supports_thinking: true in models.yaml
        self.effort_level = os.getenv("BEACON_EFFORT_LEVEL", None)

        # ── Claude Code --fallback-model → model fallback on 529 ─────────────
        # Comma-separated list of models to try when primary returns 529/503.
        # e.g. BEACON_FALLBACK_MODELS=claude-haiku-4-5,claude-sonnet-4-5
        _fb_env = os.getenv("BEACON_FALLBACK_MODELS", "")
        self.fallback_models: list = [m.strip() for m in _fb_env.split(",") if m.strip()]

        # ── Claude Code --autocompact → LLM-based context summarisation ───────
        # BEACON_COMPACT_THRESHOLD=0.80  (fraction of context window; default 80%)
        # When context exceeds this, Beacon summarises history instead of just trimming.
        self.autocompact_threshold = float(os.getenv("BEACON_COMPACT_THRESHOLD", "0.80"))

        # ── Claude Code --permission-mode plan → dry-run mode ─────────────────
        # BEACON_PLAN_MODE=true  enables plan mode globally.
        # Can also be toggled per-request via the API.
        if os.getenv("BEACON_PLAN_MODE", "").lower() in ("1", "true", "yes"):
            try:
                from core.agent.plan_mode import set_plan_mode
                set_plan_mode(True)
            except ImportError:
                pass

        # Optional map of local project shortcuts injected into the system prompt
        # so the agent reads local files before hitting remote sources. Format:
        #   LOCAL_PROJECT_PATHS="krs-service=/path/one,BEACON=/path/two"
        # Absent/empty → no local-path rules are injected (machine-agnostic).
        self.local_project_paths = self._parse_local_project_paths(
            os.getenv("LOCAL_PROJECT_PATHS", "")
        )

        # Curated registry of selectable models + per-role defaults (models.yaml).
        # Loaded once here so chat and orchestration share a single source of truth.
        self.models = ModelRegistry.load(env_default=self.model)
        # Honour the registry default unless AI_MODEL was explicitly set.
        if "AI_MODEL" not in os.environ:
            self.model = self.models.default_model

        # ── Provider resolution ───────────────────────────────────────────────
        # When models.yaml has a `providers:` block, resolve base_url + api_key
        # from the active model's declared provider.  Supports IBM ICA, local
        # Ollama, and any future endpoints without touching code.
        # Falls back to OPENAI_BASE_URL / OPENAI_API_KEY when providers absent.
        provider = self.models.get_provider(self.model)
        if provider:
            self.base_url = provider.resolved_base_url  # honours OLLAMA_BASE_URL / ICA_BASE_URL override
            self.api_key = provider.api_key

    @staticmethod
    def _parse_local_project_paths(raw: str) -> "dict[str, str]":
        """Parse ``name=path,name=path`` env value into an ordered mapping."""
        paths: dict[str, str] = {}
        for entry in raw.split(","):
            entry = entry.strip()
            if not entry or "=" not in entry:
                continue
            name, path = entry.split("=", 1)
            name, path = name.strip(), path.strip()
            if name and path:
                paths[name] = path
        return paths

    def resolve_model(self, requested: Optional[str] = None, role: Optional[str] = None) -> str:
        """Resolve a requested/role model id to a valid registered model.

        Resolution order: an explicit valid ``requested`` id → the role default
        from models.yaml → the global default. The global ``self.model`` is only
        used as the request when no role is supplied, so role-scoped sub-agents
        correctly pick up their per-role defaults instead of the chat model.
        """
        if requested is None and role is None:
            requested = self.model
        return self.models.resolve(requested, role=role)

    def validate(self) -> bool:
        """Validate that required configuration is present."""
        return bool(self.api_key)

    def display(self):
        """Display current configuration."""
        print(f"Model: {self.model}")
        print(f"Endpoint: {self.base_url}")
        print(f"Tools: {self.enable_tools}")
        print(f"Models available: {len(self.models.ids())}")
