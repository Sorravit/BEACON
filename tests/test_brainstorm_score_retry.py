"""
tests/test_brainstorm_score_retry.py

Tests for:
  - _parse_score()        — JSON / XML / regex recovery paths
  - _score_is_degraded()  — retry-trigger logic
  - _llm_call_scored()    — corrective retry integration
"""
from __future__ import annotations

import asyncio
import json
import pytest
from unittest.mock import AsyncMock, patch

from core.brainstorm import _parse_score, _score_is_degraded, _llm_call_scored


# ─────────────────────────────────────────────────────────────────────────────
# _parse_score — JSON path
# ─────────────────────────────────────────────────────────────────────────────

class TestParseScoreJson:
    def test_clean_json(self):
        raw = '{"score": 85, "critique": "Clear and accurate answer."}'
        r = _parse_score(raw)
        assert r["score"] == 85
        assert r["critique"] == "Clear and accurate answer."
        assert r["_source"] == "json"

    def test_json_with_markdown_fence(self):
        raw = '```json\n{"score": 70, "critique": "Good but verbose."}\n```'
        r = _parse_score(raw)
        assert r["score"] == 70
        assert r["_source"] == "json"

    def test_json_score_clamp_high(self):
        raw = '{"score": 150, "critique": "Perfect"}'
        r = _parse_score(raw)
        assert r["score"] == 100

    def test_json_score_clamp_low(self):
        raw = '{"score": -10, "critique": "Terrible"}'
        r = _parse_score(raw)
        assert r["score"] == 0

    def test_json_missing_critique_defaults_empty(self):
        raw = '{"score": 60}'
        r = _parse_score(raw)
        assert r["score"] == 60
        assert r["critique"] == ""
        assert r["_source"] == "json"

    def test_json_missing_score_defaults_50(self):
        raw = '{"critique": "No score field"}'
        r = _parse_score(raw)
        assert r["score"] == 50
        assert r["_source"] == "json"

    def test_json_score_as_string(self):
        raw = '{"score": "75", "critique": "decent"}'
        r = _parse_score(raw)
        assert r["score"] == 75

    def test_critique_truncated_at_400(self):
        long = "x" * 500
        raw = json.dumps({"score": 50, "critique": long})
        r = _parse_score(raw)
        assert len(r["critique"]) == 400


# ─────────────────────────────────────────────────────────────────────────────
# _parse_score — XML path
# ─────────────────────────────────────────────────────────────────────────────

class TestParseScoreXml:
    def test_xml_score_and_critique(self):
        raw = "<score>72</score><critique>Correct but lacks depth.</critique>"
        r = _parse_score(raw)
        assert r["score"] == 72
        assert r["critique"] == "Correct but lacks depth."
        assert r["_source"] == "xml"

    def test_xml_score_only(self):
        raw = "The answer deserves <score>65</score>"
        r = _parse_score(raw)
        assert r["score"] == 65
        assert r["_source"] == "xml"

    def test_xml_multiline_critique(self):
        raw = "<score>80</score>\n<critique>Good answer.\nNeeds more detail.</critique>"
        r = _parse_score(raw)
        assert r["score"] == 80
        assert "Good answer" in r["critique"]
        assert r["_source"] == "xml"

    def test_xml_case_insensitive(self):
        raw = "<SCORE>55</SCORE><CRITIQUE>Acceptable</CRITIQUE>"
        r = _parse_score(raw)
        assert r["score"] == 55
        assert r["_source"] == "xml"

    def test_xml_with_surrounding_text(self):
        raw = "I would rate this: <score>88</score> because it is detailed."
        r = _parse_score(raw)
        assert r["score"] == 88
        assert r["_source"] == "xml"


# ─────────────────────────────────────────────────────────────────────────────
# _parse_score — regex fallback
# ─────────────────────────────────────────────────────────────────────────────

class TestParseScoreRegex:
    def test_bare_number(self):
        raw = "I give this answer a 78 out of 100."
        r = _parse_score(raw)
        assert r["score"] == 78
        assert r["_source"] == "regex"

    def test_no_number_defaults_50(self):
        raw = "Unable to evaluate this answer."
        r = _parse_score(raw)
        assert r["score"] == 50
        assert r["_source"] == "regex"

    def test_score_100_regex(self):
        raw = "Perfect answer: 100"
        r = _parse_score(raw)
        assert r["score"] == 100

    def test_raw_text_stored_in_critique(self):
        raw = "I would score this 65"
        r = _parse_score(raw)
        assert raw[:200] == r["critique"]


# ─────────────────────────────────────────────────────────────────────────────
# _score_is_degraded
# ─────────────────────────────────────────────────────────────────────────────

class TestScoreIsDegraded:
    def test_json_never_degraded(self):
        assert not _score_is_degraded({"_source": "json", "score": 80, "critique": "ok"})

    def test_json_even_empty_critique_not_degraded(self):
        assert not _score_is_degraded({"_source": "json", "score": 50, "critique": ""})

    def test_xml_with_good_critique_not_degraded(self):
        assert not _score_is_degraded({"_source": "xml", "score": 70, "critique": "Good answer with detail"})

    def test_xml_with_short_critique_is_degraded(self):
        assert _score_is_degraded({"_source": "xml", "score": 70, "critique": "ok"})

    def test_xml_with_no_critique_is_degraded(self):
        assert _score_is_degraded({"_source": "xml", "score": 70, "critique": ""})

    def test_regex_always_degraded(self):
        assert _score_is_degraded({"_source": "regex", "score": 50, "critique": "some text"})

    def test_error_source_treated_as_degraded(self):
        # "error" source is not "json", not "xml" → fallthrough → True
        assert _score_is_degraded({"_source": "error", "score": 50, "critique": ""})


# ─────────────────────────────────────────────────────────────────────────────
# _llm_call_scored — corrective retry integration
# ─────────────────────────────────────────────────────────────────────────────

class TestLlmCallScored:
    """
    Patches _llm_call to control what the model returns.
    Verifies retry is fired only when needed, and result is correct.
    """

    PROMPT = "Rate this answer 0-100."

    def _run(self, coro):
        return asyncio.get_event_loop().run_until_complete(coro)

    @patch("core.brainstorm._llm_call", new_callable=AsyncMock)
    def test_clean_json_no_retry(self, mock_llm):
        mock_llm.return_value = '{"score": 82, "critique": "Very accurate."}'
        result = self._run(_llm_call_scored(None, "m1", self.PROMPT, 0.0, 300, 30))
        assert result["score"] == 82
        assert result["_source"] == "json"
        assert mock_llm.call_count == 1     # ← no retry

    @patch("core.brainstorm._llm_call", new_callable=AsyncMock)
    def test_xml_with_good_critique_no_retry(self, mock_llm):
        mock_llm.return_value = "<score>67</score><critique>Mostly correct answer here.</critique>"
        result = self._run(_llm_call_scored(None, "m1", self.PROMPT, 0.0, 300, 30))
        assert result["score"] == 67
        assert mock_llm.call_count == 1

    @patch("core.brainstorm._llm_call", new_callable=AsyncMock)
    def test_regex_triggers_retry(self, mock_llm):
        # First call: bare number (regex fallback)
        # Retry:      proper JSON
        mock_llm.side_effect = [
            "I'd give it a 74.",
            '{"score": 74, "critique": "Solid but incomplete."}',
        ]
        result = self._run(_llm_call_scored(None, "m1", self.PROMPT, 0.0, 300, 30))
        assert result["score"] == 74
        assert result["_source"] == "json"
        assert mock_llm.call_count == 2     # ← retry fired

    @patch("core.brainstorm._llm_call", new_callable=AsyncMock)
    def test_xml_short_critique_triggers_retry(self, mock_llm):
        mock_llm.side_effect = [
            "<score>55</score><critique>ok</critique>",
            '{"score": 55, "critique": "Partially correct but misses key points."}',
        ]
        result = self._run(_llm_call_scored(None, "m1", self.PROMPT, 0.0, 300, 30))
        assert result["_source"] == "json"
        assert mock_llm.call_count == 2

    @patch("core.brainstorm._llm_call", new_callable=AsyncMock)
    def test_retry_fails_returns_best_effort(self, mock_llm):
        # Both calls return regex-only output — no JSON ever produced
        mock_llm.side_effect = [
            "Around 60.",
            "Still about 60.",
        ]
        result = self._run(_llm_call_scored(None, "m1", self.PROMPT, 0.0, 300, 30))
        assert result["score"] == 60
        assert result["_source"] == "regex"     # best-effort original returned

    @patch("core.brainstorm._llm_call", new_callable=AsyncMock)
    def test_retry_exception_returns_best_effort(self, mock_llm):
        mock_llm.side_effect = [
            "Score: 55",                        # degraded first call
            RuntimeError("model unavailable"),  # retry crashes
        ]
        result = self._run(_llm_call_scored(None, "m1", self.PROMPT, 0.0, 300, 30))
        assert result["score"] == 55
        assert result["_source"] == "regex"

    @patch("core.brainstorm._llm_call", new_callable=AsyncMock)
    def test_first_call_exception_returns_error_dict(self, mock_llm):
        mock_llm.side_effect = RuntimeError("network error")
        result = self._run(_llm_call_scored(None, "m1", self.PROMPT, 0.0, 300, 30))
        assert result["score"] == 50
        assert result["_source"] == "error"
        assert mock_llm.call_count == 1

    @patch("core.brainstorm._llm_call", new_callable=AsyncMock)
    def test_retry_message_contains_correction_text(self, mock_llm):
        """Verify the corrective retry message body is sent as second user turn."""
        mock_llm.side_effect = [
            "Maybe 65.",
            '{"score": 65, "critique": "Decent answer."}',
        ]
        self._run(_llm_call_scored(None, "m1", self.PROMPT, 0.0, 300, 30))
        retry_messages = mock_llm.call_args_list[1][0][2]   # 3rd positional arg = messages
        # Should be [user=prompt, assistant=first_raw, user=correction]
        assert len(retry_messages) == 3
        assert retry_messages[0]["role"] == "user"
        assert retry_messages[1]["role"] == "assistant"
        assert retry_messages[2]["role"] == "user"
        assert "JSON" in retry_messages[2]["content"]

    @patch("core.brainstorm._llm_call", new_callable=AsyncMock)
    def test_stray_eos_token_then_retry(self, mock_llm):
        """Local models often append </s> or <|im_end|> to score responses."""
        mock_llm.side_effect = [
            "75</s>",                           # EOS leak — regex fallback
            '{"score": 75, "critique": "Accurate and well-explained."}',
        ]
        result = self._run(_llm_call_scored(None, "local/qwen3", self.PROMPT, 0.0, 300, 30))
        assert result["score"] == 75
        assert result["_source"] == "json"
        assert mock_llm.call_count == 2