"""Pure heuristics for adaptive turn-ending and stitching continuation fragments."""

from __future__ import annotations

import re
from typing import Final

# Punctuation suffixes that strongly signal the speaker paused mid-thought.
CONTINUATION_SUFFIXES: Final[tuple[str, ...]] = (
    "...",
    "…",
    ",",
    ":",
    ";",
    "-",
    "–",
    "—",
)

# Regex stripping trailing continuation markers when joining stitched fragments.
TRAILING_CONTINUATION_RE: Final[re.Pattern[str]] = re.compile(r"(?:\.\.\.|[…,;:\-–—])+\s*$")

# Regex stripping trailing punctuation/quotes before word-based tail checks.
TRAILING_WORD_STRIP_CHARS: Final[str] = ".?!,;:\"”’'…-–—"

# Multi-space normalizer for merged transcripts.
WHITESPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")

# Splits compound short phrases like "Thank you, I understand." into clauses.
CLAUSE_SPLIT_RE: Final[re.Pattern[str]] = re.compile(r"[,;.!?]+")

# Matches concise spoken ETAs like "in 20 seconds" or "about 1.5 minutes".
ETA_DURATION_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(seconds?|secs?|minutes?|mins?)\b",
    re.IGNORECASE,
)

CONVERSATIONAL_MAX_WORDS: Final[int] = 6

CONVERSATIONAL_PREFIX_WORDS: Final[frozenset[str]] = frozenset(
    {
        "hey",
        "hi",
        "hello",
        "oh",
        "well",
        "ok",
        "okay",
        "yes",
        "yeah",
        "alright",
        "gemini",
        "antigravity",
    }
)

CONVERSATIONAL_PHRASES: Final[frozenset[str]] = frozenset(
    {
        # Greetings and quick mic checks
        "hi",
        "hello",
        "hey",
        "hey there",
        "hi there",
        "hello there",
        "good morning",
        "good afternoon",
        "good evening",
        "howdy",
        "what's up",
        "whats up",
        "how are you",
        "how's it going",
        "hows it going",
        "are you there",
        "you there",
        "can you hear me",
        # Gratitude and closings
        "thanks",
        "thank you",
        "thanks a lot",
        "thank you so much",
        "appreciate it",
        "much appreciated",
        "bye",
        "goodbye",
        "see you",
        "see ya",
        "goodnight",
        "good night",
        # Short acknowledgements
        "ok",
        "okay",
        "got it",
        "i understand",
        "understood",
        "makes sense",
        "that makes sense",
        "sounds good",
        "sounds great",
        "alright",
        "all right",
        "sure",
        "yes",
        "yeah",
        "yep",
        "no",
        "nope",
        "cool",
        "nice",
        "awesome",
        "great",
        "perfect",
        "right",
        "exactly",
        "fair enough",
        "no problem",
        "no worries",
        "never mind",
        "nevermind",
        "all good",
        "i see",
        "copy that",
        "roger",
    }
)

TRAILING_FILLERS: Final[frozenset[str]] = frozenset(
    {"um", "uh", "uhh", "umm", "er", "erm", "hmm", "hm"}
)

TRAILING_OPEN_BIGRAMS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("can", "you"),
        ("could", "you"),
        ("would", "you"),
        ("will", "you"),
        ("do", "you"),
        ("did", "you"),
        ("have", "you"),
        ("are", "you"),
        ("is", "it"),
        ("how", "about"),
        ("what", "about"),
        ("want", "to"),
        ("need", "to"),
        ("like", "to"),
        ("going", "to"),
        ("try", "to"),
        ("trying", "to"),
    }
)

# Deliberately omits "so" and "well" so phrases like "I think so." stay complete.
TRAILING_CONJUNCTIONS: Final[frozenset[str]] = frozenset(
    {
        "and",
        "or",
        "but",
        "because",
        "if",
        "that",
        "which",
        "to",
        "for",
        "with",
        "about",
        "the",
        "a",
        "an",
        "my",
        "your",
        "our",
        "let's",
        "lets",
    }
)


def _normalize_words(text: str) -> list[str]:
    """Lowercase words after stripping terminal punctuation from each token."""
    raw_tokens = text.split()
    cleaned: list[str] = []
    for token in raw_tokens:
        normalized = token.strip(TRAILING_WORD_STRIP_CHARS).lower()
        if normalized:
            cleaned.append(normalized)
    return cleaned


def is_incomplete_utterance(text: str) -> bool:
    """Return True when a transcript appears to trail off mid-thought."""
    trimmed = text.strip()
    if not trimmed:
        return False
    if trimmed.endswith(CONTINUATION_SUFFIXES):
        return True
    words = _normalize_words(trimmed)
    if not words:
        return False
    last_word = words[-1]
    if last_word in TRAILING_FILLERS or last_word in TRAILING_CONJUNCTIONS:
        return True
    if len(words) >= 2 and (words[-2], last_word) in TRAILING_OPEN_BIGRAMS:
        return True
    return False


def merge_utterance_parts(parts: list[str]) -> str:
    """Stitch sequential speech fragments into one clean sentence string."""
    cleaned_parts = [part.strip() for part in parts if part and part.strip()]
    if not cleaned_parts:
        return ""
    if len(cleaned_parts) == 1:
        return WHITESPACE_RE.sub(" ", cleaned_parts[0]).strip()
    stitched: list[str] = []
    last_index = len(cleaned_parts) - 1
    for index, part in enumerate(cleaned_parts):
        if index < last_index:
            part = TRAILING_CONTINUATION_RE.sub("", part).strip()
        if part:
            stitched.append(part)
    return WHITESPACE_RE.sub(" ", " ".join(stitched)).strip()


def _is_conversational_clause(clause: str) -> bool:
    """Return True when a single short clause is purely conversational."""
    words = _normalize_words(clause)
    if not words:
        return True
    if " ".join(words) in CONVERSATIONAL_PHRASES:
        return True
    remaining = list(words)
    # Peel leading greeting/address words so "Hey Gemini, are you there?" matches cleanly.
    while remaining and remaining[0] in CONVERSATIONAL_PREFIX_WORDS:
        remaining.pop(0)
        if not remaining or " ".join(remaining) in CONVERSATIONAL_PHRASES:
            return True
    return False


def is_conversational_utterance(text: str) -> bool:
    """Return True for short greetings, thanks, or acknowledgements needing no ETA check-in."""
    words = _normalize_words(text)
    if not words or len(words) > CONVERSATIONAL_MAX_WORDS:
        return False
    if _is_conversational_clause(text):
        return True
    clauses = [part.strip() for part in CLAUSE_SPLIT_RE.split(text) if part.strip()]
    if len(clauses) <= 1:
        return False
    return all(_is_conversational_clause(part) for part in clauses)


# Backward-compatible alias retained for callers checking conversational turns.
should_skip_verbal_ack = is_conversational_utterance


def parse_eta_seconds(
    text: str,
    min_seconds: float = 5.0,
    max_seconds: float = 120.0,
) -> float | None:
    """Extract a clamped ETA duration in seconds from spoken text, if present."""
    match = ETA_DURATION_RE.search(text)
    if match is None:
        return None
    value = float(match.group(1))
    unit = match.group(2).lower()
    seconds = value * 60.0 if unit.startswith("min") else value
    return max(min_seconds, min(max_seconds, seconds))
