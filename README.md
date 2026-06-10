# Text Artifact Bridge Integration — t_a7e3d02f

## Purpose

This workspace delivers the integration layer that wires the text artifact
ingestion pipeline (loaders.py, extractor.py) into the recap generation
workflow (recap_writer.py).

## Files

    text_artifact_bridge.py   Core bridge module — loader → extractor → evidence section
    recap_writer.py           Updated recap writer (v1.1) with bridge wired in
    test_integration.py       Integration test suite (55 tests, no API key needed)
    carry_forward/            Auto-created directory for exported carry-forward JSON files

## How the integration works

    generate_recap(artifacts)
        │
        ├─ 1. Foundry VTT log  → _load_foundry_messages()  [mechanical authority]
        ├─ 2. Zoom transcript  → _strip_vtt()               [dialogue authority]
        ├─ 3. Raw text fallback → _read_text()              [backward-compat]
        │
        ├─ 2b. Text Artifact Bridge (NEW)
        │       │
        │       ├─ ingest_text_artifacts()
        │       │   dm_notes, player_notes, prior_summary,
        │       │   reference_docs, other
        │       │     → loaders.load_file() / load_inline()
        │       │     → extractor.extract_facts()
        │       │     → TextArtifactBridgeResult
        │       │
        │       ├─ build_contextual_evidence_section()
        │       │   Structured CONTEXTUAL block for LLM prompt
        │       │   (labelled, carry-forward markers, provenance)
        │       │
        │       ├─ export_carry_forward_facts()
        │       │   JSON file with npc_status, pc_condition, plot_thread,
        │       │   continuity_note, injury_or_death, relationship_change facts
        │       │
        │       └─ build_contextual_citations()
        │           InternalCitation records for QA traceability
        │
        ├─ 3. _build_evidence_bundle()
        │       Foundry → Zoom → raw text → CONTEXTUAL SECTION (bridge)
        │
        └─ 4-7. LLM call + parse + guardrails + RecapOutput


## What "contextual" means

All text artifact sources (DM notes, player notes, summaries, reference docs,
misc) are labelled as CONTEXTUAL in the evidence bundle.  The LLM prompt
explicitly states:

  "These CONTEXTUAL sources must NOT override Foundry VTT mechanical facts
   (dice results, damage, conditions, spell effects) or Zoom transcript
   dialogue.  When a CONTEXTUAL fact conflicts with Foundry/Zoom evidence,
   always prefer the Foundry/Zoom source and emit a 'contradictory' flag."

[CARRY-FORWARD] facts (npc_status, pc_condition, plot_thread,
continuity_note, injury_or_death, relationship_change) are clearly marked
so the LLM treats them as established campaign continuity context.


## Carry-forward export

After each recap, carry-forward facts are exported to:
    <workspace>/carry_forward/carry_forward[_sessionN]_<timestamp>.json

This JSON can be loaded as a "reference_docs" artifact in the next session
to seed the recap with prior-session continuity context.


## Backward compatibility

- Passing raw text strings directly in the artifacts dict still works.
  The bridge handles both file paths and inline text via load_inline().
- When the bridge module is unavailable (ImportError), generate_recap()
  degrades gracefully to the v1.0 behavior (raw text only).
- Foundry VTT log and Zoom transcript handling is unchanged.


## Running the tests

    pip install -e .
    python -m pytest tests/ -v

or without pytest:

    python -m unittest tests/test_integration.py -v

No API key needed — all LLM calls are mocked.
Expected: 58 tests pass.


## Project structure

    storyteller/
    ├── pyproject.toml
    ├── README.md
    ├── src/
    │   └── storyteller/
    │       ├── __init__.py
    │       ├── bridge.py            Text artifact bridge — loader → extractor → evidence
    │       ├── contract.py          Shared data types (TextArtifact, ExtractedFact, …)
    │       ├── extractor.py         Chunk & extract facts from artifact text
    │       ├── loaders.py           Load files or inline text into TextArtifact records
    │       └── recap_writer.py      Narrative recap generator (v1.1 with bridge)
    ├── tests/
    │   └── test_integration.py      55 integration tests
    └── carry_forward/               Auto-created carry-forward JSON exports


## Dependencies

Standard library only (no third-party packages required).

## Origin

This package was extracted from the Hermes Agent kanban workspace
`t_a7e3d02f` plus sibling workspaces `t_67efd89f` (contract),
`t_1ea5c865` (loaders), and `t_ff156fcb` (extractor).
