"""
Text Artifact Loaders — v1.0
==============================
Ingestion loaders for non-Zoom, non-Foundry textual campaign materials.

Implements the contract from text_artifact_contract.md / contract.py (t_67efd89f).

Supported formats (v1):
  .txt  — plain text (paragraph-based chunking, 800-char soft limit)
  .md   — Markdown with optional YAML frontmatter (H2-based chunking)

Usage
-----
    from loaders import load_file, load_inline, chunk_artifact, batch_load

    # Load from file
    artifact, chunks = load_file("dm_notes.md", source_type=SourceType.DM_NOTES)

    # Load from inline string
    artifact, chunks = load_inline(
        text="Gareth is the innkeeper at the Rusty Flagon.",
        title="Quick DM Note",
        source_type=SourceType.DM_NOTES,
    )

    # Batch load a directory
    results = batch_load(pathlib.Path("notes/"), source_type=SourceType.PLAYER_NOTES)
"""
from __future__ import annotations

import datetime
import logging
import pathlib
import re
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Contract import
# ---------------------------------------------------------------------------

from storyteller.contract import (
    CONTRACT_VERSION,
    ConfidenceLevel,
    DEFAULT_CONFIDENCE,
    EvidenceRole,
    SourceType,
    TextArtifact,
    TextArtifactLoadError,
    TextChunk,
    new_artifact,
    new_chunk,
)

log = logging.getLogger(__name__)

LOADER_VERSION = f"loaders-{CONTRACT_VERSION}"

# ---------------------------------------------------------------------------
# Supported extensions
# ---------------------------------------------------------------------------
SUPPORTED_EXTENSIONS = {".txt", ".md"}

# ---------------------------------------------------------------------------
# Chunking constants (per contract §8.1f)
# ---------------------------------------------------------------------------
TXT_CHUNK_SOFT_MAX = 800   # characters; plain-text paragraph chunks
MD_CHUNK_SOFT_MAX  = 1200  # characters; Markdown H2 section before sub-split


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _detect_and_read(path: pathlib.Path, source_type: str) -> Tuple[str, List[str]]:
    """Read *path* and return (raw_text, warnings).

    Tries UTF-8 first; falls back to latin-1 with a warning.
    Raises TextArtifactLoadError on I/O failure.
    """
    warnings: List[str] = []
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        warnings.append(
            f"UTF-8 decode failed for {path}; fell back to latin-1"
        )
        try:
            raw = path.read_text(encoding="latin-1")
        except Exception as exc:
            raise TextArtifactLoadError(
                f"{source_type}:{path} — encoding failure: {exc}"
            ) from exc
    except FileNotFoundError as exc:
        raise TextArtifactLoadError(
            f"{source_type}:{path} — file not found"
        ) from exc
    except PermissionError as exc:
        raise TextArtifactLoadError(
            f"{source_type}:{path} — permission denied: {exc}"
        ) from exc
    except OSError as exc:
        raise TextArtifactLoadError(
            f"{source_type}:{path} — I/O error: {exc}"
        ) from exc
    return raw, warnings


def _parse_yaml_frontmatter(text: str) -> Tuple[Dict, str, List[str]]:
    """Extract YAML frontmatter (---...---) from *text*.

    Returns (frontmatter_dict, body_text, warnings).
    If no frontmatter is present, returns ({}, text, []).
    Does NOT require PyYAML — uses a minimal inline parser for the keys
    we care about (author, session, date); unknown keys are warned.
    """
    warnings: List[str] = []
    fm: Dict = {}
    body = text

    # Detect YAML block: starts with "---\n" and ends at the next "---" line
    fm_match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?", text, re.DOTALL)
    if not fm_match:
        return fm, body, warnings

    fm_block = fm_match.group(1)
    body = text[fm_match.end():]

    KNOWN_KEYS = {"author", "session", "date", "title", "source_type", "tags"}

    for line in fm_block.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            warnings.append(f"Frontmatter: unparseable line {line!r}")
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        val = val.strip()
        # Strip inline quotes
        if len(val) >= 2 and val[0] in ('"', "'") and val[-1] == val[0]:
            val = val[1:-1]
        if key not in KNOWN_KEYS:
            warnings.append(f"Frontmatter: unknown key {key!r} (ignored)")
        fm[key] = val

    return fm, body, warnings


def _parse_session_date(raw: str) -> Tuple[Optional[datetime.date], List[str]]:
    """Parse a date string in YYYY-MM-DD or DD/MM/YYYY or MM/DD/YYYY.

    Returns (date, warnings). On parse failure returns (None, [warning]).
    """
    warnings: List[str] = []
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            return datetime.datetime.strptime(raw.strip(), fmt).date(), warnings
        except ValueError:
            continue
    warnings.append(f"Frontmatter: could not parse date {raw!r} — ignored")
    return None, warnings


def _detect_session_from_filename(name: str) -> Optional[int]:
    """Heuristic: extract session number from filename patterns like
    'session-12', 'session_12', 'ses12', 's12_notes', etc.
    Returns int or None.
    """
    m = re.search(r"(?:session|ses|s)[-_]?(\d{1,4})(?!\d)", name, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


def _detect_date_from_filename(name: str) -> Optional[datetime.date]:
    """Heuristic: find YYYY-MM-DD or YYYYMMDD in the filename stem."""
    m = re.search(r"(\d{4})[-_]?(\d{2})[-_]?(\d{2})", name)
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    return None


def _normalize(text: str) -> str:
    """Produce normalized_text per contract §8.1e:
    - Strip BOM
    - Normalize line endings to \\n
    - Collapse runs of blank lines to one
    - Decode HTML entities (minimal set)
    - Strip Markdown image syntax (keep alt text)
    - Do NOT strip headers or bullets
    """
    # BOM
    text = text.lstrip("\ufeff")
    # Line endings
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    # HTML entities (minimal)
    html_entities = {
        "&amp;": "&", "&lt;": "<", "&gt;": ">",
        "&quot;": '"', "&#39;": "'", "&nbsp;": " ",
        "&mdash;": "—", "&ndash;": "–", "&hellip;": "…",
    }
    for entity, ch in html_entities.items():
        text = text.replace(entity, ch)
    # Strip Markdown image syntax ![alt](url) → alt
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    # Collapse runs of 3+ blank lines to 2 (one empty line)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------

def _chunk_plain_text(artifact: TextArtifact, text: str) -> List[TextChunk]:
    """Paragraph-based chunking for .txt files.

    Split on blank lines; merge short trailing paragraphs upward;
    hard-split paragraphs longer than TXT_CHUNK_SOFT_MAX.
    """
    paragraphs = re.split(r"\n{2,}", text)
    chunks: List[TextChunk] = []
    buf: List[str] = []
    buf_len = 0
    char_cursor = 0
    chunk_starts: List[int] = []  # char_start for each pending para in buf

    def flush(buf: List[str], starts: List[int]) -> None:
        if not buf:
            return
        combined = "\n\n".join(buf)
        c_start = starts[0]
        c_end = c_start + len(combined)
        idx = len(chunks)
        chunks.append(new_chunk(artifact, idx, combined, c_start, c_end))

    for para in paragraphs:
        para = para.strip()
        if not para:
            # advance cursor over the blank line separator
            char_cursor += 2
            continue

        # Find actual char_start in the normalized_text by scanning forward
        pos = text.find(para, char_cursor)
        if pos == -1:
            pos = char_cursor
        para_start = pos
        para_end = pos + len(para)
        char_cursor = para_end

        # If paragraph itself exceeds soft max, hard-split it first
        if len(para) > TXT_CHUNK_SOFT_MAX:
            # Flush current buffer first
            flush(buf, chunk_starts)
            buf, chunk_starts, buf_len = [], [], 0

            # Split long paragraph into sentences or fixed windows
            sub_parts = _split_long_para(para)
            sub_cursor = para_start
            for sub in sub_parts:
                sub_pos = para.find(sub, sub_cursor - para_start)
                s_start = para_start + (sub_pos if sub_pos >= 0 else 0)
                s_end = s_start + len(sub)
                sub_cursor = s_end
                idx = len(chunks)
                chunks.append(new_chunk(artifact, idx, sub, s_start, s_end))
            continue

        # Will adding this para exceed the budget?
        sep_len = len("\n\n") if buf else 0
        if buf and buf_len + sep_len + len(para) > TXT_CHUNK_SOFT_MAX:
            flush(buf, chunk_starts)
            buf, chunk_starts, buf_len = [], [], 0

        buf.append(para)
        chunk_starts.append(para_start)
        buf_len += len(para) + (2 if buf else 0)

    flush(buf, chunk_starts)

    # If nothing at all (empty text), produce one empty chunk
    if not chunks:
        chunks.append(new_chunk(artifact, 0, text, 0, len(text)))

    return chunks


def _split_long_para(para: str, max_len: int = TXT_CHUNK_SOFT_MAX) -> List[str]:
    """Split a single long paragraph into sentence-boundary sub-chunks."""
    # Split on sentence-ending punctuation followed by space/end
    sentences = re.split(r"(?<=[.!?])\s+", para)
    parts: List[str] = []
    buf = ""
    for s in sentences:
        if not buf:
            buf = s
        elif len(buf) + 1 + len(s) <= max_len:
            buf += " " + s
        else:
            parts.append(buf)
            buf = s
    if buf:
        parts.append(buf)
    return parts or [para[:max_len], para[max_len:]]


def _chunk_markdown(artifact: TextArtifact, text: str) -> List[TextChunk]:
    """H2-based chunking for .md files.

    Split at ## headings; if a section exceeds MD_CHUNK_SOFT_MAX, split
    further at H3 or paragraph boundaries.
    """
    # Split into sections at each H2 boundary (keep the heading with section)
    # Pattern: line starting with "## " or "##\n"
    sections = re.split(r"(?m)^(?=## )", text)
    # The first section may be a preamble (before the first H2)

    chunks: List[TextChunk] = []
    char_cursor = 0

    for section in sections:
        if not section.strip():
            char_cursor += len(section)
            continue

        section_start = text.find(section, char_cursor)
        if section_start == -1:
            section_start = char_cursor
        char_cursor = section_start + len(section)

        # Extract the H2 heading for this section (if any)
        h2_match = re.match(r"^(##\s+.+)", section)
        heading_path = h2_match.group(1).strip() if h2_match else None

        # If section fits within soft max, emit as one chunk
        if len(section) <= MD_CHUNK_SOFT_MAX:
            idx = len(chunks)
            chunks.append(new_chunk(
                artifact, idx, section.strip(),
                section_start, section_start + len(section),
                heading_path=heading_path,
            ))
            continue

        # Section too large — sub-split at H3 or paragraphs
        sub_chunks = _split_md_section(artifact, section, section_start, heading_path)
        chunks.extend(sub_chunks)

    # Ensure chunk indices are contiguous (they may not be after extend)
    for i, c in enumerate(chunks):
        c.chunk_index = i
        c.chunk_id = c.chunk_id.rsplit(":chunk:", 1)[0] + f":chunk:{i}"
        # Update the registered id on the artifact
        if c.chunk_id not in artifact.chunk_ids:
            artifact.chunk_ids.append(c.chunk_id)

    if not chunks:
        chunks.append(new_chunk(artifact, 0, text, 0, len(text)))

    return chunks


def _split_md_section(
    artifact: TextArtifact,
    section: str,
    section_start: int,
    parent_heading: Optional[str],
) -> List[TextChunk]:
    """Sub-split an oversized Markdown H2 section at H3 or paragraph boundaries."""
    chunks: List[TextChunk] = []

    # Try H3 split first
    h3_parts = re.split(r"(?m)^(?=### )", section)
    if len(h3_parts) > 1:
        cursor = section_start
        for part in h3_parts:
            if not part.strip():
                cursor += len(part)
                continue
            part_start = section.find(part, cursor - section_start) + section_start
            if part_start < section_start:
                part_start = cursor
            cursor = part_start + len(part)

            h3_match = re.match(r"^(###\s+.+)", part)
            h3_heading = h3_match.group(1).strip() if h3_match else None
            heading_path = (
                f"{parent_heading} > {h3_heading}"
                if parent_heading and h3_heading
                else h3_heading or parent_heading
            )

            # If sub-part is still huge, fall back to paragraph split
            if len(part) > MD_CHUNK_SOFT_MAX:
                para_chunks = _split_md_by_paragraphs(
                    artifact, part, part_start, heading_path
                )
                chunks.extend(para_chunks)
            else:
                idx = len(chunks)
                chunks.append(new_chunk(
                    artifact, idx, part.strip(),
                    part_start, part_start + len(part),
                    heading_path=heading_path,
                ))
        return chunks

    # No H3 — fall back to paragraph splitting
    return _split_md_by_paragraphs(artifact, section, section_start, parent_heading)


def _split_md_by_paragraphs(
    artifact: TextArtifact,
    text: str,
    base_start: int,
    heading_path: Optional[str],
) -> List[TextChunk]:
    """Split a Markdown block by paragraph boundaries."""
    paragraphs = re.split(r"\n{2,}", text)
    chunks: List[TextChunk] = []
    buf: List[str] = []
    buf_starts: List[int] = []
    cursor = base_start

    def flush() -> None:
        if not buf:
            return
        combined = "\n\n".join(buf)
        idx = len(chunks)
        chunks.append(new_chunk(
            artifact, idx, combined,
            buf_starts[0], buf_starts[0] + len(combined),
            heading_path=heading_path,
        ))

    for para in paragraphs:
        para_stripped = para.strip()
        if not para_stripped:
            cursor += len(para) + 2
            continue
        pos = text.find(para_stripped, cursor - base_start)
        para_start = base_start + (pos if pos >= 0 else 0)
        cursor = para_start + len(para_stripped)

        sep = 2 if buf else 0
        current_len = sum(len(p) for p in buf) + 2 * max(0, len(buf) - 1)
        if buf and current_len + sep + len(para_stripped) > MD_CHUNK_SOFT_MAX:
            flush()
            buf, buf_starts = [], []

        buf.append(para_stripped)
        buf_starts.append(para_start)

    flush()
    return chunks


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def load_file(
    path: "str | pathlib.Path",
    source_type: str,
    *,
    author: Optional[str] = None,
    session_number: Optional[int] = None,
    session_date: Optional[datetime.date] = None,
    provenance_refs: Optional[List[str]] = None,
) -> Tuple[TextArtifact, List[TextChunk]]:
    """Load a .txt or .md file and return (TextArtifact, [TextChunk]).

    Raises TextArtifactLoadError on any unrecoverable failure.
    Records non-fatal issues in artifact.load_warnings.
    """
    path = pathlib.Path(path)
    ext = path.suffix.lower()

    if ext not in SUPPORTED_EXTENSIONS:
        raise TextArtifactLoadError(
            f"{source_type}:{path} — unsupported extension {ext!r}; "
            f"supported: {sorted(SUPPORTED_EXTENSIONS)}"
        )

    raw, warnings = _detect_and_read(path, source_type)

    # --- Frontmatter (Markdown only) ---
    fm: Dict = {}
    body = raw
    if ext == ".md":
        fm, body, fm_warnings = _parse_yaml_frontmatter(raw)
        warnings.extend(fm_warnings)

    # Resolve metadata: explicit args take priority over frontmatter over filename heuristics
    title = fm.get("title") or path.stem
    resolved_author = author or fm.get("author") or None

    resolved_session = session_number
    if resolved_session is None:
        raw_session = fm.get("session")
        if raw_session is not None:
            try:
                resolved_session = int(raw_session)
            except ValueError:
                warnings.append(
                    f"Frontmatter: could not parse session number {raw_session!r} — ignored"
                )
        if resolved_session is None:
            resolved_session = _detect_session_from_filename(path.name)

    resolved_date = session_date
    if resolved_date is None:
        raw_date = fm.get("date")
        if raw_date:
            resolved_date, date_warnings = _parse_session_date(raw_date)
            warnings.extend(date_warnings)
    if resolved_date is None:
        resolved_date = _detect_date_from_filename(path.name)

    # --- Normalize ---
    normalized = _normalize(body if ext == ".md" else raw)
    if not normalized.strip():
        raise TextArtifactLoadError(
            f"{source_type}:{path} — empty content after normalization"
        )

    # --- Small file warning (< 50 bytes) ---
    if len(normalized) < 50:
        warnings.append(
            f"Content is very short ({len(normalized)} chars); may be a stub"
        )

    # --- Build artifact ---
    artifact = new_artifact(
        source_type=source_type,
        title=title,
        raw_text=raw,
        normalized_text=normalized,
        path=str(path.resolve()),
        author=resolved_author,
        session_number=resolved_session,
        session_date=resolved_date,
        provenance_refs=provenance_refs,
        load_warnings=warnings,
        loader_version=LOADER_VERSION,
    )

    # --- Chunk ---
    if ext == ".md":
        chunks = _chunk_markdown(artifact, normalized)
    else:
        chunks = _chunk_plain_text(artifact, normalized)

    # Ensure chunk_ids are registered (new_chunk does this, but guard against
    # sub-split paths that bypass new_chunk's id-registration)
    for c in chunks:
        if c.chunk_id not in artifact.chunk_ids:
            artifact.chunk_ids.append(c.chunk_id)

    return artifact, chunks


def load_inline(
    text: str,
    title: str,
    source_type: str,
    *,
    author: Optional[str] = None,
    session_number: Optional[int] = None,
    session_date: Optional[datetime.date] = None,
    provenance_refs: Optional[List[str]] = None,
    fmt: str = "txt",
) -> Tuple[TextArtifact, List[TextChunk]]:
    """Load an inline text string (not a file) and return (TextArtifact, [TextChunk]).

    *fmt* must be 'txt' or 'md'. Defaults to 'txt'.
    Raises TextArtifactLoadError on empty/unrecoverable input.
    """
    fmt = fmt.lower().lstrip(".")
    if fmt not in ("txt", "md"):
        raise TextArtifactLoadError(
            f"{source_type}:<inline:{title}> — unsupported fmt {fmt!r}; "
            "use 'txt' or 'md'"
        )

    if not text or not text.strip():
        raise TextArtifactLoadError(
            f"{source_type}:<inline:{title}> — empty inline text"
        )

    warnings: List[str] = []
    fm: Dict = {}
    body = text

    if fmt == "md":
        fm, body, fm_warnings = _parse_yaml_frontmatter(text)
        warnings.extend(fm_warnings)
        resolved_title = fm.get("title") or title
    else:
        resolved_title = title

    resolved_author = author or fm.get("author") or None

    resolved_session = session_number
    if resolved_session is None and "session" in fm:
        try:
            resolved_session = int(fm["session"])
        except ValueError:
            warnings.append(
                f"Frontmatter: could not parse session number {fm['session']!r}"
            )

    resolved_date = session_date
    if resolved_date is None and "date" in fm:
        resolved_date, date_warnings = _parse_session_date(fm["date"])
        warnings.extend(date_warnings)

    normalized = _normalize(body if fmt == "md" else text)
    if not normalized.strip():
        raise TextArtifactLoadError(
            f"{source_type}:<inline:{title}> — empty content after normalization"
        )

    if len(normalized) < 50:
        warnings.append(
            f"Content is very short ({len(normalized)} chars); may be a stub"
        )

    artifact = new_artifact(
        source_type=source_type,
        title=resolved_title,
        raw_text=text,
        normalized_text=normalized,
        path=None,
        author=resolved_author,
        session_number=resolved_session,
        session_date=resolved_date,
        provenance_refs=provenance_refs,
        load_warnings=warnings,
        loader_version=LOADER_VERSION,
    )

    if fmt == "md":
        chunks = _chunk_markdown(artifact, normalized)
    else:
        chunks = _chunk_plain_text(artifact, normalized)

    for c in chunks:
        if c.chunk_id not in artifact.chunk_ids:
            artifact.chunk_ids.append(c.chunk_id)

    return artifact, chunks


def batch_load(
    directory: "str | pathlib.Path",
    source_type: str,
    *,
    extensions: Optional[List[str]] = None,
    recursive: bool = False,
    provenance_refs: Optional[List[str]] = None,
) -> Tuple[List[Tuple[TextArtifact, List[TextChunk]]], List[Dict]]:
    """Load all matching files from *directory*.

    Returns (successes, errors) where:
      successes — list of (TextArtifact, [TextChunk]) tuples
      errors    — list of dicts with keys: path, source_type, error

    Per contract §11: continues on failure; does NOT raise on individual file
    errors (each is recorded in errors list).
    """
    directory = pathlib.Path(directory)
    exts = {e.lower().lstrip(".") for e in (extensions or [])} or {"txt", "md"}
    exts = {"." + e for e in exts}

    if not directory.is_dir():
        raise TextArtifactLoadError(
            f"{source_type}:{directory} — not a directory or does not exist"
        )

    glob_fn = directory.rglob if recursive else directory.glob
    all_files = sorted(
        f for ext in exts for f in glob_fn(f"*{ext}") if f.is_file()
    )

    successes: List[Tuple[TextArtifact, List[TextChunk]]] = []
    errors: List[Dict] = []

    for fpath in all_files:
        try:
            result = load_file(fpath, source_type, provenance_refs=provenance_refs)
            successes.append(result)
        except TextArtifactLoadError as exc:
            log.warning("batch_load: failed to load %s: %s", fpath, exc)
            errors.append({
                "path": str(fpath),
                "source_type": source_type,
                "error": str(exc),
            })

    return successes, errors
