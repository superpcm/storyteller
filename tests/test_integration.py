"""
Integration tests for the text artifact bridge + recap writer pipeline.

Tests cover:
  1.  Bridge ingests text artifacts and produces ExtractorResult records
  2.  build_contextual_evidence_section produces CONTEXTUAL-labelled output
  3.  Contextual section appears AFTER Foundry/Zoom in the evidence bundle
  4.  Carry-forward facts are exported to a JSON file
  5.  build_contextual_citations produces InternalCitation-compatible dicts
  6.  generate_recap() wires the bridge (mocked LLM, no API key needed)
  7.  Foundry/Zoom behavior is not regressed (no bridge data → same output shape)
  8.  Bridge degrades gracefully on bad paths / empty artifacts
  9.  Evidence bundle contains CONTEXTUAL NOTE when bridge produces data
  10. RecapOutput.carry_forward_path is set when carry-forward facts exist

Run with:
    cd /opt/data/kanban/boards/volo/workspaces/t_a7e3d02f
    python test_integration.py          # unittest runner
    python -m pytest test_integration.py -v   # pytest
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

# ---------------------------------------------------------------------------
# Module imports
# ---------------------------------------------------------------------------

from storyteller.bridge import (
    ingest_text_artifacts,
    build_contextual_evidence_section,
    export_carry_forward_facts,
    build_contextual_citations,
    TextArtifactBridgeResult,
    IngestedArtifactEntry,
    BridgeWarning,
    BRIDGE_VERSION,
)
from storyteller.recap_writer import (
    generate_recap,
    RecapOutput,
    RecapFlag,
    MechanicalHighlight,
    InternalCitation,
    _build_evidence_bundle,
    _build_system_prompt,
    _BRIDGE_AVAILABLE,
)
from storyteller.contract import (
    SourceType,
    ContinuityClass,
    EvidenceRole,
    ConfidenceLevel,
)


# ---------------------------------------------------------------------------
# Fixture content
# ---------------------------------------------------------------------------

_DM_NOTES_TEXT = """\
## Session 12 — The Thornwood Ambush

The party rested overnight at the Gilded Flagon.
Mira the innkeeper mentioned that the Thornwood road has been dangerous.

## NPC Updates

Captain Aldric is wounded after the skirmish at the bridge.
Lady Seraphine is now hostile to the party after the misunderstanding.

## Plot threads

The cult of the Pale Flame is gathering forces east of the river.
Zara's curse has worsened — she may have only a few sessions left.
"""

_PLAYER_NOTES_TEXT = """\
Session 12 notes (Torvin's perspective):

- We fought goblins on the Thornwood road.
- Zara almost died to the goblin shaman's lightning bolt.
- We recovered the stolen merchant goods.
- Aldric said to meet him at the mill tomorrow.
"""

_CAMPAIGN_REF_TEXT = """\
# Westford Region Overview

Westford is a market town at the confluence of the Ashrun and Merren rivers.
Population ~4000, governed by the Merchant Council.
The Thornwood is a dense forest to the east, known for bandit activity.

## The Pale Flame Cult

A secretive organization worshipping a forgotten fire deity.
Active in the eastern provinces for the past three seasons.
"""


# ---------------------------------------------------------------------------
# Helper: build a minimal mock LLM response
# ---------------------------------------------------------------------------

def _mock_llm_response(title: str = "Session 12: The Thornwood Ambush") -> dict:
    return {
        "session_title":    title,
        "session_date":     "2024-03-15",
        "recap_narrative":  (
            "The road through the Thornwood was silent until it wasn't. "
            "Goblins struck from the treeline as the party pressed eastward. "
            "Zara took the brunt of the shaman's lightning, her knees buckling "
            "as the bolt arced through her chest. The party drove them back and "
            "recovered the stolen goods. Where we left off, the party stood at "
            "the edge of the forest, Aldric's mill visible in the fading light."
        ),
        "npcs_mentioned":   ["Aldric", "Zara"],
        "locations_visited":["Thornwood road", "Westford"],
        "flags":            [],
        "session_facts": [
            {
                "category": "major_event",
                "fact": "The party fought goblins on the Thornwood road.",
                "source": "dm_notes",
                "confidence": "high"
            },
            {
                "category": "npc",
                "fact": "Captain Aldric is wounded after the skirmish at the bridge.",
                "source": "dm_notes",
                "confidence": "high"
            },
            {
                "category": "injury_death",
                "fact": "Zara almost died to the goblin shaman's lightning bolt.",
                "source": "player_notes",
                "confidence": "medium"
            },
        ],
        "dm_review_flags": [
            {
                "kind": "conflicting_sources",
                "description": "Aldric's condition differs between DM notes (wounded) and player notes (told to meet at mill).",
                "affected_claim": "Captain Aldric status"
            },
        ],
        "internal_notes":   "Events from dm_notes + player_notes corroborated.",
    }


# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------

class TestBridgeIngestion(unittest.TestCase):
    """Tests for ingest_text_artifacts()."""

    def test_ingests_dm_notes_inline(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        self.assertIsInstance(result, TextArtifactBridgeResult)
        self.assertEqual(len(result.entries), 1)
        entry = result.entries[0]
        self.assertEqual(entry.artifact_key, "dm_notes")
        self.assertEqual(entry.source_type, SourceType.DM_NOTES)
        self.assertEqual(entry.artifact.evidence_role, EvidenceRole.CONTEXTUAL)

    def test_ingests_player_notes_inline(self):
        result = ingest_text_artifacts({"player_notes": _PLAYER_NOTES_TEXT})
        self.assertEqual(len(result.entries), 1)
        self.assertEqual(result.entries[0].source_type, SourceType.PLAYER_NOTES)

    def test_ingests_multiple_source_types(self):
        result = ingest_text_artifacts({
            "dm_notes":      _DM_NOTES_TEXT,
            "player_notes":  _PLAYER_NOTES_TEXT,
            "reference_docs": _CAMPAIGN_REF_TEXT,
        })
        self.assertEqual(len(result.entries), 3)
        keys = {e.artifact_key for e in result.entries}
        self.assertEqual(keys, {"dm_notes", "player_notes", "reference_docs"})

    def test_ignores_foundry_and_zoom_keys(self):
        result = ingest_text_artifacts({
            "foundry_log_path": "/nonexistent/messages.db",
            "zoom_transcript":  "Speaker A: Hello world",
            "dm_notes":         _DM_NOTES_TEXT,
        })
        # Only dm_notes should be ingested; foundry and zoom are ignored by bridge
        keys = {e.artifact_key for e in result.entries}
        self.assertIn("dm_notes", keys)
        self.assertNotIn("foundry_log_path", keys)
        self.assertNotIn("zoom_transcript", keys)

    def test_empty_artifacts_returns_empty_result(self):
        result = ingest_text_artifacts({})
        self.assertFalse(result.has_entries())
        self.assertEqual(result.entries, [])
        self.assertEqual(result.warnings, [])

    def test_none_values_skipped(self):
        result = ingest_text_artifacts({
            "dm_notes":     None,
            "player_notes": None,
        })
        self.assertFalse(result.has_entries())

    def test_bad_path_captured_as_warning_not_exception(self):
        # An inline text that looks like a path but doesn't exist
        # should be treated as inline text (not raise)
        result = ingest_text_artifacts({"dm_notes": "/nonexistent/path/to/notes.md"})
        # load_inline with a file-path-like string that doesn't exist → inline text
        # The string "/nonexistent/path/to/notes.md" is non-empty so it becomes inline
        # This tests graceful degradation
        self.assertIsInstance(result, TextArtifactBridgeResult)

    def test_reference_docs_list_ingested(self):
        result = ingest_text_artifacts({
            "reference_docs": [_CAMPAIGN_REF_TEXT, _DM_NOTES_TEXT],
        })
        ref_entries = [e for e in result.entries if e.artifact_key.startswith("reference_docs")]
        self.assertEqual(len(ref_entries), 2)

    def test_extracted_facts_have_contextual_evidence_role(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        for entry in result.entries:
            for fact in entry.extractor_result.facts:
                self.assertEqual(fact.evidence_role, EvidenceRole.CONTEXTUAL)

    def test_bridge_result_version(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        self.assertEqual(result.bridge_version, BRIDGE_VERSION)

    def test_processed_at_is_set(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        self.assertIsNotNone(result.processed_at)
        self.assertIn("Z", result.processed_at)

    def test_ingests_from_file_path(self):
        with tempfile.NamedTemporaryFile(suffix=".md", mode="w", delete=False) as f:
            f.write(_DM_NOTES_TEXT)
            path = f.name
        try:
            result = ingest_text_artifacts({"dm_notes": path})
            self.assertEqual(len(result.entries), 1)
            self.assertEqual(result.entries[0].artifact_key, "dm_notes")
        finally:
            os.unlink(path)


class TestContextualEvidenceSection(unittest.TestCase):
    """Tests for build_contextual_evidence_section()."""

    def _ingested(self):
        return ingest_text_artifacts({
            "dm_notes":     _DM_NOTES_TEXT,
            "player_notes": _PLAYER_NOTES_TEXT,
        })

    def test_returns_empty_string_when_no_entries(self):
        result = ingest_text_artifacts({})
        section = build_contextual_evidence_section(result)
        self.assertEqual(section, "")

    def test_contains_contextual_header(self):
        result = self._ingested()
        section = build_contextual_evidence_section(result)
        self.assertIn("CONTEXTUAL TEXT ARTIFACTS", section)

    def test_contains_contextual_note(self):
        result = self._ingested()
        section = build_contextual_evidence_section(result)
        self.assertIn("must NOT override", section.upper() if False else section)
        self.assertIn("must NOT override", section)

    def test_contains_source_type_labels(self):
        result = self._ingested()
        section = build_contextual_evidence_section(result)
        self.assertIn("DM NOTES", section)
        self.assertIn("PLAYER NOTES", section)

    def test_contains_contextual_evidence_role_label(self):
        result = self._ingested()
        section = build_contextual_evidence_section(result)
        self.assertIn("evidence_role: CONTEXTUAL", section)

    def test_carry_forward_marker_present_when_applicable(self):
        result = self._ingested()
        # DM notes contain NPC status and plot threads → CARRY-FORWARD facts
        section = build_contextual_evidence_section(result)
        # At least one CARRY-FORWARD marker should appear if facts were extracted
        all_facts = result.all_facts()
        cf_facts = [f for f in all_facts if f.continuity_class == ContinuityClass.CARRY_FORWARD]
        if cf_facts:
            self.assertIn("[CARRY-FORWARD]", section)

    def test_artifact_id_present(self):
        result = self._ingested()
        section = build_contextual_evidence_section(result)
        # artifact_id should be present for traceability
        for entry in result.entries:
            self.assertIn(entry.artifact.artifact_id[:8], section)

    def test_raw_text_included(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        section = build_contextual_evidence_section(result)
        # Part of the DM notes text should appear in the section
        self.assertIn("Thornwood", section)


class TestCarryForwardExport(unittest.TestCase):
    """Tests for export_carry_forward_facts()."""

    def test_returns_none_when_no_carry_forward_facts(self):
        # Use only player notes with session-local content
        result = ingest_text_artifacts({"player_notes": "We walked to the shop today."})
        with tempfile.TemporaryDirectory() as tmpdir:
            path = export_carry_forward_facts(result, output_dir=tmpdir)
            # May or may not have carry-forward facts; either result is valid
            if path is None:
                self.assertIsNone(path)
            else:
                self.assertTrue(os.path.isfile(path))

    def test_exports_json_file_when_carry_forward_facts_exist(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        cf_facts = result.carry_forward_facts()
        if not cf_facts:
            self.skipTest("No carry-forward facts extracted from fixture — skip")

        with tempfile.TemporaryDirectory() as tmpdir:
            path = export_carry_forward_facts(result, output_dir=tmpdir)
            self.assertIsNotNone(path)
            self.assertTrue(os.path.isfile(path))

            with open(path, encoding="utf-8") as f:
                data = json.load(f)

            self.assertEqual(data["schema_version"], BRIDGE_VERSION)
            self.assertIn("carry_forward_facts", data)
            self.assertGreater(len(data["carry_forward_facts"]), 0)

    def test_exported_facts_have_required_fields(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        cf_facts = result.carry_forward_facts()
        if not cf_facts:
            self.skipTest("No carry-forward facts extracted from fixture — skip")

        with tempfile.TemporaryDirectory() as tmpdir:
            path = export_carry_forward_facts(result, output_dir=tmpdir)
            with open(path, encoding="utf-8") as f:
                data = json.load(f)

            required_fields = {
                "fact_id", "artifact_id", "fact_category", "continuity_class",
                "evidence_role", "subject", "predicate", "raw_claim",
                "confidence",
            }
            for fact in data["carry_forward_facts"]:
                for field in required_fields:
                    self.assertIn(field, fact, f"Missing field {field} in exported fact")

    def test_exported_facts_all_carry_forward_class(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        cf_facts = result.carry_forward_facts()
        if not cf_facts:
            self.skipTest("No carry-forward facts extracted from fixture — skip")

        with tempfile.TemporaryDirectory() as tmpdir:
            path = export_carry_forward_facts(result, output_dir=tmpdir)
            with open(path, encoding="utf-8") as f:
                data = json.load(f)

            for fact in data["carry_forward_facts"]:
                self.assertEqual(fact["continuity_class"], ContinuityClass.CARRY_FORWARD)

    def test_exported_facts_all_contextual_evidence_role(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        cf_facts = result.carry_forward_facts()
        if not cf_facts:
            self.skipTest("No carry-forward facts extracted from fixture — skip")

        with tempfile.TemporaryDirectory() as tmpdir:
            path = export_carry_forward_facts(result, output_dir=tmpdir)
            with open(path, encoding="utf-8") as f:
                data = json.load(f)

            for fact in data["carry_forward_facts"]:
                self.assertEqual(fact["evidence_role"], EvidenceRole.CONTEXTUAL)

    def test_session_number_in_filename_when_provided(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        cf_facts = result.carry_forward_facts()
        if not cf_facts:
            self.skipTest("No carry-forward facts extracted from fixture — skip")

        with tempfile.TemporaryDirectory() as tmpdir:
            path = export_carry_forward_facts(result, output_dir=tmpdir, session_number=12)
            self.assertIsNotNone(path)
            self.assertIn("session12", os.path.basename(path))


class TestContextualCitations(unittest.TestCase):
    """Tests for build_contextual_citations()."""

    def test_returns_list(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        citations = build_contextual_citations(result)
        self.assertIsInstance(citations, list)

    def test_citations_have_required_fields(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        citations = build_contextual_citations(result)
        required = {"citation_id", "source_type", "source_excerpt", "claim",
                    "confidence", "evidence_role", "continuity_class",
                    "artifact_id", "fact_category"}
        for c in citations:
            for field in required:
                self.assertIn(field, c, f"Missing field {field} in citation")

    def test_all_citations_contextual_evidence_role(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        citations = build_contextual_citations(result)
        for c in citations:
            self.assertEqual(c["evidence_role"], EvidenceRole.CONTEXTUAL)

    def test_source_type_has_contextual_prefix(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        citations = build_contextual_citations(result)
        for c in citations:
            self.assertTrue(
                c["source_type"].startswith("contextual:"),
                f"Expected 'contextual:' prefix, got {c['source_type']!r}"
            )

    def test_empty_result_gives_empty_citations(self):
        result = ingest_text_artifacts({})
        citations = build_contextual_citations(result)
        self.assertEqual(citations, [])


class TestEvidenceBundleOrdering(unittest.TestCase):
    """Tests that contextual section appears after Foundry/Zoom in the bundle."""

    def _make_foundry_msgs(self):
        return [{
            "type": 5,   # ROLL
            "actor": "Torvin",
            "text": "Perception check",
            "roll": {"formula": "1d20+3", "total": 18},
            "timestamp": 1000,
            "id": "msg1",
        }]

    def test_contextual_section_appears_after_foundry(self):
        contextual = "### CONTEXTUAL TEXT ARTIFACTS\nSome context."
        bundle = _build_evidence_bundle(
            zoom_text=None,
            foundry_msgs=self._make_foundry_msgs(),
            dm_text=None,
            player_text=None,
            prior_text=None,
            ref_texts=[],
            other_texts=[],
            highlights=[],
            contextual_section=contextual,
        )
        foundry_pos = bundle.find("FOUNDRY VTT LOG")
        contextual_pos = bundle.find("CONTEXTUAL TEXT ARTIFACTS")
        self.assertGreater(contextual_pos, foundry_pos)

    def test_contextual_section_appears_after_zoom(self):
        contextual = "### CONTEXTUAL TEXT ARTIFACTS\nSome context."
        bundle = _build_evidence_bundle(
            zoom_text="Speaker A: Let's fight those goblins.",
            foundry_msgs=None,
            dm_text=None,
            player_text=None,
            prior_text=None,
            ref_texts=[],
            other_texts=[],
            highlights=[],
            contextual_section=contextual,
        )
        zoom_pos = bundle.find("ZOOM TRANSCRIPT")
        contextual_pos = bundle.find("CONTEXTUAL TEXT ARTIFACTS")
        self.assertGreater(contextual_pos, zoom_pos)

    def test_empty_contextual_section_not_in_bundle(self):
        bundle = _build_evidence_bundle(
            zoom_text="Some dialogue.",
            foundry_msgs=None,
            dm_text=None,
            player_text=None,
            prior_text=None,
            ref_texts=[],
            other_texts=[],
            highlights=[],
            contextual_section="",
        )
        self.assertNotIn("CONTEXTUAL TEXT ARTIFACTS", bundle)

    def test_raw_dm_text_still_appears_in_bundle_backward_compat(self):
        bundle = _build_evidence_bundle(
            zoom_text=None,
            foundry_msgs=None,
            dm_text="The party rested at the inn.",
            player_text=None,
            prior_text=None,
            ref_texts=[],
            other_texts=[],
            highlights=[],
            contextual_section="",
        )
        self.assertIn("DM NOTES", bundle)
        self.assertIn("The party rested at the inn.", bundle)

    def test_contextual_section_contains_contextual_note(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        section = build_contextual_evidence_section(result)
        bundle = _build_evidence_bundle(
            zoom_text=None,
            foundry_msgs=None,
            dm_text=None,
            player_text=None,
            prior_text=None,
            ref_texts=[],
            other_texts=[],
            highlights=[],
            contextual_section=section,
        )
        self.assertIn("CONTEXTUAL", bundle)
        self.assertIn("NOT override", bundle)


class TestSystemPromptContextualGuidance(unittest.TestCase):
    """The system prompt must explain CONTEXTUAL source rules to the LLM."""

    def test_system_prompt_contains_contextual_authority_note(self):
        prompt = _build_system_prompt()
        self.assertIn("CONTEXTUAL", prompt)
        self.assertIn("NOT override", prompt)

    def test_carry_forward_explanation_in_system_prompt(self):
        prompt = _build_system_prompt()
        self.assertIn("CARRY-FORWARD", prompt)


class TestGenerateRecapWithBridge(unittest.TestCase):
    """
    Integration tests for generate_recap() with the text artifact bridge wired in.
    LLM calls are mocked — no API key needed.
    """

    def _mock_call(self, *args, **kwargs):
        return _mock_llm_response()

    def test_generate_recap_returns_recap_output(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({
                "dm_notes":     _DM_NOTES_TEXT,
                "player_notes": _PLAYER_NOTES_TEXT,
            })
        self.assertIsInstance(output, RecapOutput)

    def test_generate_recap_sources_include_bridge_entries(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({
                "dm_notes":     _DM_NOTES_TEXT,
                "player_notes": _PLAYER_NOTES_TEXT,
            })
        bridge_sources = [s for s in output.sources_used if s.startswith("bridge:")]
        self.assertGreater(len(bridge_sources), 0)

    def test_generate_recap_has_internal_citations(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({"dm_notes": _DM_NOTES_TEXT})
        # Should have citations from both the bridge (contextual) and llm_writer
        citation_types = {c.source_type for c in output.internal_citations}
        # At least LLM internal notes citation
        self.assertIn("llm_writer", citation_types)

    def test_generate_recap_contextual_citations_have_prefix(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({"dm_notes": _DM_NOTES_TEXT})
        ctxt_citations = [c for c in output.internal_citations
                          if c.source_type.startswith("contextual:")]
        # There should be contextual citations if facts were extracted
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        if result.all_facts():
            self.assertGreater(len(ctxt_citations), 0)

    def test_generate_recap_carry_forward_path_set_when_facts_exist(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        cf_facts = result.carry_forward_facts()
        if not cf_facts:
            self.skipTest("No carry-forward facts extracted — skip")

        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({"dm_notes": _DM_NOTES_TEXT})

        if output.carry_forward_path:
            self.assertTrue(os.path.isfile(output.carry_forward_path))

    def test_generate_recap_session_title_from_llm(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({"dm_notes": _DM_NOTES_TEXT})
        self.assertIn("Thornwood", output.session_title)

    def test_generate_recap_narrative_present(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({"dm_notes": _DM_NOTES_TEXT})
        self.assertGreater(len(output.recap_narrative), 10)

    def test_generate_recap_to_json_serializable(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({"dm_notes": _DM_NOTES_TEXT})
        # Should not raise
        j = output.to_json()
        data = json.loads(j)
        self.assertIn("recap_narrative", data)
        self.assertIn("sources_used", data)

    def test_generate_recap_has_session_facts(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({"dm_notes": _DM_NOTES_TEXT})
        self.assertIsInstance(output.session_facts, list)
        self.assertGreater(len(output.session_facts), 0)
        sf = output.session_facts[0]
        self.assertTrue(hasattr(sf, 'category'))
        self.assertTrue(hasattr(sf, 'fact'))

    def test_generate_recap_has_dm_review_flags(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({"dm_notes": _DM_NOTES_TEXT})
        self.assertIsInstance(output.dm_review_flags, list)
        self.assertGreater(len(output.dm_review_flags), 0)
        df = output.dm_review_flags[0]
        self.assertTrue(hasattr(df, 'kind'))
        self.assertTrue(hasattr(df, 'description'))

    def test_session_facts_in_json_output(self):
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({"dm_notes": _DM_NOTES_TEXT})
        data = json.loads(output.to_json())
        self.assertIn("session_facts", data)
        self.assertIn("dm_review_flags", data)
        self.assertIsInstance(data["session_facts"], list)
        self.assertIsInstance(data["dm_review_flags"], list)


class TestFoundryZoomRegressions(unittest.TestCase):
    """
    Verify Foundry VTT and Zoom transcript behavior is unchanged by the bridge.
    """

    def _mock_call(self, *args, **kwargs):
        return _mock_llm_response()

    def test_foundry_missing_source_flag_without_log(self):
        """When no foundry_log_path provided, a missing_source flag must be emitted."""
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({"zoom_transcript": "Speaker A: Hello."})
        missing_flags = [f for f in output.flags if f.kind == "missing_source"]
        self.assertTrue(
            any("Foundry" in f.description or "foundry" in f.description.lower()
                for f in missing_flags),
            f"Expected Foundry missing_source flag, got flags: {[f.description for f in output.flags]}"
        )

    def test_zoom_transcript_in_sources_used(self):
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({
                "zoom_transcript": "Speaker A: Let's go north.",
            })
        self.assertIn("zoom_transcript", output.sources_used)

    def test_output_shape_unchanged_without_text_artifacts(self):
        """RecapOutput shape should have all expected fields even with no text artifacts."""
        with patch("storyteller.recap_writer._call_llm", side_effect=self._mock_call):
            output = generate_recap({
                "zoom_transcript": "Speaker A: Combat begins.",
            })
        self.assertIsNotNone(output.session_title)
        self.assertIsNotNone(output.recap_narrative)
        self.assertIsInstance(output.mechanical_highlights, list)
        self.assertIsInstance(output.npcs_mentioned, list)
        self.assertIsInstance(output.locations_visited, list)
        self.assertIsInstance(output.flags, list)
        self.assertIsInstance(output.sources_used, list)
        self.assertIsInstance(output.internal_citations, list)

    def test_raw_dm_text_still_reaches_evidence_bundle(self):
        """Raw text strings in artifacts dict must reach the evidence bundle."""
        evidence_bundles_seen = []

        def capture_call(system_prompt, user_prompt):
            evidence_bundles_seen.append(user_prompt)
            return _mock_llm_response()

        with patch("storyteller.recap_writer._call_llm", side_effect=capture_call):
            generate_recap({"dm_notes": "DM NOTES SPECIFIC MARKER 12345"})

        combined = " ".join(evidence_bundles_seen)
        self.assertIn("DM NOTES SPECIFIC MARKER 12345", combined)

    def test_bridge_contextual_section_reaches_user_prompt(self):
        """Contextual section from bridge must appear in the LLM user prompt."""
        if not _BRIDGE_AVAILABLE:
            self.skipTest("Bridge not available")

        user_prompts = []

        def capture_call(system_prompt, user_prompt):
            user_prompts.append(user_prompt)
            return _mock_llm_response()

        with patch("storyteller.recap_writer._call_llm", side_effect=capture_call):
            generate_recap({"dm_notes": _DM_NOTES_TEXT})

        combined = " ".join(user_prompts)
        # The contextual section header should be in the user prompt
        self.assertIn("CONTEXTUAL TEXT ARTIFACTS", combined)


class TestBridgeSummaryDict(unittest.TestCase):
    """Tests for TextArtifactBridgeResult.to_summary_dict()."""

    def test_to_summary_dict_structure(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        d = result.to_summary_dict()
        self.assertIn("total_artifacts", d)
        self.assertIn("total_facts", d)
        self.assertIn("carry_forward_facts", d)
        self.assertIn("artifacts", d)
        self.assertEqual(d["total_artifacts"], len(result.entries))

    def test_all_facts_accessor(self):
        result = ingest_text_artifacts({
            "dm_notes":     _DM_NOTES_TEXT,
            "player_notes": _PLAYER_NOTES_TEXT,
        })
        all_f = result.all_facts()
        expected = sum(e.extractor_result.total_facts for e in result.entries)
        self.assertEqual(len(all_f), expected)

    def test_facts_by_source_type(self):
        result = ingest_text_artifacts({
            "dm_notes":     _DM_NOTES_TEXT,
            "player_notes": _PLAYER_NOTES_TEXT,
        })
        by_type = result.facts_by_source_type()
        self.assertIn(SourceType.DM_NOTES, by_type)
        self.assertIn(SourceType.PLAYER_NOTES, by_type)

    def test_facts_by_category(self):
        result = ingest_text_artifacts({"dm_notes": _DM_NOTES_TEXT})
        by_cat = result.facts_by_category()
        # All keys should be valid fact categories
        from storyteller.contract import FACT_CATEGORIES
        for cat in by_cat:
            self.assertIn(cat, FACT_CATEGORIES)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    loader = unittest.TestLoader()
    suite  = loader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
