"""
core/response_cleaner.py — Response validation + self-healing for BEACON.

Local models (Qwen3, Llama, Mistral, etc.) frequently produce malformed output:
  * Stray close tags with no matching open:  "answer text</answer>"
  * Unclosed open tags:                      "<code>print('hi')"
  * Leaked <think>...</think> CoT blocks     (DeepSeek / Qwen3)
  * EOS / special tokens:                    <|im_end|>, </s>, <|endoftext|>
  * Malformed angle-bracket fragments:       "</ >", "< >"

Public API
----------
  clean_response(text)    -- full pipeline on assembled text
  clean_chunk(chunk)      -- lightweight stream-safe per-chunk cleaner
  StreamAccumulator       -- accumulates chunks; heals on .finalise()
"""
from __future__ import annotations

import logging
import re

try:
    from web.logging_setup import logger
except ImportError:
    logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_WRAPPER_TAGS = [
    "answer", "response", "output", "result",
    "assistant", "human", "system",
]

_EOS_RE = re.compile(r"<\|[^|>]{1,30}\|>|</s>|<s>")

_ANY_TAG_RE = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9_:\-]*)([^>]*)>")

_VOID_TAGS = frozenset({
    "br", "hr", "img", "input", "link", "meta",
    "area", "base", "col", "embed", "param", "source", "track", "wbr",
})

# Tags we will auto-close when unclosed at end of response
_AUTO_CLOSE_TAGS = frozenset({
    "code", "pre", "b", "i", "em", "strong", "u", "s",
    "ul", "ol", "li", "p", "div", "span",
    "h1", "h2", "h3", "h4", "h5", "h6",
    "table", "thead", "tbody", "tr", "td", "th",
    "blockquote", "details", "summary",
})


# ---------------------------------------------------------------------------
# Phase 1 — think block + EOS stripping
# ---------------------------------------------------------------------------

def strip_think(text: str) -> str:
    """Remove complete or truncated <think> blocks (DeepSeek / Qwen3)."""
    return re.sub(
        r"<think\b[^>]*>.*?(?:</think\s*>|$)",
        "",
        text,
        flags=re.DOTALL | re.IGNORECASE,
    ).strip()


def _strip_model_artefacts(text: str) -> str:
    text = _EOS_RE.sub("", text)
    for tag in _WRAPPER_TAGS:
        text = re.sub(rf"</?{tag}>", "", text, flags=re.IGNORECASE)
    return text


# ---------------------------------------------------------------------------
# Phase 2 — XML/tag self-healing helpers
# ---------------------------------------------------------------------------

def _find_stray_close_tags(text: str) -> list:
    """Return [(start, tag_name, end)] for close tags with no matching open."""
    open_counts: dict = {}
    stray = []
    for m in _ANY_TAG_RE.finditer(text):
        is_close = m.group(1) == "/"
        tag_name = m.group(2).lower()
        attrs = m.group(3).strip()
        if tag_name in _VOID_TAGS or attrs.endswith("/"):
            continue
        if not is_close:
            open_counts[tag_name] = open_counts.get(tag_name, 0) + 1
        else:
            if open_counts.get(tag_name, 0) > 0:
                open_counts[tag_name] -= 1
            else:
                stray.append((m.start(), tag_name, m.end()))
    return stray


def _find_unclosed_open_tags(text: str) -> list:
    """Return tag names (stack order) that were opened but never closed."""
    stack = []
    for m in _ANY_TAG_RE.finditer(text):
        is_close = m.group(1) == "/"
        tag_name = m.group(2).lower()
        attrs = m.group(3).strip()
        if tag_name in _VOID_TAGS or attrs.endswith("/"):
            continue
        if not is_close:
            stack.append(tag_name)
        else:
            for i in range(len(stack) - 1, -1, -1):
                if stack[i] == tag_name:
                    stack.pop(i)
                    break
    return stack


def heal_xml(text: str) -> str:
    """
    Self-heal common XML/tag problems from local models.

    Strategy A — Remove stray close tags (no matching open).
        "Hello world</answer>"  =>  "Hello world"

    Strategy B — Append missing close tags for unclosed markup.
        "<code>print('hi')"     =>  "<code>print('hi')</code>"
        Only applies to tags in _AUTO_CLOSE_TAGS.

    Strategy C — Strip malformed angle-bracket fragments.
        "</ >", "< >"           =>  removed
    """
    # A: remove stray close tags
    stray = _find_stray_close_tags(text)
    if stray:
        logger.debug("heal_xml: removing %d stray close tag(s)", len(stray))
        for start, _tag, end in reversed(stray):
            text = text[:start] + text[end:]

    # B: close unclosed intentional markup
    unclosed = _find_unclosed_open_tags(text)
    closeable = [t for t in unclosed if t in _AUTO_CLOSE_TAGS]
    if closeable:
        logger.debug("heal_xml: closing unclosed tag(s): %s", closeable)
        for tag_name in reversed(closeable):
            text = text.rstrip() + f"</{tag_name}>"

    # C: strip malformed angle-bracket fragments
    text = re.sub(r"<\s*/\s*>", "", text)
    text = re.sub(r"<\s+>", "", text)

    return text


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def clean_response(text: str) -> str:
    """
    Full cleaning pipeline — use on COMPLETE (assembled) text.
      1. Strip <think>...</think> CoT blocks
      2. Remove EOS tokens and model wrapper tags
      3. Self-heal broken XML tags
      4. Collapse excessive blank lines
    """
    text = strip_think(text)
    text = _strip_model_artefacts(text)
    text = heal_xml(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def clean_chunk(chunk: str) -> str:
    """
    Lightweight per-chunk cleaner — SAFE to use mid-stream.
    Only removes EOS tokens and known wrapper tags.
    Does NOT heal XML (partial tags mid-stream cause false positives).
    """
    chunk = _EOS_RE.sub("", chunk)
    for tag in _WRAPPER_TAGS:
        chunk = re.sub(rf"</?{tag}>", "", chunk, flags=re.IGNORECASE)
    return chunk


class StreamAccumulator:
    """
    Accumulate streaming chunks; apply full healing only at finalise().

    Usage::

        acc = StreamAccumulator()
        async for raw_chunk in model_stream:
            safe = acc.feed(raw_chunk)   # stream-safe, for live display
            yield safe
        final = acc.finalise()           # fully healed, for history/storage
    """

    def __init__(self) -> None:
        self._raw: list = []

    def feed(self, chunk: str) -> str:
        """Feed a raw chunk. Returns stream-safe (lightly cleaned) version."""
        safe = clean_chunk(chunk)
        self._raw.append(chunk)
        return safe

    def finalise(self) -> str:
        """Return fully cleaned, self-healed complete response."""
        return clean_response("".join(self._raw))

    @property
    def raw_text(self) -> str:
        return "".join(self._raw)
