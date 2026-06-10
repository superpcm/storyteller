"""
Text Artifact Ingestion Contract — v1.0
========================================
Internal data shapes and semantic constants for ingesting non-Zoom,
non-Foundry textual campaign materials into the Narlington recap pipeline.

See text_artifact_contract.md for the full design narrative.

Usage
-----
    from contract import (
        TextArtifact, TextChunk, ExtractedFact,
        SourceType, ConfidenceLevel, ContinuityClass, EvidenceRole,
        FACT_CATEGORIES, DEFAULT_CONFIDENCE, TextArtifactLoadError,
    )
"""
from __future__ import annotations

import datetime
import hashlib
import re
from dataclasses import dataclass, field
from typing import List, Optional

CONTRACT_VERSION = "1.0"


# ---------------------------------------------------------------------------
# Enumerations (plain string constants for easy JSON serialisation)
# ---------------------------------------------------------------------------

class SourceType:
    DM_NOTES            = "dm_notes"
    PLAYER_NOTES        = "player_notes"
    SESSION_SUMMARY     = "session_summary"
    CAMPAIGN_REFERENCE  = "campaign_reference"
    MISCELLANEOUS       = "miscellaneous"

    ALL = {
        DM_NOTES, PLAYER_NOTES, SESSION_SUMMARY,
        CAMPAIGN_REFERENCE, MISCELLANEOUS,
    }


class ConfidenceLevel:
    HIGH    = "high"
    MEDIUM  = "medium"
    LOW     = "low"
    UNKNOWN = "unknown"

    ALL = {HIGH, MEDIUM, LOW, UNKNOWN}


class ContinuityClass:
    SESSION_LOCAL = "session_local"
    CARRY_FORWARD = "carry_forward"

    ALL = {SESSION_LOCAL, CARRY_FORWARD}

    # Fact categories that default to CARRY_FORWARD (see Section 5 of contract)
    CARRY_FORWARD_CATEGORIES = {
        "npc_status",
        "pc_condition",
        "plot_thread",
        "continuity_note",
        "injury_or_death",
        "relationship_change",
    }


class EvidenceRole:
    CONTEXTUAL    = "contextual"
    # AUTHORITATIVE is reserved for Zoom/Foundry integration — text artifacts
    # must always be CONTEXTUAL.

    ALL = {CONTEXTUAL}


# ---------------------------------------------------------------------------
# Fact categories (Section 7)
# ---------------------------------------------------------------------------

FACT_CATEGORIES = {
    "character_name",
    "location",
    "faction",
    "npc_status",
    "pc_condition",
    "monster",
    "treasure",
    "clue",
    "plot_thread",
    "continuity_note",
    "injury_or_death",
    "relationship_change",
    "lore",
    "contextual_explanation",
    "miscellaneous",
}

# Default confidence by source type
DEFAULT_CONFIDENCE: dict[str, str] = {
    SourceType.DM_NOTES:           ConfidenceLevel.MEDIUM,
    SourceType.PLAYER_NOTES:       ConfidenceLevel.LOW,
    SourceType.SESSION_SUMMARY:    ConfidenceLevel.MEDIUM,
    SourceType.CAMPAIGN_REFERENCE: ConfidenceLevel.MEDIUM,
    SourceType.MISCELLANEOUS:      ConfidenceLevel.UNKNOWN,
}


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class TextArtifactLoadError(Exception):
    """Raised by a loader when it cannot produce a valid TextArtifact.

    Format the message as:
        TextArtifactLoadError: {source_type}:{path} — {reason}
    """


class TextArtifactContractError(Exception):
    """Raised when a record violates the contract (wrong version, unknown
    source_type, unknown fact_category, etc.)."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_artifact_id(source_type: str, title: str, raw_text: str) -> str:
    """Generate a deterministic artifact_id from type, title, and content.

    Format: "{source_type}:{slug}:{hash8}"
    """
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40]
    h8 = hashlib.sha256(raw_text.encode("utf-8", errors="replace")).hexdigest()[:8]
    return f"{source_type}:{slug}:{h8}"


def make_chunk_id(artifact_id: str, index: int) -> str:
    """Generate a chunk_id for the n-th chunk of an artifact."""
    return f"{artifact_id}:chunk:{index}"


def make_fact_id(artifact_id: str, index: int) -> str:
    """Generate a fact_id for the n-th fact extracted from an artifact."""
    return f"{artifact_id}:fact:{index}"


def default_continuity_class(fact_category: str) -> str:
    """Return the default ContinuityClass for a fact_category."""
    if fact_category in ContinuityClass.CARRY_FORWARD_CATEGORIES:
        return ContinuityClass.CARRY_FORWARD
    return ContinuityClass.SESSION_LOCAL


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------

@dataclass
class TextArtifact:
    """One ingested document.

    Produced by a loader; consumed by chunker and extractor.
    See Section 6 of text_artifact_contract.md for field semantics.
    """

    # --- Identity ---
    artifact_id: str
    source_type: str          # SourceType.*
    title: str
    path: Optional[str]

    # --- Attribution ---
    author: Optional[str]

    # --- Temporal scope ---
    session_number: Optional[int]
    session_date: Optional[datetime.date]

    # --- Content ---
    raw_text: str             # Immutable after construction.
    normalized_text: str      # Lightly cleaned for extraction.

    # --- Chunking ---
    chunk_ids: List[str]      # Ordered; populated after chunking step.

    # --- Provenance ---
    provenance_refs: List[str] = field(default_factory=list)

    # --- Evidence role ---
    evidence_role: str = EvidenceRole.CONTEXTUAL

    # --- Confidence ---
    default_confidence: str = ConfidenceLevel.MEDIUM

    # --- Loader metadata ---
    loader_version: str = CONTRACT_VERSION
    loaded_at: Optional[datetime.datetime] = None
    load_warnings: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.source_type not in SourceType.ALL:
            raise TextArtifactContractError(
                f"Unknown source_type {self.source_type!r}. "
                f"Expected one of: {sorted(SourceType.ALL)}"
            )
        if self.evidence_role not in EvidenceRole.ALL:
            raise TextArtifactContractError(
                f"Text artifacts must have evidence_role={EvidenceRole.CONTEXTUAL!r}; "
                f"got {self.evidence_role!r}"
            )
        if self.default_confidence not in ConfidenceLevel.ALL:
            raise TextArtifactContractError(
                f"Unknown confidence level {self.default_confidence!r}"
            )


@dataclass
class TextChunk:
    """One chunk of a TextArtifact.

    Produced by the chunker; consumed by the extractor.
    See Section 6 of text_artifact_contract.md for field semantics.
    """

    chunk_id: str
    artifact_id: str
    chunk_index: int
    text: str
    char_start: int
    char_end: int
    heading_path: Optional[str] = None


@dataclass
class ExtractedFact:
    """One piece of information extracted from a TextArtifact.

    Produced by the extractor; consumed by the evidence bundle assembler.
    See Sections 6–9 of text_artifact_contract.md for full semantics.
    """

    # --- Identity ---
    fact_id: str
    artifact_id: str

    # --- Provenance ---
    chunk_id: Optional[str]
    span_start: Optional[int]
    span_end: Optional[int]
    source_text_snippet: Optional[str]

    # --- Classification ---
    fact_category: str        # Must be in FACT_CATEGORIES
    continuity_class: str     # ContinuityClass.*
    evidence_role: str        # Inherited from artifact; always CONTEXTUAL

    # --- Content ---
    subject: str
    predicate: str
    value: Optional[str]
    raw_claim: str

    # --- Confidence ---
    confidence: str           # ConfidenceLevel.*
    confidence_rationale: Optional[str]

    # --- Cross-references (populated by reconciler, not extractor) ---
    corroborating_artifact_ids: List[str] = field(default_factory=list)
    contradicting_artifact_ids: List[str] = field(default_factory=list)

    # --- Extractor metadata ---
    extractor_version: str = CONTRACT_VERSION
    extracted_at: Optional[datetime.datetime] = None

    def __post_init__(self) -> None:
        if self.fact_category not in FACT_CATEGORIES:
            raise TextArtifactContractError(
                f"Unknown fact_category {self.fact_category!r}. "
                f"Valid categories: {sorted(FACT_CATEGORIES)}"
            )
        if self.continuity_class not in ContinuityClass.ALL:
            raise TextArtifactContractError(
                f"Unknown continuity_class {self.continuity_class!r}"
            )
        if self.confidence not in ConfidenceLevel.ALL:
            raise TextArtifactContractError(
                f"Unknown confidence level {self.confidence!r}"
            )
        if self.evidence_role != EvidenceRole.CONTEXTUAL:
            raise TextArtifactContractError(
                "ExtractedFact from a text artifact must have "
                f"evidence_role={EvidenceRole.CONTEXTUAL!r}; "
                f"got {self.evidence_role!r}"
            )


# ---------------------------------------------------------------------------
# Convenience constructors
# ---------------------------------------------------------------------------

def new_artifact(
    *,
    source_type: str,
    title: str,
    raw_text: str,
    normalized_text: str,
    path: Optional[str] = None,
    author: Optional[str] = None,
    session_number: Optional[int] = None,
    session_date: Optional[datetime.date] = None,
    provenance_refs: Optional[List[str]] = None,
    load_warnings: Optional[List[str]] = None,
    loader_version: str = CONTRACT_VERSION,
) -> TextArtifact:
    """Construct a TextArtifact with a generated artifact_id and sensible
    defaults. Chunk ids are populated later by the chunker; this returns
    the artifact with an empty list."""
    artifact_id = make_artifact_id(source_type, title, raw_text)
    return TextArtifact(
        artifact_id=artifact_id,
        source_type=source_type,
        title=title,
        path=path,
        author=author,
        session_number=session_number,
        session_date=session_date,
        raw_text=raw_text,
        normalized_text=normalized_text,
        chunk_ids=[],
        provenance_refs=provenance_refs or [],
        evidence_role=EvidenceRole.CONTEXTUAL,
        default_confidence=DEFAULT_CONFIDENCE[source_type],
        loader_version=loader_version,
        loaded_at=datetime.datetime.utcnow(),
        load_warnings=load_warnings or [],
    )


def new_chunk(
    artifact: TextArtifact,
    index: int,
    text: str,
    char_start: int,
    char_end: int,
    heading_path: Optional[str] = None,
) -> TextChunk:
    """Construct a TextChunk and register its id on the parent artifact."""
    chunk_id = make_chunk_id(artifact.artifact_id, index)
    if chunk_id not in artifact.chunk_ids:
        artifact.chunk_ids.append(chunk_id)
    return TextChunk(
        chunk_id=chunk_id,
        artifact_id=artifact.artifact_id,
        chunk_index=index,
        text=text,
        char_start=char_start,
        char_end=char_end,
        heading_path=heading_path,
    )


def new_fact(
    *,
    artifact: TextArtifact,
    index: int,
    fact_category: str,
    subject: str,
    predicate: str,
    raw_claim: str,
    value: Optional[str] = None,
    chunk_id: Optional[str] = None,
    span_start: Optional[int] = None,
    span_end: Optional[int] = None,
    source_text_snippet: Optional[str] = None,
    confidence: Optional[str] = None,
    confidence_rationale: Optional[str] = None,
    continuity_class: Optional[str] = None,
) -> ExtractedFact:
    """Construct an ExtractedFact with provenance inherited from the artifact."""
    return ExtractedFact(
        fact_id=make_fact_id(artifact.artifact_id, index),
        artifact_id=artifact.artifact_id,
        chunk_id=chunk_id,
        span_start=span_start,
        span_end=span_end,
        source_text_snippet=source_text_snippet,
        fact_category=fact_category,
        continuity_class=continuity_class or default_continuity_class(fact_category),
        evidence_role=artifact.evidence_role,
        subject=subject,
        predicate=predicate,
        value=value,
        raw_claim=raw_claim,
        confidence=confidence or artifact.default_confidence,
        confidence_rationale=confidence_rationale,
        extractor_version=CONTRACT_VERSION,
        extracted_at=datetime.datetime.utcnow(),
    )
