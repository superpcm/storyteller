"""
Evidence-Grounded Campaign Recap Writer — v1.1
================================================
Narrative writing stage for the Narlington / D&D campaign recap pipeline.

Version: 1.1  (adds text artifact bridge integration)
Contract:  recap-stage-fidelity-contract.md (t_f5cb505f)
Style:     narrative-style-guide.md (t_2204c4ff)
Bridge:    text_artifact_bridge.py (t_a7e3d02f)

v1.1 changes vs v1.0
---------------------
- Text artifact sources (dm_notes, player_notes, prior_summary,
  reference_docs, other) are now routed through the text artifact bridge
  (loaders.py → extractor.py) which:
    * Produces structured TextArtifact + ExtractedFact records
    * Labels all text-source evidence as CONTEXTUAL in the evidence bundle
    * Exports carry-forward facts (npc_status, pc_condition, plot_thread,
      continuity_note, injury_or_death, relationship_change) to a JSON file
    * Adds per-fact InternalCitations for full QA traceability
- Raw text strings passed directly in the artifacts dict still work
  (backward-compatible path — the bridge handles both file paths and inline
  text via load_inline()).
- Foundry VTT log and Zoom transcript ingestion is UNCHANGED.
- Evidence bundle ordering: Foundry → Zoom → raw text (backward-compat) →
  CONTEXTUAL TEXT ARTIFACT section (bridge output).

Public interface
----------------
    from recap_writer import generate_recap, RecapOutput, RecapFlag, MechanicalHighlight

    output: RecapOutput = generate_recap(
        artifacts={
            "foundry_log_path": "/path/to/messages.db",
            "zoom_transcript":   "/path/to/transcript.vtt",
            "dm_notes":          "/path/to/dm_notes.md",   # or raw text string
            # ... other keys listed below
        },
        campaign_voice_sample="Optional 1-2 paragraphs from a prior recap ...",
    )

Artifact keys accepted in the `artifacts` dict
-----------------------------------------------
    "zoom_transcript"       — path to .vtt or .txt auto-caption file
    "zoom_recording_path"   — path to video/audio file (fallback only)
    "foundry_log_path"      — path to SQLite messages.db (highest authority)
    "dm_notes"              — path to markdown / plain-text DM notes
    "player_notes"          — path to markdown / plain-text player notes
    "prior_summary"         — path to prior session summary (context only)
    "reference_docs"        — path or list of paths to campaign reference docs
    "other"                 — path or list of paths; treated as low-confidence

All values may be a single string path, a list of paths, raw text content,
or None.  The function degrades gracefully when sources are absent.

Output
------
RecapOutput is a dataclass mirroring the JSON shape from the fidelity contract
§3.  It contains:
    session_title       — str
    session_date        — str | None   (ISO 8601 date if determinable)
    recap_narrative     — str          (player-facing polished prose)
    mechanical_highlights — list[MechanicalHighlight]
    npcs_mentioned      — list[str]
    locations_visited   — list[str]
    flags               — list[RecapFlag]
    sources_used        — list[str]
    internal_citations  — list[InternalCitation]   (QA traceability)
"""
from __future__ import annotations

import html
import json
import os
import re
import sqlite3
import sys
import textwrap
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

# ---------------------------------------------------------------------------
# Text Artifact Bridge import (optional — degrades gracefully when absent)
# ---------------------------------------------------------------------------

try:
    from storyteller.bridge import (
        ingest_text_artifacts,
        build_contextual_evidence_section,
        export_carry_forward_facts,
        build_contextual_citations,
        TextArtifactBridgeResult,
    )
    _BRIDGE_AVAILABLE = True
except ImportError:
    _BRIDGE_AVAILABLE = False


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CONTRACT_VERSION = "1.1"

# Source authority ranking (lower index = higher authority for a given domain)
SOURCE_PRIORITY = [
    "foundry_log",
    "dm_notes",
    "zoom_transcript",
    "player_notes",
    "reference_docs",
    "other",
]

# Default Narlington log path (expandable)
NARLINGTON_DB_DEFAULT = "~/foundry/narlington-data/Data/worlds/narlington/data/messages.db"

# Foundry message types
FOUNDRY_TYPE_OTHER     = 0
FOUNDRY_TYPE_OOC       = 1
FOUNDRY_TYPE_IC        = 2
FOUNDRY_TYPE_EMOTE     = 3
FOUNDRY_TYPE_WHISPER   = 4
FOUNDRY_TYPE_ROLL      = 5


# ---------------------------------------------------------------------------
# Output data shapes
# ---------------------------------------------------------------------------

@dataclass
class RecapFlag:
    """
    Uncertainty or fidelity flag attached to a passage of the recap.

    kind        — "ambiguous" | "contradictory" | "low_confidence" | "missing_source"
    description — human-readable explanation
    affected_text — the passage or claim this flag applies to (may be empty for
                    session-level flags)
    """
    kind: str
    description: str
    affected_text: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class MechanicalHighlight:
    """
    One mechanical event extracted from sources.

    type    — "roll" | "damage" | "save" | "initiative" | "spell" |
              "skill_check" | "death" | "other"
    actor   — character or creature name
    description — one-line plain-English summary
    raw_value   — numeric or string value from log
    source      — where this came from
    citation_id — links into internal_citations for QA
    """
    type: str
    actor: str
    description: str
    raw_value: str
    source: str
    citation_id: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class InternalCitation:
    """
    QA traceability: maps a claim in the recap back to its source evidence.

    citation_id     — short ID referenced from narrative passages and highlights
    source_type     — which artifact provided this
    source_excerpt  — verbatim or lightly cleaned excerpt from the source
    claim           — the claim it supports in the recap
    confidence      — "high" | "medium" | "low"
    """
    citation_id: str
    source_type: str
    source_excerpt: str
    claim: str
    confidence: str = "medium"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SessionFact:
    """
    One fact in the structured Session Facts appendix.

    category  — "major_event" | "npc" | "location" | "dice_roll" |
                "combat_outcome" | "spell_save_check" | "treasure_item" |
                "injury_death" | "unresolved_hook" | "source_conflict" | "other"
    fact      — one-line plain-English description
    source    — which source(s) support this fact
    confidence — "high" | "medium" | "low"
    """
    category: str
    fact: str
    source: str = ""
    confidence: str = "medium"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DmReviewFlag:
    """
    An explicit flag for the DM to review.

    kind          — "conflicting_sources" | "uncertain" | "needs_confirmation" |
                    "missing_source" | "low_confidence"
    description   — what the DM should check
    affected_claim — the specific fact or passage this flag applies to
    """
    kind: str
    description: str
    affected_claim: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RecapOutput:
    """
    Full output of the recap writing stage.
    Mirrors §3 of recap-stage-fidelity-contract.md.
    """
    session_title: str
    session_date: Optional[str]
    recap_narrative: str
    mechanical_highlights: List[MechanicalHighlight] = field(default_factory=list)
    npcs_mentioned: List[str]       = field(default_factory=list)
    locations_visited: List[str]    = field(default_factory=list)
    flags: List[RecapFlag]          = field(default_factory=list)
    sources_used: List[str]         = field(default_factory=list)
    internal_citations: List[InternalCitation] = field(default_factory=list)
    carry_forward_path: Optional[str] = None   # path to exported carry-forward JSON
    session_facts: List[SessionFact] = field(default_factory=list)
    dm_review_flags: List[DmReviewFlag] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "session_title":         self.session_title,
            "session_date":          self.session_date,
            "recap_narrative":       self.recap_narrative,
            "mechanical_highlights": [h.to_dict() for h in self.mechanical_highlights],
            "npcs_mentioned":        self.npcs_mentioned,
            "locations_visited":     self.locations_visited,
            "flags":                 [f.to_dict() for f in self.flags],
            "sources_used":          self.sources_used,
            "internal_citations":    [c.to_dict() for c in self.internal_citations],
            "carry_forward_path":    self.carry_forward_path,
            "session_facts":         [f.to_dict() for f in self.session_facts],
            "dm_review_flags":       [f.to_dict() for f in self.dm_review_flags],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Artifact ingestion helpers
# ---------------------------------------------------------------------------

def _read_text(source: Union[str, None]) -> Optional[str]:
    """
    Read a text artifact from a file path or return raw text content.
    Returns None if source is None or unreadable.
    """
    if source is None:
        return None
    # If it looks like an existing file path, read it
    expanded = os.path.expanduser(source)
    if os.path.isfile(expanded):
        try:
            return Path(expanded).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
    # Otherwise treat as raw text content
    if len(source) > 0:
        return source
    return None


def _coerce_to_list(val: Any) -> List[str]:
    """Normalise a single path / list of paths to a list."""
    if val is None:
        return []
    if isinstance(val, list):
        return [v for v in val if v]
    return [val]


def _strip_vtt(text: str) -> str:
    """
    Strip WebVTT cue headers, timestamps, and styling tags to produce clean
    transcript text.  Returns speaker-prefixed lines where present.
    """
    # Remove BOM and WEBVTT header
    text = re.sub(r'^WEBVTT.*?\n\n', '', text, flags=re.DOTALL)
    lines = []
    for line in text.splitlines():
        line = line.strip()
        # Skip timestamp lines like "00:01:23.456 --> 00:01:25.789"
        if re.match(r'^\d+:\d+:\d+', line):
            continue
        # Skip pure numeric cue identifiers
        if re.match(r'^\d+$', line):
            continue
        # Strip VTT inline tags <c>, <b>, etc.
        line = re.sub(r'<[^>]+>', '', line)
        if line:
            lines.append(line)
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# Foundry VTT log extractor
# ---------------------------------------------------------------------------

def _load_foundry_messages(db_path: str) -> List[Dict[str, Any]]:
    """
    Extract all messages from a Foundry VTT SQLite messages.db.
    Returns a list of dicts with normalised fields.
    Raises FileNotFoundError if path doesn't exist.
    """
    expanded = os.path.expanduser(db_path)
    if not os.path.isfile(expanded):
        raise FileNotFoundError(f"Foundry log not found: {expanded}")

    con = sqlite3.connect(f"file:{expanded}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT type, speaker, content, roll, timestamp, _id "
            "FROM messages ORDER BY timestamp"
        ).fetchall()
    finally:
        con.close()

    messages = []
    for type_, speaker_json, content_html, roll_json, ts, msg_id in rows:
        speaker_data = {}
        try:
            speaker_data = json.loads(speaker_json or '{}')
        except json.JSONDecodeError:
            pass

        actor = (
            speaker_data.get('alias') or
            speaker_data.get('actor') or
            'Unknown'
        )

        # Strip HTML
        text = re.sub(r'<[^>]+>', '', html.unescape(content_html or ''))
        text = text.strip()

        roll = None
        if roll_json:
            try:
                roll = json.loads(roll_json)
            except json.JSONDecodeError:
                pass

        messages.append({
            'id':        msg_id,
            'type':      type_,
            'actor':     actor,
            'text':      text,
            'roll':      roll,
            'timestamp': ts,
        })

    return messages


def _extract_mechanical_highlights(
    messages: List[Dict[str, Any]],
    citations: List[InternalCitation],
) -> List[MechanicalHighlight]:
    """
    Walk Foundry messages and produce MechanicalHighlight entries for rolls,
    damage, saves, death saves, etc.
    """
    highlights = []
    cite_counter = [0]

    def next_cite_id(source_type: str) -> str:
        cite_counter[0] += 1
        return f"foundry:{cite_counter[0]}"

    for msg in messages:
        roll = msg.get('roll')
        if msg['type'] != FOUNDRY_TYPE_ROLL or roll is None:
            continue

        actor    = msg['actor']
        text     = msg['text']
        total    = roll.get('total', '?')
        formula  = roll.get('formula', '')

        # Classify the roll from its text/formula heuristically
        highlight_type = "roll"
        description = text[:120] if text else f"{formula} = {total}"

        text_lower = text.lower() if text else ''
        formula_lower = formula.lower() if formula else ''

        if any(w in text_lower for w in ['saving throw', 'save', 'constitution save',
                                          'wisdom save', 'dexterity save', 'strength save',
                                          'charisma save', 'intelligence save']):
            highlight_type = "save"
        elif any(w in text_lower for w in ['death save', 'death saving']):
            highlight_type = "death"
        elif any(w in text_lower for w in ['initiative']):
            highlight_type = "initiative"
        elif any(w in text_lower for w in ['damage', 'dmg', 'bludgeoning', 'slashing',
                                            'piercing', 'fire', 'cold', 'necrotic',
                                            'radiant', 'psychic', 'thunder', 'lightning',
                                            'acid', 'poison', 'force']):
            highlight_type = "damage"
        elif any(w in text_lower for w in ['spell', 'cast', 'cantrip']):
            highlight_type = "spell"
        elif any(w in text_lower for w in ['skill', 'perception', 'investigation',
                                            'insight', 'persuasion', 'deception',
                                            'stealth', 'athletics', 'acrobatics',
                                            'arcana', 'history', 'religion', 'nature',
                                            'medicine', 'survival', 'performance',
                                            'intimidation', 'sleight of hand',
                                            'animal handling']):
            highlight_type = "skill_check"

        cite_id = next_cite_id("foundry_log")
        citations.append(InternalCitation(
            citation_id  = cite_id,
            source_type  = "foundry_log",
            source_excerpt = f"[{actor}] {formula} = {total} | {text[:200]}",
            claim        = description[:200],
            confidence   = "high",
        ))

        highlights.append(MechanicalHighlight(
            type        = highlight_type,
            actor       = actor,
            description = description,
            raw_value   = str(total),
            source      = "foundry_log",
            citation_id = cite_id,
        ))

    return highlights


# ---------------------------------------------------------------------------
# Guardrail checks
# ---------------------------------------------------------------------------

def _check_no_invented_mechanical_values(
    narrative: str,
    highlights: List[MechanicalHighlight],
    flags: List[RecapFlag],
) -> None:
    """
    Scan narrative for bare numbers that look like dice roll totals.
    If a number appears to claim a specific roll value, verify it exists
    in the mechanical highlights.  Emit missing_source flags for anything
    not traceable.
    """
    # Find patterns like "rolled a 19", "with a 23", "a roll of 15" etc.
    patterns = [
        r'\brolled (?:a )?(\d+)\b',
        r'\bwith a (\d+)\b',
        r'\ba roll of (\d+)\b',
        r'\ba (\d+) on\b',
    ]
    attested_values = {h.raw_value for h in highlights}

    for pat in patterns:
        for match in re.finditer(pat, narrative, re.IGNORECASE):
            val = match.group(1)
            if val not in attested_values:
                flags.append(RecapFlag(
                    kind = "missing_source",
                    description = (
                        f"Narrative references a roll value of {val}, "
                        f"but no mechanical highlight attests this value. "
                        f"Verify against source logs."
                    ),
                    affected_text = match.group(0),
                ))


# ---------------------------------------------------------------------------
# Evidence bundle assembly
# ---------------------------------------------------------------------------

def _build_evidence_bundle(
    zoom_text:          Optional[str],
    foundry_msgs:       Optional[List[Dict[str, Any]]],
    dm_text:            Optional[str],
    player_text:        Optional[str],
    prior_text:         Optional[str],
    ref_texts:          List[str],
    other_texts:        List[str],
    highlights:         List[MechanicalHighlight],
    contextual_section: str = "",
) -> str:
    """
    Assemble a structured evidence bundle string to embed in the LLM prompt.
    Sections appear in source-priority order.

    When contextual_section is provided (from the text artifact bridge), it
    is appended AFTER all session-authoritative sources (Foundry, Zoom) so
    the LLM sees the authority ordering clearly.

    Raw dm_text / player_text / prior_text / ref_texts / other_texts are
    still included for backward-compatibility when callers pass inline text
    directly.  When the bridge is active these will typically also be
    populated by the bridge's structured contextual_section, so information
    may appear in both raw and structured forms — that is intentional and
    harmless (the LLM is instructed to treat text-source material as
    contextual regardless of which section it appears in).
    """
    parts = []

    if foundry_msgs:
        roll_lines = []
        chat_lines = []
        for m in foundry_msgs:
            if m['type'] == FOUNDRY_TYPE_ROLL and m.get('roll'):
                r = m['roll']
                roll_lines.append(
                    f"  [{m['actor']}] {r.get('formula','?')} = {r.get('total','?')} | {m['text'][:120]}"
                )
            elif m['type'] in (FOUNDRY_TYPE_IC, FOUNDRY_TYPE_OOC, FOUNDRY_TYPE_EMOTE):
                if m['text']:
                    label = {
                        FOUNDRY_TYPE_IC:    'IC',
                        FOUNDRY_TYPE_OOC:   'OOC',
                        FOUNDRY_TYPE_EMOTE: 'EMOTE',
                    }.get(m['type'], '?')
                    chat_lines.append(f"  [{m['actor']}] ({label}) {m['text'][:200]}")

        parts.append("### FOUNDRY VTT LOG (highest mechanical authority)")
        if roll_lines:
            parts.append("ROLLS:")
            parts.extend(roll_lines[:200])
        if chat_lines:
            parts.append("CHAT/IC:")
            parts.extend(chat_lines[:200])
        parts.append("")

    if zoom_text:
        parts.append("### ZOOM TRANSCRIPT (dialogue & roleplay authority)")
        parts.append(zoom_text[:8000])
        parts.append("")

    # Backward-compatible raw-text sections (active when bridge not available
    # or when inline text strings are passed directly).
    if dm_text:
        parts.append("### DM NOTES (high narrative authority)")
        parts.append(dm_text[:6000])
        parts.append("")

    if player_text:
        parts.append("### PLAYER NOTES (supporting / possibly biased)")
        parts.append(player_text[:3000])
        parts.append("")

    if prior_text:
        parts.append("### PRIOR SESSION SUMMARY (context only — do NOT re-recap)")
        parts.append(prior_text[:2000])
        parts.append("")

    for i, rt in enumerate(ref_texts, 1):
        if rt:
            parts.append(f"### CAMPAIGN REFERENCE DOC {i} (background context)")
            parts.append(rt[:2000])
            parts.append("")

    for i, ot in enumerate(other_texts, 1):
        if ot:
            parts.append(f"### OTHER ARTIFACT {i} (low-confidence supplementary)")
            parts.append(ot[:1500])
            parts.append("")

    # Structured contextual evidence from the text artifact bridge — appended
    # last so the LLM sees it as lower-priority than session-authoritative sources.
    if contextual_section:
        parts.append(contextual_section)

    return '\n'.join(parts)


# ---------------------------------------------------------------------------
# Prompt assembly
# ---------------------------------------------------------------------------

def _build_system_prompt(voice_sample: Optional[str] = None) -> str:
    """
    Return the system prompt embedding both the fidelity contract hard
    constraints and the style guide writing instructions.
    """
    voice_section = ""
    if voice_sample:
        voice_section = textwrap.dedent(f"""
            ## Tone calibration sample (prior approved recap)

            Use the following excerpt ONLY to calibrate prose register and voice.
            Do NOT import any events, characters, or facts from it into the current
            session recap.

            ---
            {voice_sample[:800]}
            ---
        """)

    return textwrap.dedent(f"""
        You are the narrative writing stage of a D&D campaign recap pipeline.
        Your job is to transform session evidence into an immersive, faithful
        campaign chronicle entry.

        ## Fidelity contract — ABSOLUTE CONSTRAINTS (violating any is a critical bug)

        1. NO invented major events.  Every plot-significant event must trace to
           at least one source artifact provided below.
        2. NO changed outcomes.  If the Foundry log shows a failed save, the
           character suffered the consequence — do not retroactively make it a success.
        3. NO added major NPCs.  Only NPCs attested in the evidence may appear as
           present participants.
        4. NO ignored dice results.  A nat-1 is a nat-1; a failed Persuasion is a
           failure.  Do not narrate the character succeeding when they did not.
        5. NO over-embellishment.  "Thalindra's arrow found its mark" is fine for a
           hit; "Thalindra's masterful archery overwhelmed the ancient dragon with a
           single devastating blow" for a 6-damage arrow hit is forbidden.
        6. NO merged sessions.  Events from prior session summaries or reference docs
           must not appear as occurring in the current session.
        7. NO hallucinated mechanical values.  If a damage number isn't in any source,
           use "dealt significant damage" or flag it as missing_source.

        ## Source authority order
        For mechanical facts: Foundry VTT log > DM notes > Zoom transcript > Player notes.
        For narrative/dialogue: DM notes ≈ Zoom transcript > Player notes.
        If two sources of equal weight conflict, use the more conservative reading and
        emit a "contradictory" flag.

        ## CONTEXTUAL TEXT ARTIFACTS — authority note
        Any section labelled "CONTEXTUAL TEXT ARTIFACTS" (below) contains
        background, reference, and continuity information extracted from DM notes,
        player notes, prior summaries, and campaign reference documents.
        These CONTEXTUAL sources:
          - Provide helpful background, lore, character detail, and continuity hints.
          - Must NOT override Foundry VTT mechanical facts (dice results, damage,
            conditions, spell effects).
          - Must NOT override Zoom transcript dialogue.
          - When a CONTEXTUAL fact conflicts with Foundry/Zoom evidence, always
            prefer the Foundry/Zoom source and emit a "contradictory" flag.
          - [CARRY-FORWARD] facts (npc_status, pc_condition, etc.) are continuity
            seeds from previous sessions — treat them as established background
            context, not as session-authoritative events.

        ## Style guide — REQUIRED writing conventions

        - Write as a **campaign chronicle** in immersive third-person past tense.
        - Length: 400–900 words for a typical 3–4 hour session.
        - Structure: natural prose paragraphs; NO bullet points in the narrative body.
        - Opening: establish place, mood, and forward momentum within the first two sentences.
        - Use varied sentence rhythm; short punchy sentences during action peaks.
        - Natural 20s / critical successes: amplify triumph, slow the prose, give the moment room.
        - Failed saves: heighten vulnerability; tighten pacing; sensory detail becomes threatening.
        - Devastating damage: convey force and consequence, not gore.
        - Critical failures: frame as fateful irony or cruel twist — these are set-piece moments.
        - Narrow successes: create tension-through-relief; let the reader feel how close it was.
        - Misses that don't change the scene: brush past quickly.
        - Close with a "Where we left off" paragraph anchoring the party's situation.
        - Do NOT imitate any specific published author's voice or prose style.
        - Do NOT use modern or pop-culture references.
        - Do NOT add new events, NPC speeches, backstory, or loot not in the evidence.

        ## Uncertainty handling
        - For AMBIGUOUS passages: use hedged language ("it appeared that…", "the outcome was unclear").
        - For CONTRADICTORY sources: use the higher-precedence source, give the conservative reading.
        - For LOW-CONFIDENCE claims: include if plausible, flag it.
        - For MISSING SOURCE: omit the specific claim or use non-committal phrasing.
        {voice_section}
        ## Output format

        Respond ONLY with a JSON object in this exact shape (all fields required):

        {{
          "session_title": "Session N: <title>",
          "session_date": "YYYY-MM-DD or null",
          "recap_narrative": "<full prose recap>",
          "mechanical_highlights": [
            {{"type": "roll|damage|save|...", "actor": "...", "description": "...", "raw_value": "..."}}
          ],
          "npcs_mentioned": ["NPC1", "NPC2"],
          "locations_visited": ["Location1"],
          "flags": [
            {{
              "kind": "ambiguous|contradictory|low_confidence|missing_source",
              "description": "...",
              "affected_text": "..."
            }}
          ],
          "session_facts": [
            {{
              "category": "major_event|npc|location|dice_roll|combat_outcome|spell_save_check|treasure_item|injury_death|unresolved_hook|source_conflict",
              "fact": "The party defeated the goblin chieftain.",
              "source": "foundry_log",
              "confidence": "high"
            }}
          ],
          "dm_review_flags": [
            {{
              "kind": "conflicting_sources|uncertain|needs_confirmation|missing_source|low_confidence",
              "description": "DM should verify whether X happened this session or came from prior notes.",
              "affected_claim": "Zara's curse worsened"
            }}
          ],
          "internal_notes": "<optional writer notes for QA: list claims and which evidence supports them>"
        }}
    """).strip()


# ---------------------------------------------------------------------------
# LLM invocation shim
# ---------------------------------------------------------------------------

def _call_llm(system_prompt: str, user_prompt: str) -> dict:
    """
    Call the configured LLM to produce the narrative JSON.
    Returns the parsed JSON dict from the model response.
    Raises RuntimeError if no LLM is available or the response is malformed.
    """
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    openai_key    = os.environ.get("OPENAI_API_KEY")

    if anthropic_key:
        return _call_anthropic(system_prompt, user_prompt, anthropic_key)
    elif openai_key:
        return _call_openai(system_prompt, user_prompt, openai_key)
    else:
        raise RuntimeError(
            "No LLM API key found.  Set ANTHROPIC_API_KEY or OPENAI_API_KEY "
            "in your environment before calling generate_recap()."
        )


def _call_anthropic(system_prompt: str, user_prompt: str, api_key: str) -> dict:
    """Call the Anthropic Messages API and parse the JSON response."""
    import urllib.request

    payload = json.dumps({
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 4096,
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_prompt}],
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload,
        headers={
            "x-api-key":         api_key,
            "anthropic-version": "2023-06-01",
            "content-type":      "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = json.loads(resp.read().decode("utf-8"))

    raw_text = body["content"][0]["text"]
    return _parse_llm_json(raw_text)


def _call_openai(system_prompt: str, user_prompt: str, api_key: str) -> dict:
    """Call the OpenAI Chat Completions API and parse the JSON response."""
    import urllib.request

    payload = json.dumps({
        "model": "gpt-4o",
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system",  "content": system_prompt},
            {"role": "user",    "content": user_prompt},
        ],
        "max_tokens": 4096,
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type":  "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = json.loads(resp.read().decode("utf-8"))

    raw_text = body["choices"][0]["message"]["content"]
    return _parse_llm_json(raw_text)


def _parse_llm_json(raw: str) -> dict:
    """
    Extract and parse a JSON object from a model response.
    Handles markdown code fences and leading/trailing whitespace.
    """
    raw = re.sub(r'^```(?:json)?\s*', '', raw.strip(), flags=re.IGNORECASE)
    raw = re.sub(r'\s*```$', '', raw.strip())

    start = raw.find('{')
    end   = raw.rfind('}')
    if start == -1 or end == -1:
        raise ValueError(f"No JSON object found in model response:\n{raw[:500]}")
    return json.loads(raw[start:end+1])


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def generate_recap(
    artifacts: Dict[str, Any],
    campaign_voice_sample: Optional[str] = None,
) -> RecapOutput:
    """
    Transform one session's worth of artifacts into a polished narrative recap.

    Parameters
    ----------
    artifacts : dict
        Keys: "zoom_transcript", "zoom_recording_path", "foundry_log_path",
              "dm_notes", "player_notes", "prior_summary", "reference_docs",
              "other".  Values: file paths (str), raw text (str), or None.

    campaign_voice_sample : str | None
        Optional 1-2 paragraphs from a prior approved recap to calibrate tone.
        Only used to calibrate register — NO events or characters are imported.

    Returns
    -------
    RecapOutput
        Structured output as defined in recap-stage-fidelity-contract.md §3.
        RecapOutput.carry_forward_path is set when carry-forward facts were exported.
    """
    flags: List[RecapFlag]             = []
    citations: List[InternalCitation]  = []
    highlights: List[MechanicalHighlight] = []
    sources_used: List[str]            = []

    # ------------------------------------------------------------------
    # 1. Ingest session-authoritative sources (Foundry VTT + Zoom)
    # ------------------------------------------------------------------

    # Foundry VTT log
    foundry_msgs: Optional[List[Dict[str, Any]]] = None
    foundry_path = artifacts.get("foundry_log_path")
    if foundry_path:
        try:
            foundry_msgs = _load_foundry_messages(str(foundry_path))
            sources_used.append("foundry_log")
        except FileNotFoundError as exc:
            flags.append(RecapFlag(
                kind = "missing_source",
                description = (
                    f"Foundry VTT log path was provided but not found: {exc}. "
                    "Mechanical facts will be sourced from transcript and DM notes only."
                ),
            ))
        except Exception as exc:   # pragma: no cover
            flags.append(RecapFlag(
                kind = "missing_source",
                description = f"Failed to read Foundry log ({type(exc).__name__}: {exc}). "
                               "Mechanical facts degraded.",
            ))
    else:
        flags.append(RecapFlag(
            kind = "missing_source",
            description = (
                "No Foundry VTT log provided; mechanical facts sourced from "
                "transcript and DM notes only."
            ),
        ))

    # Zoom transcript
    zoom_raw  = _read_text(artifacts.get("zoom_transcript"))
    zoom_text = _strip_vtt(zoom_raw) if zoom_raw else None
    if zoom_text:
        sources_used.append("zoom_transcript")

    # Raw text sources — still ingested for backward-compatibility when callers
    # pass inline text strings.  The bridge will also process these if they are
    # file paths.
    dm_text = _read_text(artifacts.get("dm_notes"))
    if dm_text:
        sources_used.append("dm_notes")

    player_text = _read_text(artifacts.get("player_notes"))
    if player_text:
        sources_used.append("player_notes")

    prior_text = _read_text(artifacts.get("prior_summary"))
    if prior_text:
        sources_used.append("prior_summary")

    ref_texts: List[str] = []
    for path in _coerce_to_list(artifacts.get("reference_docs")):
        text = _read_text(path)
        if text:
            ref_texts.append(text)
            if "reference_docs" not in sources_used:
                sources_used.append("reference_docs")

    other_texts: List[str] = []
    for path in _coerce_to_list(artifacts.get("other")):
        text = _read_text(path)
        if text:
            other_texts.append(text)
            if "other" not in sources_used:
                sources_used.append("other")

    # ------------------------------------------------------------------
    # 2. Extract mechanical highlights from Foundry log
    # ------------------------------------------------------------------

    if foundry_msgs:
        highlights = _extract_mechanical_highlights(foundry_msgs, citations)

    # ------------------------------------------------------------------
    # 2b. Run text artifacts through the bridge (loader → extractor)
    # ------------------------------------------------------------------

    contextual_section: str = ""
    carry_forward_path: Optional[str] = None
    bridge_result = None

    if _BRIDGE_AVAILABLE:
        try:
            bridge_result = ingest_text_artifacts(
                artifacts,
                session_number=None,   # heuristics inside the loader handle this
                session_date=None,
            )
            contextual_section = build_contextual_evidence_section(bridge_result)

            # Record bridge-sourced artifact types
            for entry in bridge_result.entries:
                bridge_key = f"bridge:{entry.source_type}"
                if bridge_key not in sources_used:
                    sources_used.append(bridge_key)

            # Export carry-forward facts for future sessions
            carry_forward_dir = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "carry_forward"
            )
            try:
                carry_forward_path = export_carry_forward_facts(
                    bridge_result,
                    output_dir=carry_forward_dir,
                )
            except Exception:   # pragma: no cover
                pass   # non-fatal

            # Add contextual citations for QA traceability
            raw_ctxt_citations = build_contextual_citations(bridge_result)
            for c in raw_ctxt_citations:
                citations.append(InternalCitation(
                    citation_id    = c["citation_id"],
                    source_type    = c["source_type"],
                    source_excerpt = c["source_excerpt"],
                    claim          = c["claim"],
                    confidence     = c["confidence"],
                ))

        except Exception as exc:   # pragma: no cover
            flags.append(RecapFlag(
                kind="missing_source",
                description=(
                    f"Text artifact bridge failed ({type(exc).__name__}: {exc}). "
                    "Contextual text sources absent from evidence bundle."
                ),
            ))

    # ------------------------------------------------------------------
    # 3. Assemble evidence bundle and prompts
    # ------------------------------------------------------------------

    evidence_bundle = _build_evidence_bundle(
        zoom_text          = zoom_text,
        foundry_msgs       = foundry_msgs,
        dm_text            = dm_text,
        player_text        = player_text,
        prior_text         = prior_text,
        ref_texts          = ref_texts,
        other_texts        = other_texts,
        highlights         = highlights,
        contextual_section = contextual_section,
    )

    system_prompt = _build_system_prompt(campaign_voice_sample)

    user_prompt = textwrap.dedent(f"""
        Here is the session evidence.  Write the campaign recap now.

        {evidence_bundle}

        Mechanical highlights already extracted from Foundry log
        (reference these for roll values — do not invent others):

        {json.dumps([h.to_dict() for h in highlights], indent=2)}

        Remember: respond only with the JSON object described in the system prompt.
    """).strip()

    # ------------------------------------------------------------------
    # 4. Call LLM
    # ------------------------------------------------------------------

    llm_result = _call_llm(system_prompt, user_prompt)

    # ------------------------------------------------------------------
    # 5. Parse LLM output and build RecapOutput
    # ------------------------------------------------------------------

    llm_flags: List[RecapFlag] = []
    for f in llm_result.get("flags", []):
        try:
            llm_flags.append(RecapFlag(
                kind          = f.get("kind", "ambiguous"),
                description   = f.get("description", ""),
                affected_text = f.get("affected_text", ""),
            ))
        except Exception:    # pragma: no cover
            pass

    all_flags = flags + llm_flags

    internal_notes = llm_result.get("internal_notes", "")
    if internal_notes:
        citations.append(InternalCitation(
            citation_id    = "llm:internal_notes",
            source_type    = "llm_writer",
            source_excerpt = internal_notes[:2000],
            claim          = "Writer self-annotation for QA traceability",
            confidence     = "medium",
        ))

    narrative = llm_result.get("recap_narrative", "")

    # ------------------------------------------------------------------
    # 5b. Parse session facts and DM review flags from LLM output
    # ------------------------------------------------------------------

    session_facts: List[SessionFact] = []
    for sf in llm_result.get("session_facts", []):
        try:
            session_facts.append(SessionFact(
                category   = sf.get("category", "other"),
                fact       = sf.get("fact", ""),
                source     = sf.get("source", ""),
                confidence = sf.get("confidence", "medium"),
            ))
        except Exception:    # pragma: no cover
            pass

    dm_review_flags_list: List[DmReviewFlag] = []
    for df in llm_result.get("dm_review_flags", []):
        try:
            dm_review_flags_list.append(DmReviewFlag(
                kind           = df.get("kind", "needs_confirmation"),
                description    = df.get("description", ""),
                affected_claim = df.get("affected_claim", ""),
            ))
        except Exception:    # pragma: no cover
            pass

    # ------------------------------------------------------------------
    # 6. Run guardrail checks on the generated narrative
    # ------------------------------------------------------------------

    _check_no_invented_mechanical_values(narrative, highlights, all_flags)

    # ------------------------------------------------------------------
    # 7. Return structured output
    # ------------------------------------------------------------------

    return RecapOutput(
        session_title          = llm_result.get("session_title", "Session: Unknown"),
        session_date           = llm_result.get("session_date"),
        recap_narrative        = narrative,
        mechanical_highlights  = highlights,
        npcs_mentioned         = llm_result.get("npcs_mentioned", []),
        locations_visited      = llm_result.get("locations_visited", []),
        flags                  = all_flags,
        sources_used           = sources_used,
        internal_citations     = citations,
        carry_forward_path     = carry_forward_path,
        session_facts          = session_facts,
        dm_review_flags        = dm_review_flags_list,
    )
