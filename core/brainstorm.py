#!/usr/bin/env python3
"""
core/brainstorm.py — Multi-model Brainstorm Pipeline

Pipeline phases:
  1. GENERATE   — all selected models answer independently (parallel)
  2. CROSS-CHECK — every model critiques every other model's answer (N²-1)
  3. PROMOTE    — peer scores elect the best answer (pure peer weight, self-conf as tie-breaker only)
  4. STABILISE  — promoted model iteratively merges until Jaccard >= MIN_SIMILARITY_STABLE
                  or MAX_STABILISE_ROUNDS reached; guards against drift/regression

Review issues addressed:
  - #2  broken sync-client fallback removed (AsyncOpenAI only, clean path)
  - #3  scoring/critique phases use temperature=0 for deterministic results
  - #4  self-confidence is tie-breaker only (0.01 weight), peer score is sole primary
  - #5  global wall-clock budget (wall_budget secs) aborts the run
  - #6  stabilise guard: merged answer must not regress below 50% of baseline Jaccard
  - magic constants centralised in BrainstormConfig
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from web.logging_setup import logger
except ImportError:
    import logging
    logger = logging.getLogger(__name__)


# ── Configuration (all magic constants live here) ────────────────────────────

@dataclass
class BrainstormConfig:
    # Phase timeouts (seconds)
    generate_timeout: float = 180.0
    crosscheck_timeout: float = 120.0
    merge_timeout: float = 120.0
    wall_budget: float = 600.0          # #5: total run cap; 0 = unlimited

    # Stabilisation
    max_stabilise_rounds: int = 5
    min_similarity_stable: float = 0.85

    # Scoring weights — #4: self-conf is NOT a primary weight
    peer_weight: float = 1.0
    self_conf_tiebreak: float = 0.01    # tiny nudge for exact-tie breaking only

    # Prompt truncation (chars)
    answer_truncate: int = 600
    critique_truncate: int = 400
    merge_truncate: int = 500

    # Temperature
    generation_temperature: Optional[float] = None   # inherits config.temperature
    scoring_temperature: float = 0.0                 # #3: deterministic scoring

    # Concurrency cap
    max_concurrent_models: int = 6


# Module-level default (shared across all requests unless overridden)
BRAINSTORM_CFG = BrainstormConfig()


# ── SSE event builder ─────────────────────────────────────────────────────────

def _ev(type_: str, **kw) -> Dict[str, Any]:
    return {"type": type_, **kw}


# ── Similarity metric ─────────────────────────────────────────────────────────

def _jaccard(a: str, b: str) -> float:
    """Token-level Jaccard word-overlap similarity."""
    ta = set(re.findall(r"\w+", a.lower()))
    tb = set(re.findall(r"\w+", b.lower()))
    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


# ── Score band helper (extracted — no more copy-paste in UI or backend) ───────

def _score_band(pct: float) -> str:
    if pct >= 70:
        return "high"
    if pct >= 40:
        return "mid"
    return "low"


# ── Per-model provider-aware client factory ───────────────────────────────────

def _make_client(base_client, provider, config):
    """
    Return an AsyncOpenAI client scoped to the model's provider.
    Reuses the shared base_client when the provider endpoint matches
    to avoid unnecessary connection churn.
    """
    from openai import AsyncOpenAI as _AsyncOpenAI

    if provider is None:
        return base_client

    target_url = provider.resolved_base_url
    target_key = provider.api_key or config.api_key

    if target_url == config.base_url and target_key == config.api_key:
        return base_client

    return _AsyncOpenAI(
        api_key=target_key,
        base_url=target_url,
        timeout=None,
        max_retries=1,
    )


# ── Deadline guard ────────────────────────────────────────────────────────────

def _check_deadline(deadline: float):
    """Raise TimeoutError if the wall-clock budget has been exhausted. (#5)"""
    if time.monotonic() > deadline:
        raise TimeoutError("Brainstorm wall-clock budget exceeded.")


# ── JSON score parser ─────────────────────────────────────────────────────────

def _parse_score(raw: str) -> Dict[str, Any]:
    """Extract {score, critique} from a model's JSON critique reply."""
    try:
        text = re.sub(r"```(?:json)?|```", "", raw).strip()
        return json.loads(text)
    except Exception:
        m = re.search(r"\b(\d{1,3})\b", raw)
        score = int(m.group(1)) if m else 50
        score = max(0, min(100, score))
        return {"score": score, "critique": raw[:200]}


# ── Low-level LLM call (AsyncOpenAI only — sync fallback removed #2) ─────────

async def _llm_call(
    client,
    model_id: str,
    messages: List[Dict],
    temperature: float,
    max_tokens: int,
    timeout: float,
    model_info=None,
) -> str:
    params: Dict[str, Any] = {
        "model": model_id,
        "messages": messages,
        "max_tokens": max_tokens,
    }

    use_max_completion = getattr(model_info, "use_max_completion_tokens", False)
    no_temp = getattr(model_info, "no_temperature", False)

    if use_max_completion:
        params.pop("max_tokens", None)
        params["max_completion_tokens"] = max_tokens
    if not no_temp:
        params["temperature"] = temperature

    try:
        resp = await asyncio.wait_for(
            client.chat.completions.create(**params),
            timeout=timeout,
        )
        return (resp.choices[0].message.content or "").strip()
    except asyncio.TimeoutError:
        raise TimeoutError(f"Model {model_id} timed out after {timeout}s")


# ── Phase 1: Generate ─────────────────────────────────────────────────────────

async def _phase_generate(
    question: str,
    model_ids: List[str],
    client,
    config,
    bs_cfg: BrainstormConfig,
    emit: Callable,
    deadline: float,
) -> Dict[str, str]:
    """Ask every model the question in parallel. Returns {model_id: answer}."""
    sem = asyncio.Semaphore(bs_cfg.max_concurrent_models)

    async def _one(mid: str) -> Tuple[str, str]:
        async with sem:
            _check_deadline(deadline)
            model_info = config.models.get(mid)
            provider = config.models.get_provider(mid)
            _client = _make_client(client, provider, config)
            temp = (
                bs_cfg.generation_temperature
                if bs_cfg.generation_temperature is not None
                else config.temperature
            )
            try:
                answer = await _llm_call(
                    _client, mid,
                    [{"role": "user", "content": question}],
                    temperature=temp,
                    max_tokens=min(config.max_tokens, 2048),
                    timeout=bs_cfg.generate_timeout,
                    model_info=model_info,
                )
                emit(_ev("bs_generated", model=mid, answer=answer))
                return mid, answer
            except Exception as e:
                err = str(e)[:200]
                logger.warning("brainstorm generate failed [%s]: %s", mid, err)
                emit(_ev("bs_generated", model=mid, answer="", error=err))
                return mid, ""

    results = await asyncio.gather(*[asyncio.create_task(_one(m)) for m in model_ids])
    return {mid: ans for mid, ans in results if ans}


# ── Phase 2: Cross-check ─────────────────────────────────────────────────────

async def _phase_crosscheck(
    question: str,
    answers: Dict[str, str],
    client,
    config,
    bs_cfg: BrainstormConfig,
    emit: Callable,
    deadline: float,
) -> Dict[str, Dict[str, float]]:
    """
    Each model critiques every other model's answer.
    Uses temperature=0 for deterministic, comparable scores. (#3)
    Returns scores[reviewer][reviewee] = 0-100.
    """
    model_ids = list(answers.keys())
    if len(model_ids) < 2:
        mid = model_ids[0]
        return {mid: {mid: 100.0}} if model_ids else {}

    sem = asyncio.Semaphore(bs_cfg.max_concurrent_models)
    scores: Dict[str, Dict[str, float]] = {m: {} for m in model_ids}

    async def _critique(reviewer: str, reviewee: str):
        async with sem:
            _check_deadline(deadline)
            ans_snippet = answers[reviewee][: bs_cfg.answer_truncate]
            prompt = (
                f"Question: {question}\n\n"
                f"Answer to evaluate:\n{ans_snippet}\n\n"
                "Rate this answer 0-100 on: accuracy, completeness, clarity.\n"
                'Reply with ONLY a JSON object: {"score": <integer 0-100>, "critique": "<one sentence>"}'
            )
            model_info = config.models.get(reviewer)
            provider = config.models.get_provider(reviewer)
            _client = _make_client(client, provider, config)
            try:
                raw = await _llm_call(
                    _client, reviewer,
                    [{"role": "user", "content": prompt}],
                    temperature=bs_cfg.scoring_temperature,  # #3
                    max_tokens=200,
                    timeout=bs_cfg.crosscheck_timeout,
                    model_info=model_info,
                )
                parsed = _parse_score(raw)
                score_val = float(max(0, min(100, parsed.get("score", 50))))
                critique_text = str(parsed.get("critique", ""))[:bs_cfg.critique_truncate]
                scores[reviewer][reviewee] = score_val
                emit(_ev(
                    "bs_crosscheck",
                    reviewer=reviewer,
                    reviewee=reviewee,
                    score=score_val,
                    critique=critique_text,
                ))
            except Exception as e:
                logger.warning("crosscheck failed [%s->%s]: %s", reviewer, reviewee, e)
                scores[reviewer][reviewee] = 50.0

    pairs = [
        (r, e)
        for r in model_ids
        for e in model_ids
        if r != e
    ]
    await asyncio.gather(*[asyncio.create_task(_critique(r, e)) for r, e in pairs])
    return scores


# ── Phase 3: Promote ─────────────────────────────────────────────────────────

def _phase_promote(
    answers: Dict[str, str],
    scores: Dict[str, Dict[str, float]],
    bs_cfg: BrainstormConfig,
    emit: Callable,
) -> str:
    """
    Elect the best model by pure peer score. (#4)
    self_conf_tiebreak (0.01) only breaks exact ties — not a primary weight.
    """
    model_ids = list(answers.keys())
    model_scores: Dict[str, float] = {}

    for mid in model_ids:
        peer_scores = [
            scores[reviewer][mid]
            for reviewer in scores
            if reviewer != mid and mid in scores[reviewer]
        ]
        peer_avg = sum(peer_scores) / len(peer_scores) if peer_scores else 50.0

        # Self-confidence proxy: average score this model gave to others
        self_given = [
            scores[mid][other]
            for other in scores.get(mid, {})
            if other != mid
        ]
        self_conf = sum(self_given) / len(self_given) if self_given else 50.0

        # #4: peer_weight=1.0, self_conf_tiebreak=0.01
        model_scores[mid] = bs_cfg.peer_weight * peer_avg + bs_cfg.self_conf_tiebreak * self_conf

    promoted = max(model_scores, key=lambda m: model_scores[m])

    score_details = {
        mid: {
            "score": round(model_scores[mid], 1),
            "band": _score_band(model_scores[mid]),
        }
        for mid in model_ids
    }
    emit(_ev("bs_promoted", winner=promoted, scores=score_details))
    return promoted


# ── Phase 4: Stabilise ────────────────────────────────────────────────────────

async def _phase_stabilise(
    question: str,
    answers: Dict[str, str],
    scores: Dict[str, Dict[str, float]],
    promoted: str,
    client,
    config,
    bs_cfg: BrainstormConfig,
    emit: Callable,
    deadline: float,
) -> str:
    """
    Promoted model iteratively merges all answers until Jaccard >= threshold.
    Drift guard (#6): reject a merge if it drops below 50% of baseline similarity.
    """
    model_ids = list(answers.keys())
    current = answers[promoted]
    baseline_sim = 1.0

    for round_num in range(1, bs_cfg.max_stabilise_rounds + 1):
        _check_deadline(deadline)

        peer_summaries: List[str] = []
        for mid in model_ids:
            peer_sc = [
                scores[r][mid]
                for r in scores
                if r != mid and mid in scores[r]
            ]
            peer_avg = sum(peer_sc) / len(peer_sc) if peer_sc else 50.0
            snippet = answers[mid][: bs_cfg.merge_truncate]
            peer_summaries.append(
                f"[Model: {mid} | Peer score: {peer_avg:.0f}/100]\n{snippet}"
            )

        context = "\n\n---\n\n".join(peer_summaries)
        current_snippet = current[: bs_cfg.answer_truncate]

        prompt = (
            f"Question: {question}\n\n"
            f"Current best answer:\n{current_snippet}\n\n"
            f"Other models' answers with peer scores:\n{context}\n\n"
            "Synthesise the single best answer by combining the strongest points "
            "from all answers above. Be concise and complete. "
            "Output ONLY the improved answer — no preamble, no commentary."
        )

        model_info = config.models.get(promoted)
        provider = config.models.get_provider(promoted)
        _client = _make_client(client, provider, config)

        try:
            merged = await _llm_call(
                _client, promoted,
                [{"role": "user", "content": prompt}],
                temperature=(bs_cfg.generation_temperature if bs_cfg.generation_temperature is not None else config.temperature),
                max_tokens=min(config.max_tokens, 2048),
                timeout=bs_cfg.merge_timeout,
                model_info=model_info,
            )
        except Exception as e:
            logger.warning("stabilise merge failed round %d: %s", round_num, e)
            break

        sim = _jaccard(current, merged)

        # #6: Drift guard — reject if similarity drops sharply vs baseline
        if round_num > 1 and sim < baseline_sim * 0.5:
            logger.info(
                "brainstorm: rejecting merge round %d (sim=%.3f < guard=%.3f)",
                round_num, sim, baseline_sim * 0.5,
            )
            emit(_ev("bs_stabilise", round=round_num, similarity=round(sim, 3),
                     stable=False, rejected=True))
            break

        current = merged
        baseline_sim = max(baseline_sim, sim)

        stable = sim >= bs_cfg.min_similarity_stable
        emit(_ev("bs_stabilise", round=round_num, similarity=round(sim, 3), stable=stable))

        if stable:
            break

    return current


# ── Main pipeline entry point ─────────────────────────────────────────────────

async def run_brainstorm(
    question: str,
    model_ids: List[str],
    client,
    config,
    emit: Callable[[Dict], None],
    bs_cfg: BrainstormConfig = BRAINSTORM_CFG,
) -> str:
    """
    Execute the full brainstorm pipeline. `emit` is called synchronously
    with each SSE event dict. Returns the final synthesised answer.
    """
    t_start = time.monotonic()
    deadline = (t_start + bs_cfg.wall_budget) if bs_cfg.wall_budget > 0 else float("inf")

    emit(_ev("bs_start", models=model_ids, question=question))

    # Phase 1
    emit(_ev("bs_phase", phase="generate"))
    try:
        answers = await _phase_generate(question, model_ids, client, config, bs_cfg, emit, deadline)
    except TimeoutError as e:
        emit(_ev("bs_error", message=str(e)))
        return ""

    if not answers:
        emit(_ev("bs_error", message="All models failed to generate an answer."))
        return ""

    # Single-model fast-path
    if len(answers) == 1:
        only_model, only_answer = next(iter(answers.items()))
        emit(_ev("bs_promoted", winner=only_model,
                 scores={only_model: {"score": 100.0, "band": "high"}}))
        emit(_ev("bs_done", answer=only_answer, winner=only_model,
                 elapsed=round(time.monotonic() - t_start, 1)))
        return only_answer

    # Phase 2
    emit(_ev("bs_phase", phase="crosscheck"))
    try:
        scores = await _phase_crosscheck(question, answers, client, config, bs_cfg, emit, deadline)
    except TimeoutError as e:
        emit(_ev("bs_error", message=str(e)))
        return ""

    # Phase 3
    emit(_ev("bs_phase", phase="promote"))
    promoted = _phase_promote(answers, scores, bs_cfg, emit)

    # Phase 4
    emit(_ev("bs_phase", phase="stabilise"))
    try:
        final_answer = await _phase_stabilise(
            question, answers, scores, promoted,
            client, config, bs_cfg, emit, deadline,
        )
    except TimeoutError as e:
        # Return the promoted answer as fallback if stabilise hits budget
        logger.warning("brainstorm stabilise budget exceeded: %s", e)
        final_answer = answers[promoted]
        emit(_ev("bs_stabilise", round=0, similarity=1.0, stable=True, rejected=False))

    elapsed = round(time.monotonic() - t_start, 1)
    emit(_ev("bs_done", answer=final_answer, winner=promoted, elapsed=elapsed))
    return final_answer