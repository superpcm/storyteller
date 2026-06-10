"""
Contextual Campaign Fact Extractor — v1.0
==========================================
Rule/heuristic-based extraction of structured facts from TextArtifact records.
Operates on normalized text without requiring an LLM call.

All extracted facts carry:
  - Provenance: artifact_id, chunk_id, span_start/end, source_text_snippet
  - Confidence: ConfidenceLevel (HIGH/MEDIUM/LOW/UNKNOWN), rationale
  - Continuity class: SESSION_LOCAL or CARRY_FORWARD (auto-derived by category)
  - Evidence role: always CONTEXTUAL (text artifacts are never authoritative)

See contract.py (t_67efd89f workspace) for full data-shape definitions.

Usage
-----
    from storyteller.contract import TextArtifact, SourceType, new_artifact
    from storyteller.extractor import chunk_artifact, extract_facts, ExtractorResult

    artifact = new_artifact(source_type=SourceType.DM_NOTES, title="...", ...)
    chunks   = chunk_artifact(artifact)
    result   = extract_facts(artifact, chunks)
    print(result.to_dict())
"""
from __future__ import annotations

import re
import datetime
import json
from dataclasses import dataclass, field, asdict
from typing import List, Optional, Tuple

# ---------------------------------------------------------------------------
# Contract import
# ---------------------------------------------------------------------------

from storyteller.contract import (
    TextArtifact,
    TextChunk,
    ExtractedFact,
    SourceType,
    ConfidenceLevel,
    ContinuityClass,
    EvidenceRole,
    FACT_CATEGORIES,
    DEFAULT_CONFIDENCE,
    new_chunk,
    new_fact,
    make_fact_id,
    default_continuity_class,
    CONTRACT_VERSION,
)

EXTRACTOR_VERSION = "1.0"

# ---------------------------------------------------------------------------
# Chunker
# ---------------------------------------------------------------------------

CHUNK_SOFT_LIMIT = 800  # characters


def chunk_artifact(artifact: TextArtifact) -> List[TextChunk]:
    """Split a TextArtifact into TextChunks according to contract rules.

    - Markdown (.md source): split on H2/H3 headings (## / ###).
    - Plain text: split on blank lines (paragraphs), 800-char soft limit.
    Populates artifact.chunk_ids in place.
    """
    artifact.chunk_ids = []
    text = artifact.normalized_text

    # Detect markdown by presence of heading lines
    is_markdown = bool(re.search(r"^#{1,3} ", text, re.MULTILINE))

    if is_markdown:
        raw_sections = _split_by_headings(text)
    else:
        raw_sections = _split_by_paragraphs(text)

    chunks: List[TextChunk] = []
    for idx, (section_text, char_start, heading_path) in enumerate(raw_sections):
        chunk = new_chunk(
            artifact,
            index=idx,
            text=section_text,
            char_start=char_start,
            char_end=char_start + len(section_text),
            heading_path=heading_path,
        )
        chunks.append(chunk)

    return chunks


def _split_by_headings(text: str) -> List[Tuple[str, int, Optional[str]]]:
    """Split markdown text at H1/H2/H3 boundaries.

    Returns list of (section_text, char_start, heading_path).
    """
    heading_re = re.compile(r"^(#{1,3}) (.+)$", re.MULTILINE)
    boundaries = [(m.start(), m.group(0), m.group(2)) for m in heading_re.finditer(text)]

    if not boundaries:
        return [(text, 0, None)]

    results: List[Tuple[str, int, Optional[str]]] = []
    # Preamble before first heading
    if boundaries[0][0] > 0:
        pre = text[: boundaries[0][0]].strip()
        if pre:
            results.append((pre, 0, None))

    for i, (start, heading_line, heading_text) in enumerate(boundaries):
        end = boundaries[i + 1][0] if i + 1 < len(boundaries) else len(text)
        section = text[start:end].strip()
        results.append((section, start, heading_text))

    return results


def _split_by_paragraphs(text: str) -> List[Tuple[str, int, Optional[str]]]:
    """Split plain text on blank lines; further split overlong paragraphs."""
    para_re = re.compile(r"\n{2,}")
    results: List[Tuple[str, int, Optional[str]]] = []
    pos = 0
    for para_match in para_re.finditer(text):
        para = text[pos : para_match.start()].strip()
        if para:
            results.extend(_maybe_split_long(para, pos))
        pos = para_match.end()

    remainder = text[pos:].strip()
    if remainder:
        results.extend(_maybe_split_long(remainder, pos))

    if not results:
        results = [(text, 0, None)]

    return results


def _maybe_split_long(text: str, base_offset: int) -> List[Tuple[str, int, Optional[str]]]:
    """If text exceeds CHUNK_SOFT_LIMIT, split on sentence boundaries."""
    if len(text) <= CHUNK_SOFT_LIMIT:
        return [(text, base_offset, None)]

    sentence_re = re.compile(r"(?<=[.!?])\s+")
    parts: List[Tuple[str, int, Optional[str]]] = []
    buf = ""
    offset = 0
    for sentence in sentence_re.split(text):
        if buf and len(buf) + len(sentence) + 1 > CHUNK_SOFT_LIMIT:
            parts.append((buf.strip(), base_offset + offset, None))
            offset += len(buf)
            buf = sentence
        else:
            buf = (buf + " " + sentence).lstrip() if buf else sentence
    if buf.strip():
        parts.append((buf.strip(), base_offset + offset, None))
    return parts or [(text, base_offset, None)]


# ---------------------------------------------------------------------------
# Extraction rules (heuristic / regex-based)
# ---------------------------------------------------------------------------

# Character/NPC name patterns
_TITLE_NAME_RE = re.compile(
    r"\b(?:Lord|Lady|Sir|Dame|Duke|Duchess|Count|Countess|Baron|Baroness|"
    r"Captain|Commander|General|Mayor|King|Queen|Prince|Princess|"
    r"Elder|Father|Mother|Brother|Sister|Archdruid|Arch-?mage|"
    r"High Priest(?:ess)?|Artificer|Quartermaster)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*)",
    re.MULTILINE,
)
_NAMED_NPC_RE = re.compile(
    r"(?:^|(?<=[\.\!\?\,\;\:\n\t]))\s*([A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20}){0,2})"
    r"\s+(?:is|was|has|have|told|said|asked|warned|insisted|appeared|arrived|fled|"
    r"returned|joined|betrayed|threatened|offered|demanded|revealed|died|survived|wounded)",
    re.MULTILINE,
)

# Location patterns
_LOCATION_RE = re.compile(
    r"\b(?:in|at|near|outside|inside|through|toward|towards|within|beneath|above|"
    r"below|beyond|arrived at|traveled to|headed to|entered|left|returned to|"
    r"escaped from)\s+(?:the\s+)?([A-Z][a-zA-Z\s\-\']{2,40}?)(?=[,\.\!\?\n;]|$)",
    re.MULTILINE,
)
_PLACE_SUFFIX_RE = re.compile(
    r"\b([A-Z][a-zA-Z\-\']+\s+(?:Castle|Dungeon|Forest|Ruins|Keep|Tower|Village|"
    r"Town|City|Port|Harbor|Harbour|Lake|River|Mountain|Mountains|Temple|Shrine|"
    r"Library|Hall|Academy|Market|Gate|Road|Way|Pass|Cavern|Cave|Inn|Tavern|"
    r"Manor|Estate|Quarter|District|Vault|Fortress|Citadel|Outpost|Camp|Warren))\b",
    re.MULTILINE,
)

# Faction patterns
_FACTION_RE = re.compile(
    r"(?:the\s+)?([A-Z][a-zA-Z\s\-\']{2,40}?"
    r"(?:Guild|Order|Clan|Brotherhood|Sisterhood|Circle|Alliance|"
    r"Cult|Legion|Company|Band|Syndicate|Council|Court|Society|"
    r"Covenant|House|Tribe|Cabal|Enclave|Watch|Guard))\b",
    re.MULTILINE,
)

# Monster patterns
_MONSTER_RE = re.compile(
    r"\b((?:beholder|mindflayer|mind flayer|illithid|aboleth|lich|vampire|werewolf|"
    r"wyvern|dragon|drake|kobold|goblin|orc|hobgoblin|gnoll|troll|ogre|giant|"
    r"skeleton|zombie|ghoul|ghost|wraith|specter|spectre|banshee|revenant|"
    r"basilisk|gorgon|hydra|manticore|chimera|griffon|hippogriff|roc|yuan-ti|"
    r"drow|duergar|svirfneblin|flumph|mimic|rust monster|gelatinous cube|"
    r"displacer beast|owlbear|bulette|roper|carrion crawler|beholder|"
    r"ettin|cyclops|medusa|harpy|naga|lamia|oni|rakshasa|succubus|incubus|"
    r"nightmare|hell hound|shadow demon|quasit|imp|cambion|chasme|nalfeshnee|"
    r"marilith|balor|pit fiend|erinyes|barbed devil|horned devil|ice devil|"
    r"bone devil|flesh golem|clay golem|stone golem|iron golem|animated armor|"
    r"flying sword|rug of smothering|specter|poltergeist|shadow|wight|"
    r"will-o-wisp|death knight|flameskull|mummy|mummy lord|lich|demilich|"
    r"vampire spawn|vampire|wererat|weretiger|werebear|wereboar|"
    r"sahuagin|merrow|sea hag|storm giant|cloud giant|fire giant|frost giant|"
    r"stone giant|hill giant|cyclops)s?)\b",
    re.IGNORECASE | re.MULTILINE,
)

# Treasure / item patterns
_TREASURE_RE = re.compile(
    r"(?:found|discovered|looted|carried|had|holds?|gave|given|obtained|retrieved|"
    r"awarded|rewarded with|contains?|inside)\s+"
    r"(?:a\s+|an\s+|the\s+|some\s+|\d+\s+)?(?:\+\d+\s+)?"
    r"([a-zA-Z\+\s\-\']{3,50}?"
    r"(?:sword|axe|blade|dagger|staff|wand|rod|ring|amulet|necklace|bracelet|"
    r"boots|cloak|helm|shield|armor|armour|bow|crossbow|arrow|quiver|potion|"
    r"scroll|spellbook|tome|gem|jewel|ruby|emerald|sapphire|diamond|pearl|"
    r"chest|coins?|gold|silver|platinum|electrum|key|orb|artifact|relic|"
    r"idol|statue|map|letter|note|journal|document|seal|signet))",
    re.IGNORECASE | re.MULTILINE,
)
# Also catch "obtained/received N gold" patterns without item noun suffix
_TREASURE_CURRENCY_RE = re.compile(
    r"(?:obtained|received|earned|awarded|rewarded with|found|looted|stole?|"
    r"collected|gathered)\s+(?:\d+\s+)?(?:gold|silver|platinum|electrum|coins?|gp|sp|pp)\b[^.!?\n]{0,40}",
    re.IGNORECASE | re.MULTILINE,
)

# Clue patterns
_CLUE_RE = re.compile(
    r"(?:found|discovered|noticed|revealed|indicated|showed|suggested|"
    r"learned|uncovered|identified|realised|realized|observed|saw)\s+"
    r"(?:a\s+|an\s+|the\s+)?(?:clue|hint|evidence|sign|mark|inscription|"
    r"symbol|message|note|letter|map|document|trail|track|blood|"
    r"footprint|fingerprint|cipher|code|rune|glyph)[^.!?\n]{0,80}",
    re.IGNORECASE | re.MULTILINE,
)
_CLUE_PHRASE_RE = re.compile(
    r"(?:this (?:suggests?|indicates?|means?|implies?|points? to)|"
    r"the (?:clue|hint|evidence|sign|track|trail|mark) (?:shows?|reveals?|"
    r"leads? to|points? toward))[^.!?\n]{0,100}",
    re.IGNORECASE | re.MULTILINE,
)

# Plot thread patterns
_PLOT_THREAD_RE = re.compile(
    r"(?:(?:still\s+)?(?:need to|must|have to|should|plan to|intend to|going to|"
    r"want to|trying to|attempt to|search(?:ing)? for|look(?:ing)? for|"
    r"investigat(?:e|ing)|pursu(?:e|ing)|track(?:ing)? down|find(?:ing)?|"
    r"resolve|defeat|stop|prevent|discover|uncover|retrieve|return|deliver|"
    r"complete|finish|explore|infiltrate|rescue|protect|escape from|"
    r"report back to|speak with|confront|negotiate with))[^.!?\n]{0,100}",
    re.IGNORECASE | re.MULTILINE,
)
_UNRESOLVED_RE = re.compile(
    r"(?:unresolved|outstanding|open question|mystery|unknown|unclear|"
    r"TBD|to be determined|yet to|still (?:unknown|unclear|missing|"
    r"needed|required|outstanding)|left unanswered|pending)[^.!?\n]{0,100}",
    re.IGNORECASE | re.MULTILINE,
)

# Injury / death patterns
_INJURY_RE = re.compile(
    r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s+"
    r"(?:was\s+)?(?:killed|died|fell|perished|slain|executed|murdered|"
    r"wounded|injured|damaged|lost|crippled|blinded|deafened|paralyzed|"
    r"poisoned|cursed|downed|unconscious|knocked out|stabilized|"
    r"took \d+ (?:hit points?|damage|HP)|is (?:at|on) \d+ HP)\b[^.!?\n]{0,60}",
    re.MULTILINE,
)

# NPC status patterns
_NPC_STATUS_RE = re.compile(
    r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s+"
    r"(?:(?:is|was|has become|became|turned|remains?|appears? to be|seems? to be)\s+)?"
    r"(?:now\s+)?"
    r"(?:dead|alive|missing|captured|imprisoned|fled|escaped|"
    r"allied(?:\s+with)?|hostile|friendly|neutral|suspicious|grateful|angry|"
    r"corrupted|possessed|transformed|revealed (?:to be|as)|secretly|"
    r"a (?:spy|traitor|ally|enemy|prisoner))[^.!?\n]{0,60}",
    re.MULTILINE,
)
# Additional pattern: "X allied with Y"
_NPC_ALLIED_RE = re.compile(
    r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s+allied\s+with\s+[^.!?\n]{0,60}",
    re.MULTILINE,
)

# PC condition patterns
_PC_CONDITION_RE = re.compile(
    r"\b((?:[A-Z][a-z]+\s+){0,2}(?:the\s+)?(?:party|group|heroes?|adventurers?|"
    r"PCs?|players?))\s+(?:is|are|was|were|has|have)\s+"
    r"(?:exhausted|resting|injured|healed|cursed|blessed|polymorphed|"
    r"transformed|carrying|holding|wearing|carrying|attuned to|"
    r"short rest|long rest|spent all|out of|low on|fully rested)[^.!?\n]{0,80}",
    re.IGNORECASE | re.MULTILINE,
)
_PC_NAMED_CONDITION_RE = re.compile(
    r"\b([A-Z][a-z]+)\s+(?:\(the\s+\w+\)\s+)?"
    r"(?:is|was|has|took|received|spent|used|cast|gained|lost|dropped to|"
    r"restored to)\s+"
    r"(?:\d+\s+)?(?:HP|hit points?|spell slots?|exhaustion|"
    r"concentration|attunement|condition|inspiration|"
    r"death saves?)[^.!?\n]{0,60}",
    re.MULTILINE,
)

# Relationship change patterns
_RELATIONSHIP_RE = re.compile(
    r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s+"
    r"(?:now\s+)?(?:trusts?|distrusts?|hates?|loves?|fears?|respects?|"
    r"allied with|betrayed|forgave|forgiven|helped|abandoned|rescued|"
    r"turned against|joined forces with|broke (?:up|with)|"
    r"became (?:enemies?|allies?|friends?))\s+"
    r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)[^.!?\n]{0,60}",
    re.MULTILINE,
)

# Lore patterns
_LORE_RE = re.compile(
    r"(?:according to|legend has it|it is said|historically|"
    r"the lore (?:states?|says?|tells?)|in ancient times?|"
    r"long ago|the history of|the origin of|"
    r"was (?:created|founded|built|forged|crafted|established) by|"
    r"dates? back to|centuries ago|millennia ago|known as|"
    r"legend(?:ary)?|mythical|ancient|sacred|prophes(?:y|ied)|"
    r"destined to|foretold)[^.!?\n]{0,120}",
    re.IGNORECASE | re.MULTILINE,
)

# Continuity note / DM note patterns
_CONTINUITY_NOTE_RE = re.compile(
    r"(?:(?:DM note|GM note|note to self|remember|don\'t forget|"
    r"important|continuity|carry forward|next session|"
    r"for (?:next|future) (?:session|game|play)|"
    r"remind players?|remind (?:the\s+)?(?:DM|GM))[:\s][^.!?\n]{0,150}|"
    r"(?:TODO|FIXME|FOLLOWUP|FOLLOW UP|CARRY OVER|CALLBACK)\s*:?\s*[^\n]{0,150})",
    re.IGNORECASE | re.MULTILINE,
)

# Contextual explanation patterns
_CONTEXT_EXPLANATION_RE = re.compile(
    r"(?:this (?:is because|happens? because|explains?|means?|is relevant because|"
    r"is significant because|is important because|is notable because|"
    r"connects? to|ties? to|relates? to)|"
    r"the reason (?:for this|this happened|they did this) is|"
    r"background(?::\s+|ly)[^.!?\n]{0,120}|"
    r"context(?::\s+|ually)[^.!?\n]{0,120}|"
    r"in (?:short|brief|summary|essence)[,:]\s+[^.!?\n]{0,120})",
    re.IGNORECASE | re.MULTILINE,
)


# ---------------------------------------------------------------------------
# Confidence heuristics
# ---------------------------------------------------------------------------

def _confidence_for_source(source_type: str) -> str:
    return DEFAULT_CONFIDENCE.get(source_type, ConfidenceLevel.UNKNOWN)


def _boost_confidence(base: str) -> str:
    """One step up."""
    order = [ConfidenceLevel.UNKNOWN, ConfidenceLevel.LOW,
             ConfidenceLevel.MEDIUM, ConfidenceLevel.HIGH]
    idx = order.index(base) if base in order else 0
    return order[min(idx + 1, len(order) - 1)]


def _lower_confidence(base: str) -> str:
    """One step down."""
    order = [ConfidenceLevel.UNKNOWN, ConfidenceLevel.LOW,
             ConfidenceLevel.MEDIUM, ConfidenceLevel.HIGH]
    idx = order.index(base) if base in order else 2
    return order[max(idx - 1, 0)]


# ---------------------------------------------------------------------------
# Extractor result
# ---------------------------------------------------------------------------

@dataclass
class ExtractorResult:
    """Structured output from extract_facts()."""
    artifact_id: str
    artifact_title: str
    source_type: str
    evidence_role: str
    total_chunks: int
    total_facts: int
    facts: List[ExtractedFact]
    extractor_version: str = EXTRACTOR_VERSION
    extracted_at: Optional[datetime.datetime] = None
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        """Serialize to a plain dict (JSON-safe)."""
        d = {
            "artifact_id": self.artifact_id,
            "artifact_title": self.artifact_title,
            "source_type": self.source_type,
            "evidence_role": self.evidence_role,
            "total_chunks": self.total_chunks,
            "total_facts": self.total_facts,
            "extractor_version": self.extractor_version,
            "extracted_at": self.extracted_at.isoformat() if self.extracted_at else None,
            "warnings": self.warnings,
            "facts": [],
        }
        for f in self.facts:
            fd = asdict(f)
            if fd.get("extracted_at"):
                fd["extracted_at"] = fd["extracted_at"].isoformat() \
                    if hasattr(fd["extracted_at"], "isoformat") else str(fd["extracted_at"])
            d["facts"].append(fd)
        return d

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent, default=str)

    def facts_by_category(self) -> dict:
        result: dict = {}
        for f in self.facts:
            result.setdefault(f.fact_category, []).append(f)
        return result

    def carry_forward_facts(self) -> List[ExtractedFact]:
        return [f for f in self.facts if f.continuity_class == ContinuityClass.CARRY_FORWARD]


# ---------------------------------------------------------------------------
# Main extraction driver
# ---------------------------------------------------------------------------

def extract_facts(
    artifact: TextArtifact,
    chunks: Optional[List[TextChunk]] = None,
) -> ExtractorResult:
    """Extract structured facts from a TextArtifact.

    If chunks is None, chunk_artifact() is called first.
    Returns an ExtractorResult with all discovered facts.
    """
    if chunks is None:
        chunks = chunk_artifact(artifact)

    facts: List[ExtractedFact] = []
    warnings: List[str] = []
    fact_counter = [0]

    def emit(
        fact_category: str,
        subject: str,
        predicate: str,
        raw_claim: str,
        chunk: TextChunk,
        match_start: int,
        match_end: int,
        value: Optional[str] = None,
        confidence_override: Optional[str] = None,
        confidence_rationale: Optional[str] = None,
    ) -> None:
        # Absolute character positions within the artifact
        abs_start = chunk.char_start + match_start
        abs_end = chunk.char_start + match_end
        snippet = chunk.text[max(0, match_start - 20): match_end + 20].strip()

        base_conf = confidence_override or _confidence_for_source(artifact.source_type)
        continuity = default_continuity_class(fact_category)

        facts.append(new_fact(
            artifact=artifact,
            index=fact_counter[0],
            fact_category=fact_category,
            subject=subject,
            predicate=predicate,
            raw_claim=raw_claim,
            value=value,
            chunk_id=chunk.chunk_id,
            span_start=abs_start,
            span_end=abs_end,
            source_text_snippet=snippet,
            confidence=base_conf,
            confidence_rationale=confidence_rationale
                or f"heuristic extraction from {artifact.source_type}",
            continuity_class=continuity,
        ))
        fact_counter[0] += 1

    # -----------------------------------------------------------------------
    # Per-chunk extraction
    # -----------------------------------------------------------------------
    seen_dedup: set = set()

    def dedup_key(cat: str, subj: str, pred: str) -> str:
        return f"{cat}|{subj.lower()[:40]}|{pred.lower()[:30]}"

    for chunk in chunks:
        text = chunk.text

        # --- character_name ---
        for m in _TITLE_NAME_RE.finditer(text):
            name = m.group(1).strip()
            key = dedup_key("character_name", name, "named_entity")
            if key not in seen_dedup:
                seen_dedup.add(key)
                emit("character_name", name, "is_named_character", m.group(0),
                     chunk, m.start(), m.end(),
                     value=name,
                     confidence_override=_boost_confidence(
                         _confidence_for_source(artifact.source_type)),
                     confidence_rationale="titled name — high reliability")

        for m in _NAMED_NPC_RE.finditer(text):
            name = m.group(1).strip()
            if len(name.split()) < 4:  # sanity — not a sentence start
                key = dedup_key("character_name", name, "acts_in_scene")
                if key not in seen_dedup:
                    seen_dedup.add(key)
                    emit("character_name", name, "acts_in_scene", m.group(0),
                         chunk, m.start(), m.end(),
                         value=name)

        # --- location ---
        for m in _LOCATION_RE.finditer(text):
            loc = m.group(1).strip().rstrip(",.")
            if len(loc) >= 3:
                key = dedup_key("location", loc, "mentioned_location")
                if key not in seen_dedup:
                    seen_dedup.add(key)
                    emit("location", loc, "mentioned_location", m.group(0),
                         chunk, m.start(), m.end(), value=loc)
        for m in _PLACE_SUFFIX_RE.finditer(text):
            loc = m.group(1).strip()
            key = dedup_key("location", loc, "named_place")
            if key not in seen_dedup:
                seen_dedup.add(key)
                emit("location", loc, "named_place", m.group(0),
                     chunk, m.start(), m.end(), value=loc,
                     confidence_override=_boost_confidence(
                         _confidence_for_source(artifact.source_type)),
                     confidence_rationale="named place suffix — strong signal")

        # --- faction ---
        for m in _FACTION_RE.finditer(text):
            faction = m.group(1).strip()
            key = dedup_key("faction", faction, "named_faction")
            if key not in seen_dedup:
                seen_dedup.add(key)
                emit("faction", faction, "named_faction", m.group(0),
                     chunk, m.start(), m.end(), value=faction,
                     confidence_override=_boost_confidence(
                         _confidence_for_source(artifact.source_type)),
                     confidence_rationale="faction keyword suffix — high signal")

        # --- monster ---
        for m in _MONSTER_RE.finditer(text):
            monster = m.group(1).strip()
            key = dedup_key("monster", monster.lower(), "creature_encountered")
            if key not in seen_dedup:
                seen_dedup.add(key)
                emit("monster", monster.lower(), "creature_encountered", m.group(0),
                     chunk, m.start(), m.end(), value=monster.lower())

        # --- treasure ---
        for m in _TREASURE_RE.finditer(text):
            item = m.group(1).strip()
            emit("treasure", item, "item_present", m.group(0),
                 chunk, m.start(), m.end(), value=item)
        for m in _TREASURE_CURRENCY_RE.finditer(text):
            emit("treasure", "currency", "currency_obtained", m.group(0),
                 chunk, m.start(), m.end(), value=m.group(0).strip())

        # --- clue ---
        for m in _CLUE_RE.finditer(text):
            emit("clue", "party", "discovered_clue", m.group(0),
                 chunk, m.start(), m.end())
        for m in _CLUE_PHRASE_RE.finditer(text):
            emit("clue", "party", "clue_implication", m.group(0),
                 chunk, m.start(), m.end())

        # --- plot_thread ---
        for m in _PLOT_THREAD_RE.finditer(text):
            raw = m.group(0).strip()
            emit("plot_thread", "party", "active_goal", raw,
                 chunk, m.start(), m.end())
        for m in _UNRESOLVED_RE.finditer(text):
            raw = m.group(0).strip()
            emit("plot_thread", "campaign", "unresolved_question", raw,
                 chunk, m.start(), m.end(),
                 confidence_override=_lower_confidence(
                     _confidence_for_source(artifact.source_type)),
                 confidence_rationale="explicitly flagged as unresolved")

        # --- injury_or_death ---
        for m in _INJURY_RE.finditer(text):
            name = m.group(1).strip()
            key = dedup_key("injury_or_death", name, "injury_event")
            if key not in seen_dedup:
                seen_dedup.add(key)
                emit("injury_or_death", name, "injury_or_death_event", m.group(0),
                     chunk, m.start(), m.end(),
                     confidence_override=_boost_confidence(
                         _confidence_for_source(artifact.source_type)),
                     confidence_rationale="explicit injury/death verb")

        # --- npc_status ---
        for m in _NPC_STATUS_RE.finditer(text):
            name = m.group(1).strip()
            key = dedup_key("npc_status", name, "status_change")
            if key not in seen_dedup:
                seen_dedup.add(key)
                emit("npc_status", name, "current_status", m.group(0),
                     chunk, m.start(), m.end())
        for m in _NPC_ALLIED_RE.finditer(text):
            name = m.group(1).strip()
            key = dedup_key("npc_status", name, "allied_with")
            if key not in seen_dedup:
                seen_dedup.add(key)
                emit("npc_status", name, "allied_with", m.group(0),
                     chunk, m.start(), m.end())

        # --- pc_condition ---
        for m in _PC_CONDITION_RE.finditer(text):
            subj = m.group(1).strip()
            emit("pc_condition", subj, "group_condition", m.group(0),
                 chunk, m.start(), m.end())
        for m in _PC_NAMED_CONDITION_RE.finditer(text):
            name = m.group(1).strip()
            emit("pc_condition", name, "pc_stat_change", m.group(0),
                 chunk, m.start(), m.end())

        # --- relationship_change ---
        for m in _RELATIONSHIP_RE.finditer(text):
            subj = m.group(1).strip()
            obj = m.group(2).strip()
            key = dedup_key("relationship_change", f"{subj}-{obj}", "relation")
            if key not in seen_dedup:
                seen_dedup.add(key)
                emit("relationship_change", subj, f"relationship_with_{obj}",
                     m.group(0), chunk, m.start(), m.end(),
                     value=obj)

        # --- lore ---
        for m in _LORE_RE.finditer(text):
            emit("lore", "world", "lore_statement", m.group(0),
                 chunk, m.start(), m.end(),
                 confidence_override=_lower_confidence(
                     _confidence_for_source(artifact.source_type)),
                 confidence_rationale="lore/legend phrasing — treat as supporting context")

        # --- continuity_note ---
        for m in _CONTINUITY_NOTE_RE.finditer(text):
            emit("continuity_note", "dm", "continuity_instruction", m.group(0),
                 chunk, m.start(), m.end(),
                 confidence_override=_boost_confidence(
                     _confidence_for_source(artifact.source_type)),
                 confidence_rationale="explicit DM continuity note")

        # --- contextual_explanation ---
        for m in _CONTEXT_EXPLANATION_RE.finditer(text):
            emit("contextual_explanation", "narrator", "provides_context",
                 m.group(0), chunk, m.start(), m.end(),
                 confidence_override=_lower_confidence(
                     _confidence_for_source(artifact.source_type)),
                 confidence_rationale="explanatory phrasing — contextual weight only")

    # Deduplicate plot_thread / clue by raw claim prefix (allow repetition within 60 chars)
    final_facts = _deduplicate_facts(facts)

    return ExtractorResult(
        artifact_id=artifact.artifact_id,
        artifact_title=artifact.title,
        source_type=artifact.source_type,
        evidence_role=artifact.evidence_role,
        total_chunks=len(chunks),
        total_facts=len(final_facts),
        facts=final_facts,
        extracted_at=datetime.datetime.utcnow(),
        warnings=warnings,
    )


def _deduplicate_facts(facts: List[ExtractedFact]) -> List[ExtractedFact]:
    """Remove near-duplicate facts (same category + subject + first 40 chars of raw_claim)."""
    seen: set = set()
    out: List[ExtractedFact] = []
    for f in facts:
        key = f"{f.fact_category}|{f.subject.lower()[:40]}|{f.raw_claim[:40].lower()}"
        if key not in seen:
            seen.add(key)
            out.append(f)
    return out


# ---------------------------------------------------------------------------
# Convenience: extract from raw text
# ---------------------------------------------------------------------------

def extract_from_text(
    title: str,
    raw_text: str,
    source_type: str = SourceType.DM_NOTES,
    author: Optional[str] = None,
    session_number: Optional[int] = None,
) -> ExtractorResult:
    """Convenience wrapper: construct a TextArtifact and extract all facts."""
    from storyteller.contract import new_artifact

    normalized = _normalize(raw_text)
    artifact = new_artifact(
        source_type=source_type,
        title=title,
        raw_text=raw_text,
        normalized_text=normalized,
        author=author,
        session_number=session_number,
    )
    chunks = chunk_artifact(artifact)
    return extract_facts(artifact, chunks)


def _normalize(text: str) -> str:
    """Light normalization: strip excess whitespace, normalize line endings."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # Collapse runs of 3+ blank lines to 2
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
