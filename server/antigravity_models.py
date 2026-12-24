"""Antigravity conversation and project-coding model catalogs and resolution helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final


@dataclass(frozen=True)
class ModelCatalogEntry:
    """Metadata describing one selectable Antigravity model family or tier."""

    id: str
    label: str
    description: str
    efforts: tuple[str, ...]
    default_effort: str
    target_prefix: str | None

    def to_dict(self) -> dict[str, Any]:
        """Serialize model entry for Android and loopback settings APIs."""
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "efforts": list(self.efforts),
            "defaultEffort": self.default_effort,
        }


DEFAULT_TALK_MODEL_ID: Final[str] = "default"
DEFAULT_TALK_EFFORT_ID: Final[str] = "medium"
DEFAULT_CODING_MODEL_ID: Final[str] = "default"
DEFAULT_CODING_EFFORT_ID: Final[str] = "high"

EFFORT_LABELS: Final[dict[str, str]] = {
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "XHigh",
    "max": "Max",
}

TALK_MODEL_CATALOG: Final[tuple[ModelCatalogEntry, ...]] = (
    ModelCatalogEntry(
        id="default",
        label="Conversation Default",
        description="Keep Antigravity's active conversation model",
        efforts=(),
        default_effort="",
        target_prefix=None,
    ),
    ModelCatalogEntry(
        id="flash_lite",
        label="Flash Lite",
        description="Fastest lightweight tier for minimal token cost",
        efforts=(),
        default_effort="",
        target_prefix="flash_lite",
    ),
    ModelCatalogEntry(
        id="flash",
        label="Flash",
        description="Fast everyday conversational tier",
        efforts=(),
        default_effort="",
        target_prefix="flash",
    ),
    ModelCatalogEntry(
        id="pro",
        label="Pro",
        description="Strong general reasoning tier",
        efforts=(),
        default_effort="",
        target_prefix="pro",
    ),
    ModelCatalogEntry(
        id="gemini-helium",
        label="Gemini Helium",
        description="Fast frontier model with configurable effort",
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="medium",
        target_prefix="gemini-helium",
    ),
    ModelCatalogEntry(
        id="gemini-4-hydrogen",
        label="Gemini Hydrogen",
        description="Lightweight reasoning model with effort control",
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="medium",
        target_prefix="gemini-4-hydrogen",
    ),
    ModelCatalogEntry(
        id="gemini-4-neon",
        label="Gemini Neon",
        description="Deep frontier reasoning model",
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="high",
        target_prefix="gemini-4-neon",
    ),
    ModelCatalogEntry(
        id="gemini-4-carbon",
        label="Gemini Carbon",
        description="Balanced frontier reasoning model",
        efforts=("low", "medium", "high"),
        default_effort="medium",
        target_prefix="gemini-4-carbon",
    ),
    ModelCatalogEntry(
        id="claude-sonnet-5-5",
        label="Claude Sonnet 5.5",
        description="Anthropic Sonnet model with thinking effort",
        efforts=("low", "medium", "high", "max"),
        default_effort="medium",
        target_prefix="claude-sonnet-5-5",
    ),
    ModelCatalogEntry(
        id="claude-opus-5-5",
        label="Claude Opus 5.5",
        description="Anthropic Opus flagship model with thinking effort",
        efforts=("low", "medium", "high", "max"),
        default_effort="medium",
        target_prefix="claude-opus-5-5",
    ),
)

CODING_MODEL_CATALOG: Final[tuple[ModelCatalogEntry, ...]] = (
    ModelCatalogEntry(
        id="default",
        label="Auto (Talk Model Decides)",
        description="Let the active voice model decide how to execute coding work",
        efforts=(),
        default_effort="",
        target_prefix=None,
    ),
    ModelCatalogEntry(
        id="orchestrator-neon",
        label="Orchestrator (Neon)",
        description="Neon planner paired with fast executor for coding tasks",
        efforts=(),
        default_effort="",
        target_prefix="Orchestrator (Neon)",
    ),
    ModelCatalogEntry(
        id="orchestrator-carbon",
        label="Orchestrator (Carbon)",
        description="Carbon planner paired with fast executor for coding tasks",
        efforts=(),
        default_effort="",
        target_prefix="Orchestrator (Carbon)",
    ),
    ModelCatalogEntry(
        id="gemini-neon",
        label="Gemini Neon",
        description="Delegate coding subagents directly to Gemini Neon",
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="high",
        target_prefix="Gemini Neon",
    ),
    ModelCatalogEntry(
        id="gemini-helium",
        label="Gemini Helium",
        description="Delegate coding subagents to fast Gemini Helium",
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="high",
        target_prefix="Gemini Helium",
    ),
    ModelCatalogEntry(
        id="gemini-hydrogen",
        label="Gemini Hydrogen",
        description="Delegate coding subagents to Gemini Hydrogen",
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="high",
        target_prefix="Gemini Hydrogen",
    ),
    ModelCatalogEntry(
        id="gemini-carbon",
        label="Gemini Carbon",
        description="Delegate coding subagents to Gemini Carbon",
        efforts=("low", "medium", "high"),
        default_effort="medium",
        target_prefix="Gemini Carbon",
    ),
    ModelCatalogEntry(
        id="pro",
        label="Pro Tier",
        description="Delegate coding subagents to the Pro model tier",
        efforts=(),
        default_effort="",
        target_prefix="pro",
    ),
    ModelCatalogEntry(
        id="flash",
        label="Flash Tier",
        description="Delegate coding subagents to the Flash model tier",
        efforts=(),
        default_effort="",
        target_prefix="flash",
    ),
    ModelCatalogEntry(
        id="flash_lite",
        label="Flash Lite Tier",
        description="Delegate coding subagents to Flash Lite",
        efforts=(),
        default_effort="",
        target_prefix="flash_lite",
    ),
)

TALK_MODELS_BY_ID: Final[dict[str, ModelCatalogEntry]] = {
    entry.id: entry for entry in TALK_MODEL_CATALOG
}
CODING_MODELS_BY_ID: Final[dict[str, ModelCatalogEntry]] = {
    entry.id: entry for entry in CODING_MODEL_CATALOG
}


def _normalize_selection(
    model_id: str | None,
    effort: str | None,
    catalog_map: dict[str, ModelCatalogEntry],
    default_model_id: str,
    default_effort_id: str,
) -> tuple[ModelCatalogEntry, str]:
    """Validate model ID and effort level against a catalog, clamping invalid values."""
    cleaned_id = (model_id or "").strip()
    entry = catalog_map.get(cleaned_id) or catalog_map[default_model_id]
    if not entry.efforts:
        return entry, ""
    cleaned_effort = (effort or "").strip().lower()
    if cleaned_effort in entry.efforts:
        return entry, cleaned_effort
    fallback = entry.default_effort or default_effort_id
    return entry, fallback if fallback in entry.efforts else entry.efforts[0]


def normalize_antigravity_selection(
    talk_model: str | None,
    talk_effort: str | None,
    coding_model: str | None,
    coding_effort: str | None,
) -> tuple[str, str, str, str]:
    """Return normalized (talk_model, talk_effort, coding_model, coding_effort) IDs."""
    talk_entry, norm_talk_effort = _normalize_selection(
        talk_model,
        talk_effort,
        TALK_MODELS_BY_ID,
        DEFAULT_TALK_MODEL_ID,
        DEFAULT_TALK_EFFORT_ID,
    )
    coding_entry, norm_coding_effort = _normalize_selection(
        coding_model,
        coding_effort,
        CODING_MODELS_BY_ID,
        DEFAULT_CODING_MODEL_ID,
        DEFAULT_CODING_EFFORT_ID,
    )
    return talk_entry.id, norm_talk_effort, coding_entry.id, norm_coding_effort


def resolve_talk_model_flag(talk_model: str, talk_effort: str) -> str | None:
    """Resolve agentapi --model value for the active talk model and effort."""
    entry, norm_effort = _normalize_selection(
        talk_model,
        talk_effort,
        TALK_MODELS_BY_ID,
        DEFAULT_TALK_MODEL_ID,
        DEFAULT_TALK_EFFORT_ID,
    )
    if entry.target_prefix is None:
        return None
    if not entry.efforts:
        return entry.target_prefix
    return f"{entry.target_prefix}-{norm_effort}"


def resolve_coding_subagent_model(coding_model: str, coding_effort: str) -> str | None:
    """Resolve invoke_subagent Model parameter string for project coding work."""
    entry, norm_effort = _normalize_selection(
        coding_model,
        coding_effort,
        CODING_MODELS_BY_ID,
        DEFAULT_CODING_MODEL_ID,
        DEFAULT_CODING_EFFORT_ID,
    )
    if entry.target_prefix is None:
        return None
    if not entry.efforts:
        return entry.target_prefix
    effort_label = EFFORT_LABELS.get(norm_effort, norm_effort.title())
    return f"{entry.target_prefix} ({effort_label})"


def format_selection_summary(entry: ModelCatalogEntry, effort: str) -> str:
    """Build a concise human-readable label for a model + effort pair."""
    if not entry.efforts or not effort:
        return entry.label
    effort_label = EFFORT_LABELS.get(effort, effort.title())
    return f"{entry.label} ({effort_label})"


def build_antigravity_settings_payload(
    talk_model: str,
    talk_effort: str,
    coding_model: str,
    coding_effort: str,
) -> dict[str, Any]:
    """Build the complete JSON payload describing active selections and model catalogs."""
    talk_entry, norm_talk_effort = _normalize_selection(
        talk_model,
        talk_effort,
        TALK_MODELS_BY_ID,
        DEFAULT_TALK_MODEL_ID,
        DEFAULT_TALK_EFFORT_ID,
    )
    coding_entry, norm_coding_effort = _normalize_selection(
        coding_model,
        coding_effort,
        CODING_MODELS_BY_ID,
        DEFAULT_CODING_MODEL_ID,
        DEFAULT_CODING_EFFORT_ID,
    )
    return {
        "talkModel": talk_entry.id,
        "talkEffort": norm_talk_effort,
        "talkModelFlag": resolve_talk_model_flag(talk_entry.id, norm_talk_effort),
        "talkLabel": format_selection_summary(talk_entry, norm_talk_effort),
        "codingModel": coding_entry.id,
        "codingEffort": norm_coding_effort,
        "codingSubagentModel": resolve_coding_subagent_model(
            coding_entry.id, norm_coding_effort
        ),
        "codingLabel": format_selection_summary(coding_entry, norm_coding_effort),
        "effortLabels": dict(EFFORT_LABELS),
        "talkCatalog": [entry.to_dict() for entry in TALK_MODEL_CATALOG],
        "codingCatalog": [entry.to_dict() for entry in CODING_MODEL_CATALOG],
    }
