#!/usr/bin/env python3
"""
core/brainstorm.py — Multi-model Brainstorm Pipeline

Pipeline phases:
  1. GENERATE   — all selected models answer independently (parallel), with chat context
  2. CROSS-CHECK — every model critiques every other model's answer (N²-1)
  3. PROMOTE    — peer scores elect the best answer
  4. STABILISE  — promoted model iteratively merges until Jaccard >= MIN_SIMILARITY_STABLE

run_brainstorm() is now an ASYNC GENERATOR that yields event dicts directly.
No callbacks, no queues, no tasks — just yield.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

try:
    from web.logging_setup import logger
except ImportError:
    import logging
    logger = logging.getLogger(__name__)


# ── Configuration ─────────────────────────────────────────────────────────────

@dataclass
class BrainstormConfig:
    generate_timeout:    float = 180.0
    crosscheck_timeout:  float = 120.0
    merge_timeout:       float = 120.0
    wall_budget:         float = 600.0
    max_stabilise_rounds: int  = 5
    min_similarity_stable: float = 0.85
    peer_weight:         float = 1.0
    self_conf_tiebreak:  float = 0.01
    answer_truncate:     int   = 600
    critique_truncate:   int   = 400
    merge_truncate:      int   = 500
    generation_temperature: Optional[float] = None
    scoring_temperature: float = 0.0
    max_concurrent_models: int = 6
    max_context_messages: int  = 20


BRAINSTORM_CFG = BrainstormConfig()


# ── Helpers ───────────────────────────────────────────────────────────────────

def _ev(type_: str, **kw) -> Dict[str, Any]:
    return {"type": type_, **kw}

def _jaccard(a: str, b: str) -> float:
    ta = set(re.findall(r"\w+", a.lower()))
    tb = set(re.findall(r"\w+", b.lower()))
    if not ta and not tb: return 1.0
    if not ta or  not tb: return 0.0
    return len(ta & tb) / len(ta | tb)

def _score_band(pct: float) -> str:
    if pct >= 70: return "high"
    if pct >= 40: return "mid"
    return "low"

def _make_client(base_client, provider, config):
    from openai import AsyncOpenAI as _AO
    if provider is None:
        return base_client
    url = provider.resolved_base_url
    key = provider.api_key or config.api_key
    if url == config.base_url and key == config.api_key:
        return base_client
    return _AO(api_key=key, base_url=url, timeout=None, max_retries=1)

def _check_deadline(deadline: float):
    if time.monotonic() > deadline:
        raise TimeoutError("Brainstorm wall-clock budget exceeded.")

def _parse_score(raw: str) -> Dict[str, Any]:
    try:
        text = re.sub(r"```(?:json)?|```", "", raw).strip()
        return json.loads(text)
    except Exception:
        m = re.search(r"\b(\d{1,3})\b", raw)
        score = int(m.group(1)) if m else 50
        return {"score": max(0, min(100, score)), "critique": raw[:200]}

def _build_messages(question: str, context: List[Dict], max_context: int) -> List[Dict]:
    history = context[-max_context:] if context else []
    clean = [
        {"role": m["role"], "content": m["content"]}
        for m in history
        if m.get("role") in ("user", "assistant") and m.get("content")
    ]
    return clean + [{"role": "user", "content": question}]


# ── Low-level LLM call ────────────────────────────────────────────────────────

async def _llm_call(client, model_id, messages, temperature, max_tokens, timeout, model_info=None) -> str:
    params: Dict[str, Any] = {"model": model_id, "messages": messages, "max_tokens": max_tokens}
    use_max = getattr(model_info, "use_max_completion_tokens", False)
    no_temp = getattr(model_info, "no_temperature", False)
    is_ext  = getattr(model_info, "extended_thinking", False)
    if is_ext:
        params["max_tokens"] = max(max_tokens, 4096)
        params["temperature"] = 1
    else:
        if use_max:
            params.pop("max_tokens", None)
            params["max_completion_tokens"] = max_tokens
        if not no_temp:
            params["temperature"] = temperature
    try:
        resp = await asyncio.wait_for(client.chat.completions.create(**params), timeout=timeout)
        return (resp.choices[0].message.content or "").strip()
    except asyncio.TimeoutError:
        raise TimeoutError(f"Model {model_id} timed out after {timeout}s")
    except Exception as e:
        err = str(e)
        if "budget_tokens" in err or "thinking" in err:
            retry = {k: v for k, v in params.items() if k != "thinking"}
            retry["max_tokens"] = 4096
            retry.pop("max_completion_tokens", None)
            try:
                resp2 = await asyncio.wait_for(client.chat.completions.create(**retry), timeout=timeout)
                return (resp2.choices[0].message.content or "").strip()
            except Exception as e2:
                raise RuntimeError(f"{model_id} failed (retry): {e2}") from e2
        raise


# ── Streaming LLM call — returns (answer, token_list) ────────────────────────

async def _llm_stream_collect(client, model_id, messages, temperature, max_tokens, timeout, model_info=None):
    """
    Streams from the model and yields tokens one by one.
    This is a real async generator so callers can yield tokens upstream.
    """
    is_ext  = getattr(model_info, "extended_thinking", False)
    use_max = getattr(model_info, "use_max_completion_tokens", False)
    no_temp = getattr(model_info, "no_temperature", False)

    if is_ext:
        # Extended thinking: batch call then simulate streaming
        full = await _llm_call(client, model_id, messages, temperature, max_tokens, timeout, model_info)
        for i in range(0, len(full), 30):
            yield full[i:i+30]
            await asyncio.sleep(0)
        return

    params: Dict[str, Any] = {
        "model": model_id, "messages": messages,
        "max_tokens": max_tokens, "stream": True,
    }
    if use_max:
        params.pop("max_tokens", None)
        params["max_completion_tokens"] = max_tokens
    if not no_temp:
        params["temperature"] = temperature

    try:
        stream = await asyncio.wait_for(client.chat.completions.create(**params), timeout=timeout)
        async for chunk in stream:
            delta = chunk.choices[0].delta.content if chunk.choices else None
            if delta:
                yield delta
    except Exception as e:
        err = str(e)
        if "budget_tokens" in err or "thinking" in err or "stream" in err.lower():
            logger.warning("_llm_stream_collect [%s]: falling back to batch", model_id)
            full = await _llm_call(client, model_id, messages, temperature, max_tokens, timeout, model_info)
            for i in range(0, len(full), 30):
                yield full[i:i+30]
                await asyncio.sleep(0)
        else:
            raise


# ── Phase 1: Generate (async generator) ──────────────────────────────────────

async def _phase_generate(
    question: str,
    context: List[Dict],
    model_ids: List[str],
    client, config,
    bs_cfg: BrainstormConfig,
    deadline: float,
) -> AsyncIterator:
    """
    Runs all models in parallel. Yields events as they arrive using an asyncio.Queue
    internally (within this function only — no cross-boundary queue issues).
    Returns final answers dict via the queue sentinel.
    """
    messages = _build_messages(question, context, bs_cfg.max_context_messages)
    sem      = asyncio.Semaphore(bs_cfg.max_concurrent_models)
    queue: asyncio.Queue = asyncio.Queue()
    answers: Dict[str, str] = {}

    async def _one(mid: str):
        async with sem:
            _check_deadline(deadline)
            model_info = config.models.get(mid)
            provider   = config.models.get_provider(mid)
            _client    = _make_client(client, provider, config)
            temp = (
                bs_cfg.generation_temperature
                if bs_cfg.generation_temperature is not None
                else config.temperature
            )
            await queue.put(_ev("bs_generating", model_id=mid))
            try:
                tokens = []
                async for tok in _llm_stream_collect(
                    _client, mid, messages, temp,
                    min(config.max_tokens, 2048),
                    bs_cfg.generate_timeout, model_info
                ):
                    tokens.append(tok)
                    await queue.put(_ev("bs_token", model_id=mid, token=tok))
                answer = "".join(tokens)
                answers[mid] = answer
                await queue.put(_ev("bs_generated", model_id=mid, answer=answer))
            except Exception as e:
                err = str(e)[:200]
                logger.warning("brainstorm generate failed [%s]: %s", mid, err)
                await queue.put(_ev("bs_generated", model_id=mid, answer="", error=err))

    # Launch all tasks
    tasks = [asyncio.create_task(_one(m)) for m in model_ids]

    # Drain queue as tasks produce events, finish when all tasks done
    pending = len(tasks)
    done_tasks = set()

    async def _wait_all():
        await asyncio.gather(*tasks, return_exceptions=True)
        await queue.put(None)  # sentinel

    watcher = asyncio.create_task(_wait_all())

    while True:
        event = await queue.get()
        if event is None:
            break
        yield event

    await watcher
    # Store answers on queue for caller — use a special event
    yield _ev("_answers", answers=answers)


# ── Phase 2: Cross-check ─────────────────────────────────────────────────────

async def _phase_crosscheck(
    question: str,
    answers: Dict[str, str],
    client, config,
    bs_cfg: BrainstormConfig,
    deadline: float,
) -> AsyncIterator:
    model_ids = list(answers.keys())
    if len(model_ids) < 2:
        mid = model_ids[0] if model_ids else ""
        scores = {mid: {mid: 100.0}} if mid else {}
        yield _ev("_scores", scores=scores)
        return

    sem    = asyncio.Semaphore(bs_cfg.max_concurrent_models)
    queue: asyncio.Queue = asyncio.Queue()
    scores: Dict[str, Dict[str, float]] = {m: {} for m in model_ids}

    async def _critique(reviewer: str, reviewee: str):
        async with sem:
            _check_deadline(deadline)
            snippet = answers[reviewee][:bs_cfg.answer_truncate]
            prompt  = (
                f"Question: {question}\n\nAnswer to evaluate:\n{snippet}\n\n"
                "Rate this answer 0-100 on accuracy, completeness, clarity.\n"
                'Reply ONLY with JSON: {"score": <0-100>, "critique": "<one sentence>"}'
            )
            model_info = config.models.get(reviewer)
            provider   = config.models.get_provider(reviewer)
            _client    = _make_client(client, provider, config)
            try:
                raw = await _llm_call(
                    _client, reviewer,
                    [{"role": "user", "content": prompt}],
                    temperature=bs_cfg.scoring_temperature,
                    max_tokens=300,
                    timeout=bs_cfg.crosscheck_timeout,
                    model_info=model_info,
                )
                parsed    = _parse_score(raw)
                score_val = float(max(0, min(100, parsed.get("score", 50))))
                critique  = str(parsed.get("critique", ""))[:bs_cfg.critique_truncate]
                scores[reviewer][reviewee] = score_val
                await queue.put(_ev(
                    "bs_crosscheck",
                    reviewer=reviewer, reviewee=reviewee,
                    score=score_val, band=_score_band(score_val),
                    critique=critique,
                ))
            except Exception as e:
                logger.warning("crosscheck failed [%s->%s]: %s", reviewer, reviewee, e)
                scores[reviewer][reviewee] = 50.0

    pairs = [(r, e) for r in model_ids for e in model_ids if r != e]

    async def _wait_all():
        await asyncio.gather(*[asyncio.create_task(_critique(r, e)) for r, e in pairs], return_exceptions=True)
        await queue.put(None)

    watcher = asyncio.create_task(_wait_all())
    while True:
        event = await queue.get()
        if event is None:
            break
        yield event
    await watcher
    yield _ev("_scores", scores=scores)


# ── Phase 3: Promote ─────────────────────────────────────────────────────────

def _promote(answers, scores, bs_cfg):
    model_ids = list(answers.keys())
    model_scores = {}
    for mid in model_ids:
        peer = [scores[r][mid] for r in scores if r != mid and mid in scores[r]]
        peer_avg = sum(peer) / len(peer) if peer else 50.0
        self_sc  = [scores[mid][o] for o in scores.get(mid, {}) if o != mid]
        self_avg = sum(self_sc) / len(self_sc) if self_sc else 50.0
        model_scores[mid] = bs_cfg.peer_weight * peer_avg + bs_cfg.self_conf_tiebreak * self_avg
    promoted = max(model_scores, key=lambda m: model_scores[m])
    score_details = {
        mid: {"score": round(model_scores[mid], 1), "band": _score_band(model_scores[mid])}
        for mid in model_ids
    }
    return promoted, score_details


# ── Phase 4: Stabilise ────────────────────────────────────────────────────────

async def _phase_stabilise(
    question: str,
    answers: Dict[str, str],
    scores: Dict[str, Dict[str, float]],
    promoted: str,
    client, config,
    bs_cfg: BrainstormConfig,
    deadline: float,
) -> AsyncIterator:
    model_ids    = list(answers.keys())
    current      = answers[promoted]
    baseline_sim = 1.0

    for round_num in range(1, bs_cfg.max_stabilise_rounds + 1):
        _check_deadline(deadline)
        summaries = []
        for mid in model_ids:
            peer_sc  = [scores[r][mid] for r in scores if r != mid and mid in scores[r]]
            peer_avg = sum(peer_sc) / len(peer_sc) if peer_sc else 50.0
            summaries.append(f"[{mid} | score {peer_avg:.0f}/100]\n{answers[mid][:bs_cfg.merge_truncate]}")

        prompt = (
            f"Question: {question}\n\n"
            f"Current best answer:\n{current[:bs_cfg.answer_truncate]}\n\n"
            f"Other models' answers:\n" + "\n\n---\n\n".join(summaries) + "\n\n"
            "Synthesise the single best answer combining the strongest points. "
            "Be concise and complete. Output ONLY the improved answer."
        )
        model_info = config.models.get(promoted)
        provider   = config.models.get_provider(promoted)
        _client    = _make_client(client, provider, config)
        try:
            merged = await _llm_call(
                _client, promoted,
                [{"role": "user", "content": prompt}],
                temperature=(
                    bs_cfg.generation_temperature
                    if bs_cfg.generation_temperature is not None
                    else config.temperature
                ),
                max_tokens=min(config.max_tokens, 2048),
                timeout=bs_cfg.merge_timeout,
                model_info=model_info,
            )
        except Exception as e:
            logger.warning("stabilise merge failed round %d: %s", round_num, e)
            break

        sim    = _jaccard(current, merged)
        stable = sim >= bs_cfg.min_similarity_stable

        if round_num > 1 and sim < baseline_sim * 0.5:
            logger.info("brainstorm: rejecting merge round %d (drift)", round_num)
            yield _ev("bs_stabilise", round=round_num, similarity=round(sim, 3),
                      stable=False, rejected=True, winner=promoted)
            break

        current      = merged
        baseline_sim = max(baseline_sim, sim)
        yield _ev("bs_stabilise", round=round_num, similarity=round(sim, 3),
                  stable=stable, winner=promoted)
        if stable:
            break

    yield _ev("_final", answer=current)


# ── Main pipeline — ASYNC GENERATOR ──────────────────────────────────────────

async def run_brainstorm(
    question:   str,
    model_ids:  List[str],
    client,
    config,
    context:    List[Dict] = None,
    bs_cfg:     BrainstormConfig = BRAINSTORM_CFG,
) -> AsyncIterator[Dict]:
    """
    Async generator — yields SSE event dicts as they are produced.
    Router simply does:  async for evt in run_brainstorm(...): yield json.dumps(evt)
    No callbacks, no queues, no tasks at the boundary.
    """
    context  = context or []
    t_start  = time.monotonic()
    deadline = t_start + bs_cfg.wall_budget if bs_cfg.wall_budget > 0 else float("inf")

    yield _ev("bs_start", models=model_ids, question=question)

    # ── Phase 1: Generate ──────────────────────────────────────────────────
    yield _ev("bs_phase", phase="generate")
    answers: Dict[str, str] = {}
    try:
        async for evt in _phase_generate(question, context, model_ids, client, config, bs_cfg, deadline):
            if evt.get("type") == "_answers":
                answers = evt["answers"]
            else:
                yield evt
    except TimeoutError as e:
        yield _ev("bs_error", message=str(e))
        return

    if not answers:
        yield _ev("bs_error", message="All models failed to generate an answer.")
        return

    # Single-model fast path
    if len(answers) == 1:
        only_model, only_answer = next(iter(answers.items()))
        yield _ev("bs_promoted", winner=only_model,
                  scores={only_model: {"score": 100.0, "band": "high"}})
        yield _ev("bs_done",
                  answer=only_answer, winner=only_model,
                  all_answers=answers,
                  elapsed=round(time.monotonic() - t_start, 1))
        return

    # ── Phase 2: Cross-check ───────────────────────────────────────────────
    yield _ev("bs_phase", phase="crosscheck")
    scores: Dict[str, Dict[str, float]] = {}
    try:
        async for evt in _phase_crosscheck(question, answers, client, config, bs_cfg, deadline):
            if evt.get("type") == "_scores":
                scores = evt["scores"]
            else:
                yield evt
    except TimeoutError as e:
        yield _ev("bs_error", message=str(e))
        return

    # ── Phase 3: Promote ───────────────────────────────────────────────────
    yield _ev("bs_phase", phase="promote")
    promoted, score_details = _promote(answers, scores, bs_cfg)
    yield _ev("bs_promoted", winner=promoted, scores=score_details)

    # ── Phase 4: Stabilise ─────────────────────────────────────────────────
    yield _ev("bs_phase", phase="stabilise")
    final_answer = answers[promoted]
    try:
        async for evt in _phase_stabilise(
            question, answers, scores, promoted,
            client, config, bs_cfg, deadline,
        ):
            if evt.get("type") == "_final":
                final_answer = evt["answer"]
            else:
                yield evt
    except TimeoutError:
        logger.warning("brainstorm: stabilise budget exceeded")

    yield _ev("bs_done",
              answer=final_answer,
              winner=promoted,
              all_answers=answers,
              elapsed=round(time.monotonic() - t_start, 1))