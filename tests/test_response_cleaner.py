"""
tests/test_response_cleaner.py

Covers core/response_cleaner.py:
  - strip_think
  - EOS / wrapper tag stripping (via clean_response)
  - heal_xml: A=stray close, B=unclosed open, C=malformed brackets
  - clean_response full pipeline
  - clean_chunk (stream-safe)
  - StreamAccumulator
  - internal helpers _find_stray_close_tags, _find_unclosed_open_tags
"""
import pytest
from core.response_cleaner import (
    strip_think,
    heal_xml,
    clean_response,
    clean_chunk,
    StreamAccumulator,
    _find_stray_close_tags,
    _find_unclosed_open_tags,
)


# ---------------------------------------------------------------------------
# strip_think
# ---------------------------------------------------------------------------

def test_strip_think_basic():
    assert strip_think("<think>reasoning</think>answer") == "answer"

def test_strip_think_multiline():
    result = strip_think("<think>\nlong\nreasoning\n</think>\nfinal")
    assert "final" in result
    assert "<think>" not in result

def test_strip_think_no_tag():
    assert strip_think("plain text") == "plain text"

def test_strip_think_multiple_blocks():
    result = strip_think("<think>a</think>part1<think>b</think>part2")
    assert "part1" in result
    assert "part2" in result
    assert "<think>" not in result

def test_strip_think_unclosed_block():
    assert strip_think("answer<think>private reasoning") == "answer"

def test_strip_think_case_insensitive():
    assert strip_think("<THINK>private</THINK>answer") == "answer"


# ---------------------------------------------------------------------------
# EOS tokens and wrapper tag stripping
# ---------------------------------------------------------------------------

def test_eos_im_end():
    assert clean_response("hello<|im_end|>") == "hello"

def test_eos_endoftext():
    assert clean_response("hello<|endoftext|>") == "hello"

def test_eos_close_s():
    assert clean_response("hello</s>") == "hello"

def test_wrapper_answer():
    assert clean_response("<answer>hello</answer>") == "hello"

def test_wrapper_response():
    assert clean_response("<response>world</response>") == "world"

def test_wrapper_output():
    assert clean_response("<output>text</output>") == "text"

def test_combined_think_and_wrapper():
    result = clean_response("<think>thought</think><answer>real answer</answer>")
    assert result == "real answer"


# ---------------------------------------------------------------------------
# heal_xml — Strategy A: stray close tags
# ---------------------------------------------------------------------------

def test_heal_stray_close_at_end():
    """Most common local-model bug: response ends with stray </answer>."""
    result = heal_xml("Hello world</answer>")
    assert "</answer>" not in result
    assert "Hello world" in result

def test_heal_stray_close_mid_text():
    result = heal_xml("Some text</response> more text")
    assert "</response>" not in result
    assert "Some text" in result
    assert "more text" in result

def test_heal_multiple_stray_close_tags():
    result = heal_xml("text</foo></bar>")
    assert "</foo>" not in result
    assert "</bar>" not in result
    assert "text" in result

def test_heal_matched_open_close_preserved():
    src = "<b>bold</b>"
    assert heal_xml(src) == src

def test_heal_code_block_preserved():
    src = "<code>print(x)</code>"
    assert heal_xml(src) == src


# ---------------------------------------------------------------------------
# heal_xml — Strategy B: unclosed open tags
# ---------------------------------------------------------------------------

def test_heal_unclosed_code():
    result = heal_xml("<code>print(x)")
    assert "</code>" in result

def test_heal_unclosed_pre():
    result = heal_xml("<pre>some code")
    assert "</pre>" in result

def test_heal_unclosed_b():
    result = heal_xml("<b>bold text")
    assert "</b>" in result

def test_heal_unclosed_nested_ul_li():
    result = heal_xml("<ul><li>item")
    assert "</li>" in result
    assert "</ul>" in result

def test_heal_already_closed_unchanged():
    src = "<p>Hello</p>"
    assert heal_xml(src) == src

def test_unknown_tag_not_auto_closed():
    """Tags not in _AUTO_CLOSE_TAGS must not be auto-closed."""
    result = heal_xml("<custom>text")
    assert "</custom>" not in result


# ---------------------------------------------------------------------------
# heal_xml — Strategy C: malformed angle brackets
# ---------------------------------------------------------------------------

def test_heal_empty_close_bracket():
    result = heal_xml("text </ > more")
    assert "</ >" not in result
    assert "text" in result

def test_heal_space_bracket():
    result = heal_xml("text < > more")
    assert "< >" not in result


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def test_find_stray_none_when_matched():
    assert _find_stray_close_tags("<b>bold</b>") == []

def test_find_stray_detects_unmatched():
    stray = _find_stray_close_tags("text</answer>")
    assert len(stray) == 1
    assert stray[0][1] == "answer"

def test_find_unclosed_empty():
    assert _find_unclosed_open_tags("plain text") == []

def test_find_unclosed_single():
    assert _find_unclosed_open_tags("<b>hello") == ["b"]

def test_find_unclosed_closed_returns_empty():
    assert _find_unclosed_open_tags("<b>hello</b>") == []

def test_find_unclosed_nested():
    unclosed = _find_unclosed_open_tags("<ul><li>item")
    assert "ul" in unclosed
    assert "li" in unclosed


# ---------------------------------------------------------------------------
# clean_chunk — stream-safe, partial-tag tolerant
# ---------------------------------------------------------------------------

def test_clean_chunk_eos():
    assert clean_chunk("hello<|im_end|>") == "hello"

def test_clean_chunk_close_s():
    assert clean_chunk("text</s>") == "text"

def test_clean_chunk_wrapper_open():
    assert clean_chunk("<answer>") == ""

def test_clean_chunk_wrapper_close():
    assert clean_chunk("</response>") == ""

def test_clean_chunk_preserves_partial_tag():
    """A partial open tag mid-stream must NOT be corrupted."""
    chunk = "here is <cod"
    result = clean_chunk(chunk)
    assert "<cod" in result

def test_clean_chunk_normal_text():
    assert clean_chunk("Hello world") == "Hello world"


# ---------------------------------------------------------------------------
# StreamAccumulator
# ---------------------------------------------------------------------------

def test_accumulator_basic():
    acc = StreamAccumulator()
    acc.feed("Hello ")
    acc.feed("world")
    assert acc.finalise() == "Hello world"

def test_accumulator_heals_stray_close_on_finalise():
    acc = StreamAccumulator()
    acc.feed("Some answer text")
    acc.feed("</answer>")
    result = acc.finalise()
    assert "</answer>" not in result
    assert "Some answer text" in result

def test_accumulator_heals_unclosed_code():
    acc = StreamAccumulator()
    acc.feed("<code>")
    acc.feed("print(x)")
    assert "</code>" in acc.finalise()

def test_accumulator_strips_think_on_finalise():
    acc = StreamAccumulator()
    acc.feed("<think>internal reasoning</think>")
    acc.feed("final answer")
    assert acc.finalise() == "final answer"

def test_accumulator_feed_returns_safe_chunk():
    acc = StreamAccumulator()
    safe = acc.feed("text<|im_end|>more")
    assert "<|im_end|>" not in safe

def test_accumulator_multi_chunk_stray():
    acc = StreamAccumulator()
    for chunk in ["Paris", " is great", "</response>"]:
        acc.feed(chunk)
    result = acc.finalise()
    assert "Paris" in result
    assert "</response>" not in result

def test_accumulator_raw_text_property():
    acc = StreamAccumulator()
    acc.feed("hello ")
    acc.feed("world")
    assert acc.raw_text == "hello world"
