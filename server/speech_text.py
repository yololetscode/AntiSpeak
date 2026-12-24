"""Convert markdown-formatted agent replies into natural spoken text."""

from __future__ import annotations

import re
from typing import Final

MAX_SPOKEN_CHARS: Final[int] = 1200
CODE_BLOCK_RE: Final[re.Pattern[str]] = re.compile(r"```[\s\S]*?```")
INLINE_CODE_RE: Final[re.Pattern[str]] = re.compile(r"`([^`]+)`")
MARKDOWN_LINK_RE: Final[re.Pattern[str]] = re.compile(r"\[([^\]]+)\]\([^)]+\)")
HEADING_RE: Final[re.Pattern[str]] = re.compile(r"^#{1,6}\s+", re.MULTILINE)
BULLET_RE: Final[re.Pattern[str]] = re.compile(r"^\s*[-*+]\s+", re.MULTILINE)
EMPHASIS_RE: Final[re.Pattern[str]] = re.compile(r"[*_~]+")
HTML_TAG_RE: Final[re.Pattern[str]] = re.compile(r"<[^>]+>")
WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")


def sanitize_for_speech(text: str) -> str:
    """Strip markdown, links, and code blocks so TTS reads naturally."""
    if not text:
        return ""
    cleaned = CODE_BLOCK_RE.sub(" I included a code block in the chat. ", text)
    cleaned = MARKDOWN_LINK_RE.sub(r"\1", cleaned)
    cleaned = INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = HTML_TAG_RE.sub(" ", cleaned)
    cleaned = HEADING_RE.sub("", cleaned)
    cleaned = BULLET_RE.sub("", cleaned)
    cleaned = EMPHASIS_RE.sub("", cleaned)
    cleaned = WHITESPACE_RE.sub(" ", cleaned).strip()
    if len(cleaned) <= MAX_SPOKEN_CHARS:
        return cleaned
    cutoff = cleaned.rfind(". ", 0, MAX_SPOKEN_CHARS)
    if cutoff > MAX_SPOKEN_CHARS // 2:
        return cleaned[: cutoff + 1]
    return cleaned[:MAX_SPOKEN_CHARS].rstrip() + "..."
