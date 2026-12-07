#!/usr/bin/env python3
"""
core/agent/response_mixin.py — the streaming get_response engine.
"""

import asyncio
import json
import os
import re
import time
from contextlib import nullcontext
from typing import Dict, List, Optional

from core.agent.runtime import (
    logger,
    get_session_id,
    record_llm_call,
    _TELEMETRY_AVAILABLE,
    _get_llm_sem,
    ToolManager,
    MAX_TOOL_ITERATIONS,
    MAX_MEMORY_CONTEXT_CHARS,
    MAX_CONVERSATION_TOKENS,
)
from core.agent.stream_filter import _ToolMarkupStreamFilter
from core.response_cleaner import clean_response as _heal_response


class ResponseMixin:
    """Mixin methods for AIAgent (see module docstring)."""

    async def get_response(self, user_input: str, conversation: Optional[List[Dict]] = None, tools: Optional["ToolManager"] = None, token_callback=None, model: Optional[str] = None, ephemeral: bool = False, inject_callback=None) -> Optional[str]:
        """
        Get AI response with prompt-based tool execution loop (Cline/Roo style).
        
        Args:
            user_input: User's message
            conversation: Optional external conversation list (stateless/per-request mode).
                          If None, falls back to self.conversation (CLI/backward-compat mode).
            tools: Optional per-request ToolManager. If provided, used instead of self.tools so
                   concurrent requests never share or mutate the agent's tool reference.
            model: Optional model id override for this call. Resolved against the
                   curated registry; invalid ids fall back to the chat default.
            ephemeral: When True this is a temporary/incognito turn — ALL learning is
                   disabled (no personal-fact extraction, no research-memory writes,
                   no auto-memory worker submissions). The turn still answers normally
                   and may read existing memory, but writes nothing back.
            inject_callback: Optional zero-arg callable returning a list of NEW user
                   messages typed while this turn was running (Claude-Code style
                   mid-turn steering). It is polled after each tool round and just
                   before the turn would finish; any returned messages are folded
                   into the conversation so the agent adapts without restarting.
            
        Returns:
            Optional[str]: AI response or None if error occurred
        """
        if not self.client:
            return None

        # Resolve the model for this call from the curated registry (never trust
        # a raw client value — an unknown id degrades to the chat default).
        effective_model = self.config.resolve_model(model, role="chat")
        # ── per-request client: re-route if model lives on a different provider ──
        # Use getattr so tests that build config as SimpleNamespace (no get_provider)
        # or MagicMock still work — they fall through to self.client safely.
        from core.models import ProviderConfig as _ProviderConfig
        _get_provider_fn = getattr(self.config.models, 'get_provider', None)
        _prov = _get_provider_fn(effective_model) if callable(_get_provider_fn) else None
        _cfg_base_url = getattr(self.config, 'base_url', '')
        if (
            isinstance(_prov, _ProviderConfig)
            and _prov.resolved_base_url != _cfg_base_url
        ):
            from openai import AsyncOpenAI as _AsyncOpenAI
            _api_key = os.environ.get(_prov.api_key_env, '') or getattr(self.config, 'api_key', '')
            _effective_client = _AsyncOpenAI(
                base_url=_prov.resolved_base_url,
                api_key=_api_key,
                timeout=600,
                # Override SDK default User-Agent: IBM SE flags it as Coding Agent
                # blocking models like claude-opus-5-5 with E003 error.
                default_headers={"User-Agent": "BEACON/1.0"},
            )
        else:
            _effective_client = self.client
        # ─────────────────────────────────────────────────────────────────────────


        # Resolve which ToolManager to use for this call — never mutate self.tools
        effective_tools = tools if tools is not None else self.tools

        # Helper: push a full string to the UI via token_callback in 24-char
        # batches. Used by every return path that must not produce a blank bubble
        # (warning fallback, iteration backstop, empty-after-strip recovery).
        def _stream_out(text: str) -> None:
            if not token_callback or not text:
                return
            _BATCH = 24
            for _i in range(0, len(text), _BATCH):
                try:
                    token_callback(text[_i:_i + _BATCH])
                except Exception:
                    pass

        # Use passed-in conversation or fall back to self.conversation (backward compat)
        if conversation is not None:
            conv = conversation  # stateless mode: caller owns this list
        else:
            conv = self.conversation  # CLI mode: mutate self.conversation as before

        # Build tools prompt once and store it for use in the first iteration only.
        # We do NOT permanently inject it into conv[0] because:
        #   1. conv[0] is a shared reference to agent.conversation[0] — mutating it
        #      would corrupt the shared system message across sessions.
        #   2. Including the full 80k-char tools prompt in EVERY iteration (including
        #      the tool-results feedback round-trip) bloats the payload and causes
        #      IBM ICA (and other APIs with tight context limits) to return 400.
        # Instead, we pass a _first-iteration-only_ system message with the tools
        # description, and strip it back to the base system content for subsequent
        # iterations.
        _base_system_content = conv[0]["content"] if conv and conv[0]["role"] == "system" else ""
        # MEMORY-FIRST: prepend local path rules (from config) so BEACON checks
        # local files before remote sources. Injected only when configured via
        # LOCAL_PROJECT_PATHS, keeping the engine machine-agnostic.
        local_paths = getattr(self.config, "local_project_paths", None) or {}
        if local_paths:
            _path_lines = "\n".join(
                f"   {name:<14} : {path}" for name, path in local_paths.items()
            )
            _local_rules = (
                "\nCRITICAL - MEMORY-FIRST LOCAL PATH RULES (before every tool call):\n"
                "1. For project code READ LOCAL FILES FIRST. Never open a remote repo unless asked.\n"
                f"{_path_lines}\n"
                "2. Use execute_command or read_file with the local path above.\n"
                "3. Only open URL/browser when explicitly asked OR local path missing.\n"
            )
            _base_system_content = _base_system_content + _local_rules

        _tools_prompt = self._build_tools_prompt() if self.tools_available else ""

        try:
            # (tools prompt is applied per-iteration below, not permanently here)
            pass

            # SKILL DISPATCH: route to specialist agent before LLM loop
            self._last_dispatched_skill = ""  # reset before each request
            _skill_out = await self._maybe_dispatch_skill(user_input)
            if _skill_out is not None:
                _stream_out(_skill_out)
                conv.append({"role": "assistant", "content": _skill_out})
                # Phase 2 / auto-memory: also learn from skill dispatches
                if ephemeral:
                    logger.info("[AutoMemory] ephemeral turn — skipping skill-dispatch learning")
                elif self.memory_worker is None:
                    logger.warning(
                        "[AutoMemory] memory_worker is None — skipping"
                        " _auto_memory_extract for this turn (skill-dispatch path)"
                    )
                elif self.memory_available:
                    self.memory_worker.submit(
                        user_input, _skill_out, get_session_id() or ""
                    )
                return _skill_out
            # END SKILL DISPATCH

            # --- Vector memory: detect and store personal facts from user input ---
            if not ephemeral and self.memory_available and self.vector_memory:
                await self._extract_and_store_facts(user_input)

            # --- Vector memory: inject relevant context as prefix (capped size) ---
            memory_prefix = ""
            if self.memory_available and self.vector_memory:
                raw_prefix = await self.vector_memory.build_context_prompt(user_input)
                # Cap memory context to avoid token overflow
                if raw_prefix and len(raw_prefix) > MAX_MEMORY_CONTEXT_CHARS:
                    raw_prefix = raw_prefix[:MAX_MEMORY_CONTEXT_CHARS] + "\n...[memory truncated]\n\n"
                memory_prefix = raw_prefix

            user_message = (memory_prefix + user_input) if memory_prefix else user_input
            conv.append({"role": "user", "content": user_message})

            # Trim AFTER adding the new message so trimming sees the full picture.
            # tiktoken encoding is CPU-bound; run it in a worker thread so the
            # single asyncio event loop stays responsive and concurrent streams
            # are not starved (root cause of intermittent "returns nothing").
            # Summarise old history before trim would drop it (Claude Code's
            # autocompact). Budget = whichever is smaller: the model's context
            # or the trim limit, so this always fires before trimming does.
            try:
                from core.agent.autocompact import maybe_autocompact
                _ctx = getattr(self.config.models.get(effective_model), 'context', None)
                _budget = min(_ctx or MAX_CONVERSATION_TOKENS, MAX_CONVERSATION_TOKENS)
                await maybe_autocompact(
                    conv,
                    context_window=_budget,
                    client=_effective_client,
                    model=effective_model,
                    threshold_ratio=getattr(self.config, 'autocompact_threshold', 0.80),
                    count_tokens=self._get_conversation_tokens,
                )
            except Exception as _ac_exc:
                logger.warning("[autocompact] skipped: %s", _ac_exc)
            await asyncio.to_thread(self._trim_conversation, conv)

            # Mid-turn steering: poll for messages the user typed while we work.
            def _drain_injected() -> List[str]:
                if inject_callback is None:
                    return []
                try:
                    return [m for m in (inject_callback() or []) if m and m.strip()]
                except Exception as _inj_exc:
                    logger.warning("[steer] inject_callback failed: %s", _inj_exc)
                    return []

            _prior_final: List[str] = []  # answers already streamed before a steer restarted the loop

            # Agent loop - allow multiple tool calls
            # For long-running tasks (courses, etc.), use a very high limit
            # Configured via MAX_TOOL_ITERATIONS constant at top of file
            for iteration in range(MAX_TOOL_ITERATIONS):
                # On the first iteration: inject tools prompt into system message so
                # the model knows the tool format.  On subsequent iterations (tool
                # results feedback): use the base system content only to keep the
                # payload small and avoid 400 errors from context-size limits.
                if conv and conv[0]["role"] == "system":
                    if iteration == 0 and _tools_prompt:
                        conv[0] = {"role": "system", "content": _base_system_content + _tools_prompt}
                    else:
                        conv[0] = {"role": "system", "content": _base_system_content}

                # Reset per-iteration live-streaming flag (each LLM call is independent).
                _live_streamed = False

                # Per-model max_output cap: some SE models (e.g. opus-4-8,
                # opus-5, sonnet-5) have a lower output limit than the global
                # AI_MAX_TOKENS default. Use the model registry value when set.
                _model_info = self.config.models.get(effective_model)
                _model_max_out = getattr(_model_info, 'max_output', None)
                _effective_max_tokens = (
                    min(_model_max_out, self.config.max_tokens)
                    if _model_max_out else self.config.max_tokens
                )
                # Use fixed_temperature if the model requires it (e.g. claude-opus-4-8,
                # claude-opus-5 only accept temperature=1; any other value → HTTP 400).
                _fixed_temp = getattr(_model_info, 'fixed_temperature', None)
                _effective_temperature = _fixed_temp if _fixed_temp is not None else self.config.temperature
                params = {
                    "model": effective_model,
                    "messages": conv,
                    "temperature": _effective_temperature,
                    "max_tokens": _effective_max_tokens
                }

                # NO tools parameter - use prompt-based approach instead

                # ── EFFORT / EXTENDED THINKING (learned from Claude Code --effort) ─
                # If the model supports_thinking AND an effort level is configured,
                # activate extended thinking with the corresponding token budget.
                _effort_level = getattr(self.config, 'effort_level', None)
                _supports_thinking = getattr(_model_info, 'supports_thinking', False)
                if _effort_level and _supports_thinking:
                    try:
                        from core.agent.effort import build_thinking_param
                        _thinking = build_thinking_param(
                            _effort_level, _supports_thinking, _effective_max_tokens,
                        )
                        if _thinking:
                            # AsyncOpenAI rejects unknown kwargs — extra_body passes it through.
                            params.setdefault("extra_body", {})["thinking"] = _thinking
                            params["temperature"] = 1  # required for extended thinking
                            logger.info(
                                "[effort] Extended thinking enabled: level=%s budget=%d tokens model=%s",
                                _effort_level, _thinking["budget_tokens"], effective_model,
                            )
                    except Exception as _eff_exc:
                        logger.warning("[effort] Could not enable extended thinking: %s", _eff_exc)
                # ─────────────────────────────────────────────────────────────────

                # One OTel span per LLM request
                llm_span_cm = (
                    record_llm_call(
                        effective_model,
                        session_id=get_session_id(),
                        temperature=self.config.temperature,
                        max_tokens=self.config.max_tokens,
                        message_count=len(conv),
                        streaming=bool(token_callback),
                    )
                    if _TELEMETRY_AVAILABLE
                    else nullcontext()
                )

                # Streaming uses an INACTIVITY (idle) timeout rather than a total
                # wall-clock cap: a response may take arbitrarily long as long as
                # the server keeps sending chunks. The timer resets on every chunk
                # received (including empty/keepalive/reasoning chunks), so only a
                # genuine stall (no data for LLM_STREAM_IDLE_TIMEOUT seconds) aborts.
                # Set LLM_STREAM_IDLE_TIMEOUT=0 to disable the idle guard entirely
                # (default). A positive value (e.g. 180) caps the inter-chunk silence.
                # Non-streaming calls can't measure inactivity (single blocking
                # call) so they use a generous total wall-clock guard instead;
                # set LLM_REQUEST_TIMEOUT=0 to disable that guard entirely.
                _idle_raw = float(os.getenv("LLM_STREAM_IDLE_TIMEOUT", "0"))
                _idle_timeout = _idle_raw if _idle_raw > 0 else None  # None = no limit
                _total_timeout = float(os.getenv("LLM_REQUEST_TIMEOUT", "0"))
                _nonstream_timeout = _total_timeout if _total_timeout > 0 else None

                # Application-level retry budget for the robust non-streaming path.
                # Distinct from LLM_MAX_RETRIES (the SDK/httpx connection-level retry
                # applied inside AsyncOpenAI). LLM_REQUEST_MAX_RETRY re-issues the
                # WHOLE completion request when it returns timed-out / empty / errored
                # — the failure modes the SDK does NOT retry. Default 1 preserves the
                # previous "retry once" behaviour. Set 0 to disable, or higher for
                # flakier upstreams. A short exponential backoff is applied between tries.
                _max_retry = int(os.getenv("LLM_REQUEST_MAX_RETRY", "1"))
                if _max_retry < 0:
                    _max_retry = 0

                # One non-streaming completion. Returns (text, reason) where
                # reason is "" on success, else "timeout" / "empty" / "error: …".
                async def _nonstream_once(span=None, override_model=None):
                    _params = {**params}
                    if override_model:
                        _params["model"] = override_model
                    try:
                        # ── FALLBACK MODEL (learned from Claude Code --fallback-model) ──
                        # On 529/503 (overloaded), try fallback_models before giving up.
                        _fb_models = getattr(self.config, 'fallback_models', [])
                        if _fb_models:
                            from core.agent.fallback import try_with_fallback
                            async def _call(model, **kw):
                                _p = {**_params, "model": model}
                                _c = _effective_client.chat.completions.create(**_p)
                                if _nonstream_timeout is not None:
                                    return await asyncio.wait_for(_c, timeout=_nonstream_timeout)
                                return await _c
                            _resp = await try_with_fallback(
                                _call,
                                primary_model=_params["model"],
                                fallback_models=_fb_models,
                            )
                        else:
                            _coro = _effective_client.chat.completions.create(**_params)
                            if _nonstream_timeout is not None:
                                _resp = await asyncio.wait_for(_coro, timeout=_nonstream_timeout)
                            else:
                                _resp = await _coro
                        # ─────────────────────────────────────────────────────────────
                    except asyncio.TimeoutError:
                        return "", "timeout"
                    except Exception as _exc:
                        _exc_str = str(_exc)
                        _exc_name = type(_exc).__name__
                        logger.warning(
                            "LLM non-streaming call failed: %s: %s",
                            _exc_name, _exc,
                        )
                        return "", f"error: {_exc_name}: {_exc}"
                    _txt = _resp.choices[0].message.content or ""
                    _usage = getattr(_resp, "usage", None)
                    if span is not None and _usage:
                        try:
                            span.set_attribute("llm.input_tokens", _usage.prompt_tokens or 0)
                            span.set_attribute("llm.output_tokens", _usage.completion_tokens or 0)
                        except Exception:
                            pass
                    return _txt, ("" if _txt.strip() else "empty")

                # Robust non-streaming call with application-level retries.
                # Retries on timeout / empty / upstream-error up to _max_retry extra
                # attempts (total = _max_retry + 1) with exponential backoff capped at 8s.
                # Returns as soon as a non-empty response is obtained; the 404-fallback
                # inside _nonstream_once is attempted on every individual try.
                async def _nonstream_with_retries(span=None):
                    _text, _reason = "", ""
                    _attempts = _max_retry + 1
                    for _attempt in range(_attempts):
                        _text, _reason = await _nonstream_once(span)
                        if _text.strip():
                            if _attempt > 0:
                                logger.info(
                                    "LLM non-streaming recovered on attempt %d/%d (model=%s)",
                                    _attempt + 1, _attempts, effective_model,
                                )
                            return _text, ""
                        if _attempt < _max_retry:
                            _backoff = min(2 ** _attempt, 8)  # 1s → 2s → 4s → 8s …
                            logger.warning(
                                "LLM non-streaming attempt %d/%d failed (%s) — "
                                "retrying in %.0fs (model=%s)",
                                _attempt + 1, _attempts, _reason or "empty",
                                _backoff, effective_model,
                            )
                            await asyncio.sleep(_backoff)
                    return _text, _reason

                response_text = ""
                fail_reason = ""
                _live_streamed = False  # set True when delta tokens reach token_callback live
                _t_start = time.monotonic()

                async with _get_llm_sem():
                    if token_callback:
                        # STREAMING MODE — native async streaming, zero worker threads.
                        # Tokens are emitted to the UI live inside the chunk loop so
                        # the user sees incremental output instead of a frozen spinner.
                        # A tool-markup filter suppresses <tool_use>/<function_calls>/
                        # <invoke> blocks so raw tool XML never reaches the chat.
                        stream_params = {**params, "stream": True}
                        with llm_span_cm as llm_span:
                            async def _consume_stream():
                                nonlocal _live_streamed
                                _text = ""
                                _filter = _ToolMarkupStreamFilter()

                                def _emit(piece: str):
                                    nonlocal _live_streamed
                                    if not piece:
                                        return
                                    try:
                                        token_callback(piece)
                                        _live_streamed = True
                                    except Exception:
                                        pass

                                stream = await asyncio.wait_for(
                                    _effective_client.chat.completions.create(**stream_params),
                                    timeout=_idle_timeout,  # time-to-first-token guard
                                )
                                # Manual iteration so each chunk fetch has its own
                                # inactivity timeout. The timer resets on every chunk
                                # received (regardless of whether it carries visible
                                # content), so long-but-active streams never time out
                                # while a true stall is still bounded.
                                _aiter = stream.__aiter__()
                                while True:
                                    try:
                                        chunk = await asyncio.wait_for(
                                            _aiter.__anext__(), timeout=_idle_timeout
                                        )
                                    except StopAsyncIteration:
                                        break
                                    delta = (
                                        chunk.choices[0].delta.content
                                        if chunk.choices else None
                                    )
                                    if delta:
                                        _text += delta
                                        # Live-stream the filtered (tool-markup-free) text.
                                        _emit(_filter.feed(delta))
                                # Flush any safe text held back by the filter.
                                _emit(_filter.flush())
                                return _text

                            try:
                                response_text = await _consume_stream()
                                if not response_text.strip():
                                    fail_reason = "empty"
                            except asyncio.TimeoutError:
                                logger.warning(
                                    "LLM streaming call stalled — no data for %.0fs",
                                    _idle_timeout or 0,
                                )
                                response_text, fail_reason = "", "timeout"
                            except Exception as _sexc:
                                _sexc_str = str(_sexc)
                                _sexc_name = type(_sexc).__name__
                                logger.warning(
                                    "LLM streaming call failed: %s: %s",
                                    _sexc_name, _sexc,
                                )
                                response_text = ""
                                fail_reason = f"error: {_sexc_name}: {_sexc}"

                            if llm_span is not None:
                                llm_span.set_attribute("llm.response_chars", len(response_text))
                                llm_span.set_attribute(
                                    "llm.output_tokens", self._estimate_tokens(response_text)
                                )

                            # Empty stream → retry once via non-streaming (same model/client).
                            # This recovers from transient SSE failures without switching models.
                            if fail_reason == "empty" and not response_text.strip():
                                logger.warning(
                                    "Streaming response empty for model=%s — retrying once non-streaming",
                                    effective_model,
                                )
                                response_text, fail_reason = await _nonstream_with_retries(llm_span)
                    else:
                        # NON-STREAMING MODE: CLI / planning / background tasks.
                        with llm_span_cm as llm_span:
                            response_text, fail_reason = await _nonstream_with_retries(llm_span)

                if not response_text or fail_reason:
                    _elapsed = time.monotonic() - _t_start
                    if fail_reason == "timeout":
                        if token_callback:
                            _detail = (
                                f"the response stalled — no output for {_idle_timeout:.0f}s"
                                if _idle_timeout
                                else "the response stalled with no output"
                            )
                        else:
                            _detail = f"the request timed out after {_nonstream_timeout:.0f}s"
                    elif fail_reason == "empty" or not fail_reason:
                        _detail = "the model returned an empty response"
                    elif fail_reason.startswith("error:"):
                        _detail = f"an upstream error occurred ({fail_reason[7:].strip()})"
                    else:
                        _detail = "no content was returned"
                    logger.warning(
                        "[get_response] No usable response: reason=%s model=%s elapsed=%.1fs",
                        fail_reason or "empty", effective_model, _elapsed,
                    )
                    _warn = (
                        f"⚠️ No response from AI — {_detail} "
                        f"(model: {effective_model}, {_elapsed:.0f}s). Please try again."
                    )
                    _stream_out(_warn)
                    return _warn

                # Parse tool calls from response
                tool_calls = self._parse_tool_calls(response_text)

                if tool_calls:
                    # Add assistant's response with tool calls
                    conv.append({
                        "role": "assistant",
                        "content": response_text
                    })

                    # Execute all tool calls
                    tool_results = []
                    for tool_call in tool_calls:
                        tool_name = tool_call["tool_name"]
                        tool_args = tool_call["parameters"]

                        print(f"\033[92m  🔧 Executing: {tool_name}({', '.join(f'{k}={str(v)}' for k, v in tool_args.items()) if tool_args else ''})\033[0m")

                        # Route ALL tool calls (built-in and MCP) through effective_tools.execute_tool()
                        # so web_app.py's instrumented wrapper emits SSE events for every call,
                        # including MCP tools. execute_tool() now falls through to mcp_manager for
                        # tools not in tool_handlers.
                        if effective_tools:
                            tool_result = await effective_tools.execute_tool(tool_name, tool_args)
                        else:
                            tool_result = json.dumps({"error": "No tool manager available"})

                        # Print tool result in cyan
                        result_preview = str(tool_result)
                        if len(result_preview) > 500:
                            result_preview = result_preview[:500] + "... [truncated]"
                        print(f"\033[96m  📤 Result: {result_preview}\033[0m")

                        # --- Store tool result in vector memory ---
                        if not ephemeral and self.memory_available and self.vector_memory:
                            query_hint = str(list(tool_args.values())[0]) if tool_args else tool_name
                            await self.vector_memory.store_research(
                                tool_name=tool_name,
                                query=query_hint[:200],
                                result=str(tool_result)
                            )

                        tool_results.append(f"Tool: {tool_name}\nResult: {tool_result}")

                    # Notify instead of silently truncate — tell the AI the result is large
                    MAX_RESULT_CHARS = 80000  # ~26k tokens — warn if larger but don't silently cut off
                    notified_results = []
                    for tr in tool_results:
                        if len(tr) > MAX_RESULT_CHARS:
                            # Don't silently truncate — tell the AI the result is large so it can navigate it
                            preview = tr[:3000]
                            size_kb = len(tr) // 1024
                            notified_results.append(
                                f"[RESULT TOO LARGE: {size_kb}KB — only first 3KB shown below. "
                                f"Use execute_command with grep/head/tail/sed to search/navigate this content "
                                f"rather than reading the whole thing at once.]\n\n{preview}\n\n[...{size_kb - 3}KB more not shown]"
                            )
                        else:
                            notified_results.append(tr)
                    results_text = "\n\n".join(notified_results)
                    _steer_msgs = _drain_injected()
                    _steer_block = ""
                    if _steer_msgs:
                        _steer_block = (
                            "\n\nThe user sent new message(s) WHILE you were working. "
                            "Take them into account now (adjust course, answer them, or "
                            "continue the task as appropriate):\n"
                            + "\n".join(f"- {m}" for m in _steer_msgs)
                        )
                    conv.append({
                        "role": "user",
                        "content": f"Tool execution results:\n\n{results_text}{_steer_block}\n\nPlease provide your final response based on these results."
                    })

                    # Continue loop to let AI process tool results
                    continue
                else:
                    # No tool calls — final response.
                    # Compute the clean (tool-markup-free) text once; it is the
                    # canonical value we stream, save, learn from, and return so
                    # raw tool XML never reaches the chat, history, or memory.
                    # Strip tool-call markup then run full XML self-healing
                    _stripped = re.sub(
                        r'<tool[_-]use>.*?</(?:tool[_-](?:use|invoke|call)|use)>',
                        '', response_text, flags=re.DOTALL,
                    )
                    clean = _heal_response(_stripped)
                    # Empty-after-strip: do not fall back to raw text because it
                    # can contain tool markup or hidden reasoning.
                    if not clean:
                        clean = (
                            "⚠️ The model returned only a malformed tool call "
                            "and no readable text. Please try again."
                        )

                    # If we were in streaming mode and tokens were already emitted
                    # live (delta-by-delta, already filtered), do NOT re-emit them.
                    # Otherwise (non-streaming retry recovery) batch-emit here.
                    if not _live_streamed:
                        _stream_out(clean)

                    conv.append({"role": "assistant", "content": clean})

                    # A message arrived while the final answer was streaming: don't
                    # drop it — feed it back and keep going in the same turn.
                    _late_msgs = _drain_injected()
                    if _late_msgs:
                        _prior_final.append(clean)
                        _stream_out("\n\n")
                        conv.append({
                            "role": "user",
                            "content": "The user sent a follow-up message while you were answering:\n"
                                       + "\n".join(f"- {m}" for m in _late_msgs),
                        })
                        continue

                    final_text = "\n\n".join(_prior_final + [clean]) if _prior_final else clean
                    # Phase 2 / auto-memory: submit to durable worker queue
                    if ephemeral:
                        logger.info("[AutoMemory] ephemeral turn — skipping auto-memory submission")
                    elif self.memory_worker is None:
                        logger.warning(
                            "[AutoMemory] memory_worker is None — skipping"
                            " _auto_memory_extract for this turn (response path)"
                        )
                    elif self.memory_available:
                        self.memory_worker.submit(
                            user_input, final_text, get_session_id() or ""
                        )
                    return final_text

            # If we hit max iterations, inform user but don't fail
            logger.warning(f"Reached safety backstop of {MAX_TOOL_ITERATIONS} iterations — this should never happen in normal use.")
            _backstop = f"I've reached the iteration safety backstop ({MAX_TOOL_ITERATIONS} calls). This should never happen in normal use — please report this."
            _stream_out(_backstop)
            return _backstop

        except Exception as e:
            logger.error(f"Error: {e}")
            import traceback
            traceback.print_exc()
            if conv and conv[-1]["role"] == "user":
                conv.pop()
            raise  # Re-raise so web_app.py can surface it to the frontend

    # ── /btw side question ────────────────────────────────────────────────────
    async def side_question(self, question: str, context: List[Dict], model: Optional[str] = None,
                            progress_note: str = "") -> str:
        """Answer a quick aside using the current conversation as context.

        Runs independently of any in-flight ``get_response``: no tools, nothing is
        appended to the real conversation, and no memory is read or written.
        ``context`` is a list of {role, content} messages (without a system
        message); ``progress_note`` summarises what the main task is doing now.
        """
        if not self.client:
            raise RuntimeError("Agent has no LLM client")
        effective_model = self.config.resolve_model(model, role="chat")

        client = self.client
        from core.models import ProviderConfig as _PC
        _get_provider = getattr(self.config.models, "get_provider", None)
        _prov = _get_provider(effective_model) if callable(_get_provider) else None
        if isinstance(_prov, _PC) and _prov.resolved_base_url != getattr(self.config, "base_url", ""):
            from openai import AsyncOpenAI as _AsyncOpenAI
            client = _AsyncOpenAI(
                base_url=_prov.resolved_base_url,
                api_key=os.environ.get(_prov.api_key_env, "") or getattr(self.config, "api_key", ""),
                timeout=120,
                default_headers={"User-Agent": "BEACON/1.0"},
            )

        system = (
            "You are BEACON. The user asked a quick side question (/btw) while your main "
            "task is still running in the background. Answer it directly and concisely "
            "from the conversation so far. You have NO tools here and cannot change the "
            "main task; if the answer needs tools or isn't known, say so briefly. "
            "Do not restart or re-plan the main task."
        )
        if progress_note:
            system += "\n\nCurrent progress of the main task:\n" + progress_note

        msgs = [{"role": "system", "content": system}]
        for m in context[-30:]:
            c = m.get("content", "")
            if isinstance(c, str) and len(c) > 4000:
                c = c[:4000] + "\n…[truncated]"
            msgs.append({"role": m["role"], "content": c})
        msgs.append({"role": "user", "content": question})

        _info = self.config.models.get(effective_model)
        _fixed = getattr(_info, "fixed_temperature", None)
        resp = await asyncio.wait_for(
            client.chat.completions.create(
                model=effective_model,
                messages=msgs,
                temperature=_fixed if _fixed is not None else self.config.temperature,
                max_tokens=min(getattr(_info, "max_output", None) or 2048, 2048),
            ),
            timeout=120,
        )
        text = (resp.choices[0].message.content or "").strip()
        return _heal_response(text) or text or "(no answer)"
