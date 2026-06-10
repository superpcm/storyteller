"""
Text Artifact Bridge — v1.0
============================
Integrates the text artifact ingestion + extraction pipeline (loaders.py,
extractor.py) into the recap-generation workflow.

This bridge sits between the artifact dict that generate_recap() accepts and
the evidence bundle passed to the LLM.  It:

  1. Routes text sources (dm_notes, player_notes, prior_summary,
     reference_docs, miscellaneous) through the loader → chunker → extractor
     pipeline, producing TextArtifact and ExtractedFact records.

  2. Builds a contextual evidence section clearly labelled as
     CONTEXTUAL/supporting — text artifacts must NOT override or shadow
     Zoom transcript or Foundry VTT evidence.

  3. Exports carry-forward facts (npc_status, pc_condition, plot_thread,
     continuity_note, injury_or_death, relationship_change) to a JSON file
     so future sessions can load them as reference context.

  4. Surfaces provenance (artifact_id, source_type, confidence) on every
     fact added to the evidence bundle so the LLM and later QA steps can
     distinguish source authority.

Public API
----------
    from text_artifact_bridge import (
        ingest_text_artifacts,
        build_contextual_evidence_section,
        export_carry_forward_facts,
        TextArtifactBridgeResult,
    )

    result = ingest_text_artifacts(artifacts_dict)
    contextual_section = build_contextual_evidence_section(result)
    carry_forward_path = export_carry_forward_facts(result, output_dir="/tmp")

SOURCE TYPE ROUTING
-------------------
    artifacts key        → SourceType constant
    "dm_notes"           → SourceType.DM_NOTES
    "player_notes"       → SourceType.PLAYER_NOTES
    "prior_summary"      → SourceType.SESSION_SUMMARY
    "reference_docs"     → SourceType.CAMPAIGN_REFERENCE
    "other"              → SourceType.MISCELLANEOUS

All extracted facts carry evidence_role=CONTEXTUAL (enforced by contract).
Zoom transcript and Foundry VTT logs are NOT touched by this module.
"""
from __future__ import annotations

import json
import os
import datetime
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from storyteller.contract import (
    TextArtifact,
    TextChunk,
    ExtractedFact,
    SourceType,
    ConfidenceLevel,
    ContinuityClass,
    EvidenceRole,
    TextArtifactLoadError,
    CONTRACT_VERSION,
)
from storyteller.loaders import load_file, load_inline, batch_load
from storyteller.extractor import chunk_artifact, extract_facts, ExtractorResult

BRIDGE_VERSION = "1.0"


# ---------------------------------------------------------------------------
# Source type mapping from recap_writer artifact keys → SourceType constants
# ---------------------------------------------------------------------------

_ARTIFACT_KEY_TO_SOURCE_TYPE: Dict[str, str] = {
    "dm_notes":      SourceType.DM_NOTES,
    "player_notes":  SourceType.PLAYER_NOTES,
    "prior_summary": SourceType.SESSION_SUMMARY,
    "reference_docs":SourceType.CAMPAIGN_REFERENCE,
    "other":         SourceType.MISCELLANEOUS,
}

# Keys that may hold a single value OR a list of values
_LIST_KEYS = {"reference_docs", "other"}


# ---------------------------------------------------------------------------
# Output dataclasses
# ---------------------------------------------------------------------------

@dataclass
class IngestedArtifactEntry:
    """One successfully ingested text artifact with its extracted facts."""
    artifact_key: str          # The key from the original artifacts dict
    source_type: str           # SourceType constant
    artifact: TextArtifact
    chunks: List[TextChunk]
    extractor_result: ExtractorResult
    load_warnings: List[str]   # Warnings from loader or extractor


@dataclass
class BridgeWarning:
    """A non-fatal problem encountered during ingestion."""
    artifact_key: str
    source_type: str
    message: str
    path: Optional[str] = None


@dataclass
class TextArtifactBridgeResult:
    """
    Full output of ingest_text_artifacts().

    Contains all successfully ingested artifacts, any warnings, and
    convenience accessors for carry-forward facts and per-source groupings.
    """
    entries: List[IngestedArtifactEntry] = field(default_factory=list)
    warnings: List[BridgeWarning]        = field(default_factory=list)
    bridge_version: str                  = BRIDGE_VERSION
    processed_at: Optional[str]          = None   # ISO timestamp

    # --- Convenience accessors ---

    def all_facts(self) -> List[ExtractedFact]:
        """All ExtractedFact records from all ingested artifacts."""
        facts: List[ExtractedFact] = []
        for entry in self.entries:
            facts.extend(entry.extractor_result.facts)
        return facts

    def carry_forward_facts(self) -> List[ExtractedFact]:
        """Facts whose continuity_class is CARRY_FORWARD."""
        return [f for f in self.all_facts()
                if f.continuity_class == ContinuityClass.CARRY_FORWARD]

    def facts_by_source_type(self) -> Dict[str, List[ExtractedFact]]:
        """Group all facts by source_type string."""
        grouped: Dict[str, List[ExtractedFact]] = {}
        for entry in self.entries:
            grouped.setdefault(entry.source_type, []).extend(
                entry.extractor_result.facts
            )
        return grouped

    def facts_by_category(self) -> Dict[str, List[ExtractedFact]]:
        """Group all facts by fact_category."""
        grouped: Dict[str, List[ExtractedFact]] = {}
        for f in self.all_facts():
            grouped.setdefault(f.fact_category, []).append(f)
        return grouped

    def has_entries(self) -> bool:
        return bool(self.entries)

    def to_summary_dict(self) -> dict:
        """Compact JSON-safe summary for logging / debugging."""
        return {
            "bridge_version": self.bridge_version,
            "processed_at": self.processed_at,
            "total_artifacts": len(self.entries),
            "total_facts": len(self.all_facts()),
            "carry_forward_facts": len(self.carry_forward_facts()),
            "warnings": len(self.warnings),
            "artifacts": [
                {
                    "key": e.artifact_key,
                    "source_type": e.source_type,
                    "artifact_id": e.artifact.artifact_id,
                    "title": e.artifact.title,
                    "chunks": len(e.chunks),
                    "facts": e.extractor_result.total_facts,
                    "carry_forward": sum(
                        1 for f in e.extractor_result.facts
                        if f.continuity_class == ContinuityClass.CARRY_FORWARD
                    ),
                }
                for e in self.entries
            ],
            "warning_messages": [
                {"key": w.artifact_key, "message": w.message}
                for w in self.warnings
            ],
        }


# ---------------------------------------------------------------------------
# Core ingestion function
# ---------------------------------------------------------------------------

def _coerce_to_list(val: Any) -> List[Any]:
    """Normalize a single value or list to a list, filtering None/empty."""
    if val is None:
        return []
    if isinstance(val, list):
        return [v for v in val if v]
    return [val]


def ingest_text_artifacts(
    artifacts: Dict[str, Any],
    *,
    session_number: Optional[int] = None,
    session_date: Optional[datetime.date] = None,
) -> TextArtifactBridgeResult:
    """
    Ingest all text artifact paths/content from the recap artifacts dict
    through the loader → chunker → extractor pipeline.

    Parameters
    ----------
    artifacts : dict
        The same dict passed to generate_recap(). Keys handled here:
        "dm_notes", "player_notes", "prior_summary", "reference_docs", "other".
        Zoom transcript and Foundry log keys are silently ignored.

    session_number : int | None
        Optional session number hint; passed to the loader for artifacts
        that cannot determine it from filename heuristics.

    session_date : date | None
        Optional session date hint for the same reason.

    Returns
    -------
    TextArtifactBridgeResult
        All successfully loaded artifacts, extracted facts, and any warnings.
        Never raises — loader errors are captured as BridgeWarning entries.
    """
    entries: List[IngestedArtifactEntry] = []
    warnings: List[BridgeWarning] = []

    for artifact_key, source_type in _ARTIFACT_KEY_TO_SOURCE_TYPE.items():
        raw_values = _coerce_to_list(artifacts.get(artifact_key))
        if not raw_values:
            continue

        for idx, value in enumerate(raw_values):
            # Build a human-readable title for inline content
            if len(raw_values) > 1:
                title = f"{artifact_key}_{idx + 1}"
            else:
                title = artifact_key

            try:
                artifact, chunks = _load_one(
                    value=value,
                    source_type=source_type,
                    title=title,
                    session_number=session_number,
                    session_date=session_date,
                )
            except TextArtifactLoadError as exc:
                warnings.append(BridgeWarning(
                    artifact_key=artifact_key,
                    source_type=source_type,
                    message=f"Load failed: {exc}",
                    path=value if isinstance(value, str) else None,
                ))
                continue
            except Exception as exc:   # pragma: no cover
                warnings.append(BridgeWarning(
                    artifact_key=artifact_key,
                    source_type=source_type,
                    message=f"Unexpected load error ({type(exc).__name__}): {exc}",
                    path=value if isinstance(value, str) else None,
                ))
                continue

            try:
                extractor_result = extract_facts(artifact, chunks)
            except Exception as exc:   # pragma: no cover
                warnings.append(BridgeWarning(
                    artifact_key=artifact_key,
                    source_type=source_type,
                    message=f"Extraction failed ({type(exc).__name__}): {exc}",
                    path=value if isinstance(value, str) else None,
                ))
                continue

            load_warnings = list(artifact.load_warnings) + list(extractor_result.warnings)

            entries.append(IngestedArtifactEntry(
                artifact_key=artifact_key,
                source_type=source_type,
                artifact=artifact,
                chunks=chunks,
                extractor_result=extractor_result,
                load_warnings=load_warnings,
            ))

    return TextArtifactBridgeResult(
        entries=entries,
        warnings=warnings,
        bridge_version=BRIDGE_VERSION,
        processed_at=datetime.datetime.utcnow().isoformat() + "Z",
    )


def _load_one(
    value: Any,
    source_type: str,
    title: str,
    session_number: Optional[int],
    session_date: Optional[datetime.date],
) -> Tuple[TextArtifact, List[TextChunk]]:
    """
    Load a single artifact value (file path or raw text) using the appropriate
    loader function.  Returns (TextArtifact, [TextChunk]).
    Raises TextArtifactLoadError on any load failure.
    """
    if not isinstance(value, str) or not value.strip():
        raise TextArtifactLoadError(
            f"{source_type}:{title} — value is not a non-empty string"
        )

    expanded = os.path.expanduser(value)
    if os.path.isfile(expanded):
        return load_file(
            path=expanded,
            source_type=source_type,
            session_number=session_number,
            session_date=session_date,
        )
    else:
        # Treat as inline text content
        return load_inline(
            text=value,
            title=title,
            source_type=source_type,
            session_number=session_number,
            session_date=session_date,
        )


# ---------------------------------------------------------------------------
# Contextual evidence section builder (for LLM prompt)
# ---------------------------------------------------------------------------

# Human-readable labels per source type
_SOURCE_TYPE_LABELS: Dict[str, str] = {
    SourceType.DM_NOTES:           "DM Notes",
    SourceType.PLAYER_NOTES:       "Player Notes",
    SourceType.SESSION_SUMMARY:    "Prior Session Summary",
    SourceType.CAMPAIGN_REFERENCE: "Campaign Reference",
    SourceType.MISCELLANEOUS:      "Miscellaneous Artifact",
}

# Confidence → plain-English authority note
_CONFIDENCE_NOTES: Dict[str, str] = {
    ConfidenceLevel.HIGH:    "high confidence",
    ConfidenceLevel.MEDIUM:  "medium confidence",
    ConfidenceLevel.LOW:     "low confidence — verify against session evidence",
    ConfidenceLevel.UNKNOWN: "unknown confidence — treat with caution",
}

# Continuity markers shown in the evidence section
_CONTINUITY_MARKERS: Dict[str, str] = {
    ContinuityClass.CARRY_FORWARD: "[CARRY-FORWARD]",
    ContinuityClass.SESSION_LOCAL: "[SESSION-LOCAL]",
}


def build_contextual_evidence_section(
    result: TextArtifactBridgeResult,
    *,
    max_chars_per_artifact: int = 2000,
    max_facts_per_artifact: int = 30,
) -> str:
    """
    Build a clearly-labelled contextual evidence section for the LLM prompt.

    The section:
    - Opens with a NOTE explaining that all content is CONTEXTUAL, not
      authoritative — Foundry VTT and Zoom transcript take precedence.
    - Lists each artifact with its source type and confidence.
    - Includes the extracted facts grouped by category.
    - Appends the raw artifact text (truncated) for open-ended context.

    Never raises.  Returns an empty string if result has no entries.

    Parameters
    ----------
    result : TextArtifactBridgeResult
    max_chars_per_artifact : int
        Character limit for the raw text excerpt per artifact.
    max_facts_per_artifact : int
        Maximum number of extracted facts to include per artifact.
    """
    if not result.has_entries():
        return ""

    lines: List[str] = []
    lines.append("### CONTEXTUAL TEXT ARTIFACTS")
    lines.append("")
    lines.append(
        "NOTE: All sources in this section are CONTEXTUAL — they provide background,"
        " clarification, and continuity information.  They must NOT override or"
        " contradict Foundry VTT mechanical facts or Zoom transcript dialogue."
        " When a contextual fact conflicts with a Foundry/Zoom fact, always prefer"
        " the Foundry/Zoom evidence and emit a 'contradictory' flag."
    )
    lines.append("")

    for entry in result.entries:
        art = entry.artifact
        label = _SOURCE_TYPE_LABELS.get(entry.source_type, entry.source_type)
        conf_note = _CONFIDENCE_NOTES.get(
            art.default_confidence,
            art.default_confidence,
        )

        lines.append(f"#### [{label.upper()}] {art.title}")
        lines.append(f"artifact_id: {art.artifact_id}")
        lines.append(f"evidence_role: CONTEXTUAL | confidence: {conf_note}")
        if art.session_number:
            lines.append(f"session_number: {art.session_number}")
        if art.session_date:
            lines.append(f"session_date: {art.session_date}")
        if art.author:
            lines.append(f"author: {art.author}")
        lines.append("")

        # Extracted facts grouped by category
        facts = entry.extractor_result.facts
        if facts:
            lines.append("**Extracted facts (CONTEXTUAL — do not use to override session evidence):**")
            by_cat: Dict[str, List[ExtractedFact]] = {}
            for f in facts[:max_facts_per_artifact]:
                by_cat.setdefault(f.fact_category, []).append(f)

            for category, cat_facts in by_cat.items():
                lines.append(f"  {category}:")
                for f in cat_facts:
                    marker = _CONTINUITY_MARKERS.get(f.continuity_class, "")
                    conf   = f.confidence
                    claim  = f.raw_claim.replace("\n", " ").strip()[:200]
                    lines.append(
                        f"    {marker} [{conf}] {claim}"
                        f"  (provenance: {art.artifact_id}/{f.chunk_id})"
                    )
            lines.append("")

        # Raw text excerpt
        raw_excerpt = art.normalized_text[:max_chars_per_artifact]
        if len(art.normalized_text) > max_chars_per_artifact:
            raw_excerpt += f"\n... [{len(art.normalized_text) - max_chars_per_artifact} chars truncated]"
        lines.append("**Full text (contextual background only):**")
        lines.append(raw_excerpt)
        lines.append("")

    # Warn about any ingestion failures
    if result.warnings:
        lines.append("**Ingestion warnings (some sources may be missing):**")
        for w in result.warnings:
            lines.append(f"  - [{w.artifact_key}] {w.message}")
        lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Carry-forward export
# ---------------------------------------------------------------------------

def export_carry_forward_facts(
    result: TextArtifactBridgeResult,
    *,
    output_dir: str = "/tmp",
    session_number: Optional[int] = None,
    filename_prefix: str = "carry_forward",
) -> Optional[str]:
    """
    Write carry-forward facts to a JSON file so future sessions can load
    them as campaign reference context.

    Facts with continuity_class == CARRY_FORWARD (npc_status, pc_condition,
    plot_thread, continuity_note, injury_or_death, relationship_change) are
    included.

    Parameters
    ----------
    result : TextArtifactBridgeResult
    output_dir : str
        Directory to write the JSON file.  Created if it does not exist.
    session_number : int | None
        Embedded in the output filename and payload when provided.
    filename_prefix : str
        Prefix for the output filename.

    Returns
    -------
    str | None
        Absolute path to the written file, or None if there were no
        carry-forward facts to export.
    """
    carry_forward = result.carry_forward_facts()
    if not carry_forward:
        return None

    os.makedirs(output_dir, exist_ok=True)

    ts = datetime.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    session_tag = f"_session{session_number}" if session_number else ""
    filename = f"{filename_prefix}{session_tag}_{ts}.json"
    output_path = os.path.join(output_dir, filename)

    payload = {
        "schema_version": BRIDGE_VERSION,
        "exported_at": datetime.datetime.utcnow().isoformat() + "Z",
        "session_number": session_number,
        "total_carry_forward_facts": len(carry_forward),
        "source_summary": result.to_summary_dict(),
        "carry_forward_facts": [],
    }

    for f in carry_forward:
        fd = {
            "fact_id":              f.fact_id,
            "artifact_id":          f.artifact_id,
            "fact_category":        f.fact_category,
            "continuity_class":     f.continuity_class,
            "evidence_role":        f.evidence_role,
            "subject":              f.subject,
            "predicate":            f.predicate,
            "value":                f.value,
            "raw_claim":            f.raw_claim,
            "confidence":           f.confidence,
            "confidence_rationale": f.confidence_rationale,
            "source_text_snippet":  f.source_text_snippet,
            "chunk_id":             f.chunk_id,
            "corroborating_artifact_ids": f.corroborating_artifact_ids,
            "contradicting_artifact_ids": f.contradicting_artifact_ids,
        }
        payload["carry_forward_facts"].append(fd)

    with open(output_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False, default=str)

    return output_path


# ---------------------------------------------------------------------------
# Build InternalCitation records from bridge result (for recap_writer)
# ---------------------------------------------------------------------------

def build_contextual_citations(
    result: TextArtifactBridgeResult,
) -> list:
    """
    Build a list of InternalCitation-compatible dicts for all extracted facts.
    These can be appended to the recap_writer's internal citations list to
    ensure QA traceability for contextual claims.

    Returns a list of dicts (rather than InternalCitation objects) to keep
    this module decoupled from recap_writer's dataclass imports.
    """
    citations = []
    for entry in result.entries:
        for f in entry.extractor_result.facts:
            citations.append({
                "citation_id":    f.fact_id,
                "source_type":    f"contextual:{entry.source_type}",
                "source_excerpt": (f.source_text_snippet or f.raw_claim)[:300],
                "claim":          f.raw_claim[:200],
                "confidence":     f.confidence,
                "evidence_role":  EvidenceRole.CONTEXTUAL,
                "continuity_class": f.continuity_class,
                "artifact_id":    f.artifact_id,
                "fact_category":  f.fact_category,
            })
    return citations
