"""
LoreDocs Storage Layer

Manages the local filesystem and SQLite database that back all vault operations.
Storage is organized as:

    ~/.loredocs/
        config.json
        loredocs.db        (SQLite with FTS5)
        vaults/
            {vault_id}/
                docs/
                    {doc_id}/
                        current{.ext}
                        metadata.json
                        extracted.txt
                        history/
                            v1{.ext}
                            v2{.ext}
"""

import hashlib
import json
import logging
import math
import os
import platform
import re
import shutil
import sqlite3
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .fts_query import sanitize_fts_query, validate_fts_query
from .tiers import TierEnforcer, TierLimitError, get_tier, TIER_PRO  # noqa: F401 (re-exported)
from .version_storage import (
    HistoryDivergedError, RecoveryAbortedError, DocumentLockedError,
    LockUnusableError, HistoryBudgetExceededError,
    DocumentLock, DocContext, DocContextManager,
    SIDECAR_SCHEMA_VERSION, JOURNAL_SCHEMA_VERSION, MAX_SIDECAR_SIZE,
    TOMBSTONE_MULTIPLIER, CLOUD_SYNC_PREFIXES,
    FREE_RETENTION_DEPTH, FREE_HISTORY_BUDGET_MB,
    PRO_RETENTION_DEPTH, PRO_HISTORY_BUDGET_MB,
    _hash_file, _safe_write_json, _safe_write_bytes, _fsync_dir,
    _parse_version_number, _content_file_glob, _sidecar_glob,
    _fs_max_version, _sidecar_max_version, _all_evidenced_numbers,
    _read_highwater, _write_highwater, _read_reset_floor,
    _read_intent_journal, _write_intent_journal, _delete_intent_journal,
    _check_lock_health, _compute_retention_depth, _compute_history_budget,
    _vault_history_bytes, _should_warn_substrate, _timestamp_suffix,
    _validate_sidecar, _write_sidecar, _rotate_history_version,
    doc_context_cm,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Phase 2a: Deterministic link ID + per-vault circuit breaker
# ---------------------------------------------------------------------------

def _make_link_id(
    source_vault_id: str,
    source_doc_id: str,
    target_vault_id: str,
    target_doc_id: str,
    label: str,
) -> str:
    """Return a deterministic 16-char hex ID that covers the full UNIQUE key.

    The UNIQUE constraint on doc_links is (source_vault_id, source_doc_id,
    target_vault_id, target_doc_id, label). The ID is a SHA-1 hex digest of
    all five components so id collision always implies the same logical link.
    """
    raw = f"{source_vault_id}|{source_doc_id}|{target_vault_id}|{target_doc_id}|{label}"
    return hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()[:16]


_EMBD_THRESHOLD = 5
_EMBD_RESET_SECONDS = 1800

# vault_id -> (failure_count, circuit_open, opened_at)
_embd_circuits: Dict[str, Tuple[int, bool, float]] = {}


def _embd_check_circuit(vault_id: str) -> bool:
    state = _embd_circuits.get(vault_id, (0, False, 0.0))
    failures, open_, opened_at = state
    if not open_:
        return True
    reset_secs = int(os.environ.get("LOREDOCS_CIRCUIT_RESET_MINUTES", "30")) * 60
    if time.time() - opened_at >= reset_secs:
        _embd_circuits[vault_id] = (0, False, 0.0)
        return True
    return False


def _embd_record_success(vault_id: str) -> None:
    _embd_circuits.pop(vault_id, None)


def _embd_record_failure(vault_id: str) -> None:
    import logging
    failures, open_, opened_at = _embd_circuits.get(vault_id, (0, False, 0.0))
    if open_:
        _embd_circuits[vault_id] = (failures + 1, True, opened_at)
        return
    failures += 1
    if failures >= _EMBD_THRESHOLD:
        _embd_circuits[vault_id] = (failures, True, time.time())
        logging.getLogger(__name__).warning(
            "auto_link embedding circuit OPEN for vault=%r after %d failures. "
            "Will retry in 30 min.",
            vault_id, _EMBD_THRESHOLD,
        )
    else:
        _embd_circuits[vault_id] = (failures, False, 0.0)
        logging.getLogger(__name__).error(
            "auto_link_doc_embeddings failure %d/%d for vault=%r",
            failures, _EMBD_THRESHOLD, vault_id,
        )

_STOPWORDS = frozenset({
    "a", "about", "after", "again", "ago", "all", "also", "an", "and",
    "any", "are", "as", "at", "be", "been", "being", "but", "by", "can",
    "could", "did", "do", "does", "done", "down", "during", "each",
    "either", "every", "few", "for", "from", "get", "got", "had", "has",
    "have", "he", "her", "here", "him", "his", "how", "i", "if", "in",
    "into", "is", "it", "its", "just", "like", "may", "me", "more",
    "most", "my", "neither", "new", "no", "nor", "not", "now", "of",
    "off", "on", "once", "only", "or", "other", "our", "out", "over",
    "own", "per", "run", "s", "set", "she", "so", "some", "such", "t",
    "than", "that", "the", "their", "them", "then", "there", "these",
    "they", "this", "those", "through", "to", "too", "under", "up",
    "use", "used", "was", "we", "were", "what", "when", "where", "which",
    "while", "who", "will", "with", "would", "yet", "you", "your",
})


def _extract_keywords(text: str, top_n: int = 30) -> List[Tuple[str, int]]:
    """Extract top-N keywords from text using simple term frequency.

    Returns list of (term, frequency) tuples sorted descending by frequency.
    Only includes tokens of 3+ characters not in the stopword list.
    """
    if not text:
        return []
    tokens = re.findall(r'[a-z]{3,}', text.lower())
    counts: Dict[str, int] = {}
    for token in tokens:
        if token not in _STOPWORDS:
            counts[token] = counts.get(token, 0) + 1
    return sorted(counts.items(), key=lambda x: x[1], reverse=True)[:top_n]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_ROOT = Path.home() / ".loredocs"
CONFIG_FILE = "config.json"
DB_FILE = "loredocs.db"
VAULTS_DIR = "vaults"

DEFAULT_DB_FILENAMES = {
    "loreconvo": "sessions.db",
    "loredocs": "loredocs.db",
}

# Cross-product linking (Phase 2b, SH-10727)
# Increment when cross_product_links schema changes incompatibly.
CROSS_LINK_SCHEMA_VERSION = 1
# LoreConvo callers check >= REQUIRED_CROSS_LINK_SCHEMA_VERSION before using links.
REQUIRED_CROSS_LINK_SCHEMA_VERSION = 1
_CROSS_LINK_THRESHOLD = 0.80   # cosine similarity floor
_CROSS_LINK_L2_THRESHOLD = 0.6  # L2-normalized distance ceiling (cosine 0.80 ~ dist 0.632)
_CROSS_LINK_CAP = 5             # max cross-product links per session/doc
_CROSS_LINK_CAP_PER_DOC = 500   # max manual links to a single doc (WG-32 finding: unbounded growth up to 11,739)
_LIFETIME_AUTO_LINK_CAP = 500   # max total auto session links per doc (WG-32 D-31: lifetime cap going forward)
_CROSS_LINK_DEBOUNCE_SECS = 600 # 10-minute per-entity debounce
_CROSS_LINK_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"
_CROSS_LINK_EMBEDDING_DIM = 384

# SH-104967: cross_link_doc previously instantiated a fresh TextEmbedding per
# document, reloading the ONNX model (~0.14s init) once per imported file. Cache
# a single instance so a bulk import loads it exactly once.
_cross_link_embedder_cache: Dict[str, Any] = {}


def _get_cross_link_embedder() -> Any:
    """Return a cached singleton TextEmbedding for cross-product linking."""
    model_name = _CROSS_LINK_EMBEDDING_MODEL
    embedder = _cross_link_embedder_cache.get(model_name)
    if embedder is None:
        from fastembed import TextEmbedding as _TE
        embedder = _TE(model_name)
        _cross_link_embedder_cache[model_name] = embedder
    return embedder


# ---------------------------------------------------------------------------
# Document-endpoint auto-link rule (SH-106620, WG-32 D-40b)
# ---------------------------------------------------------------------------
# A document's auto session links are the cross_product_links rows where the
# document is the loredocs endpoint in EITHER direction:
#   loredocs -> loreconvo   written by VaultStorage.cross_link_doc (doc save)
#   loreconvo -> loredocs   written by LoreConvo's cross_link_session (session
#                           save) -- the dominant writer, ~99% of real rows.
# Counting one direction only is how 139 docs sat at up to 13,479 links while
# vault_trim_overcap_links reported over_cap_docs=0 (WG-32 D-40b). This block
# is the ONE derivation of the rule: every cap count, lowest-first ranking and
# over-cap grouping in this module calls these helpers. LoreConvo cannot
# import this package (isolated uvx install), so
# ron_skills/loreconvo/src/core/loredocs_bridge.py vendors a checked copy of
# the SQL and the cap; tests/test_loredocs_bridge.py::TestConstantSync
# asserts the copy matches this file.

_DOC_AUTO_LINK_ENDPOINTS = tuple(
    (f"{endpoint}_product = 'loredocs'", f"{endpoint}_id")
    for endpoint in ("source", "target")
)
_DOC_AUTO_LINK_SCOPE_SQL = "link_type = 'auto' AND (" + " OR ".join(
    predicate for predicate, _ in _DOC_AUTO_LINK_ENDPOINTS
) + ")"
_DOC_AUTO_LINK_DOC_ID_SQL = (
    f"CASE WHEN {_DOC_AUTO_LINK_ENDPOINTS[0][0]} "
    f"THEN {_DOC_AUTO_LINK_ENDPOINTS[0][1]} "
    f"ELSE {_DOC_AUTO_LINK_ENDPOINTS[1][1]} END"
)
_DOC_AUTO_LINK_SESSION_ID_SQL = (
    "CASE WHEN source_product = 'loreconvo' THEN source_id ELSE target_id END"
)
# Per-document form: same rule, written so the two (product, id) indexes apply.
_DOC_AUTO_LINK_WHERE_SQL = "link_type = 'auto' AND (" + " OR ".join(
    f"({predicate} AND {doc_id} = ?)"
    for predicate, doc_id in _DOC_AUTO_LINK_ENDPOINTS
) + ")"
# Lowest-similarity first; tie-break created_at, then the session endpoint
# (for loredocs->loreconvo rows that is target_id, the pre-SH-106620 order).
_DOC_AUTO_LINK_RANK_SQL = (
    "similarity_score ASC, created_at ASC, "
    + _DOC_AUTO_LINK_SESSION_ID_SQL + " ASC"
)
# SH-106805: one (session, doc) pair is one link whichever way the row points.
# Manual writes go loreconvo->loredocs; LoreDocs auto writes go
# loredocs->loreconvo. A writer that matches only its own direction misses the
# other side's row and lands a second row for the same pair. Params: the
# (source_product, source_id, target_product, target_id) tuple as written,
# then the same tuple with the two endpoints swapped. Vendored in
# loreconvo.core.loredocs_bridge; TestConstantSync asserts byte equality.
_CROSS_LINK_PAIR_WHERE_SQL = (
    "(source_product = ? AND source_id = ? AND target_product = ? AND target_id = ?)"
    " OR "
    "(target_product = ? AND target_id = ? AND source_product = ? AND source_id = ?)"
)


def count_doc_auto_links(conn: sqlite3.Connection, doc_id: str) -> int:
    """Number of auto session links on ``doc_id``, both directions."""
    return conn.execute(
        f"SELECT COUNT(*) FROM cross_product_links WHERE {_DOC_AUTO_LINK_WHERE_SQL}",
        (doc_id, doc_id),
    ).fetchone()[0]


# SH-106862 #5: the per-doc fan-out cap counted only doc-as-target rows, so a
# link whose row points doc->session (the doc as source endpoint) was invisible
# to it. Count the document endpoint in EITHER direction, mirroring the auto
# cap's either-direction rule (_DOC_AUTO_LINK_ENDPOINTS), so a doc cannot be
# fanned out past the cap through reverse-direction rows.
_DOC_LINK_EITHER_WHERE_SQL = "(" + " OR ".join(
    f"({predicate} AND {doc_id} = ?)"
    for predicate, doc_id in _DOC_AUTO_LINK_ENDPOINTS
) + ")"


def count_doc_links_either_direction(conn: sqlite3.Connection, doc_id: str) -> int:
    """Number of cross-product links on ``doc_id``, both directions."""
    return conn.execute(
        f"SELECT COUNT(*) FROM cross_product_links WHERE {_DOC_LINK_EITHER_WHERE_SQL}",
        (doc_id, doc_id),
    ).fetchone()[0]


def doc_auto_links_lowest_first(
    conn: sqlite3.Connection, doc_id: str, limit: Optional[int] = None
) -> List[sqlite3.Row]:
    """``doc_id``'s auto session links (both directions) as rows of
    ``(id, similarity_score)``, lowest similarity first."""
    sql = (
        f"SELECT id, similarity_score FROM cross_product_links "
        f"WHERE {_DOC_AUTO_LINK_WHERE_SQL} ORDER BY {_DOC_AUTO_LINK_RANK_SQL}"
    )
    params: tuple = (doc_id, doc_id)
    if limit is not None:
        sql += " LIMIT ?"
        params = params + (limit,)
    return conn.execute(sql, params).fetchall()


def overcap_docs(conn: sqlite3.Connection, cap: int) -> List[sqlite3.Row]:
    """Rows of ``(doc_id, cnt)`` for every document whose auto session links
    (both directions) exceed ``cap``."""
    return conn.execute(
        f"""SELECT {_DOC_AUTO_LINK_DOC_ID_SQL} AS doc_id, COUNT(*) AS cnt
            FROM cross_product_links
            WHERE {_DOC_AUTO_LINK_SCOPE_SQL}
            GROUP BY doc_id
            HAVING cnt > ?""",
        (cap,),
    ).fetchall()


# Cap on find_related_docs() results (WG-32 D-10 median-result-count floor <= 15)
FIND_RELATED_MAX_RESULTS = 15

# File size limits (bytes)
MAX_FILE_SIZE = 30 * 1024 * 1024  # 30 MB per file (matches Claude Projects)
# Decompressed-size cap for a single worksheet XML member during the formula
# scan (SH-106862 #1). Real worksheets are a few MB; this only bounds a
# crafted zip-bomb member.
_XLSX_MEMBER_MAX_UNCOMPRESSED = 128 * 1024 * 1024  # 128 MB per worksheet XML


# ---------------------------------------------------------------------------
# Cross-product path discovery (Phase 2b)
# ---------------------------------------------------------------------------

class DiscoveryError(Exception):
    """Raised when an env-var DB path override is set but invalid."""


def _readonly_sqlite_uri(path: Path) -> str:
    """Build a read-only SQLite URI with the filesystem path URL-encoded.

    A bare f-string ``file:{path}?mode=ro`` breaks when the path contains
    spaces or URI-special characters (``?``, ``#``, ``%``), which sqlite3
    would then interpret as URI syntax instead of path text. quote() encodes
    those while leaving ``/`` path separators intact (SH-105513 B3).
    """
    from urllib.parse import quote
    return f"file:{quote(str(path), safe='/')}?mode=ro"


def discover_product_db(product: str) -> Optional[Path]:
    """Return the DB path for another Lore product, or None if not installed.

    Checks the <PRODUCT>_DB_PATH env var first (for testing / non-default install).
    Validated env paths must be under $HOME, end in .db, and be readable SQLite.

    Raises DiscoveryError only when the env var is explicitly set but the path
    fails validation (misconfiguration signal worth surfacing). Returns None
    silently when the product is simply not installed.
    """
    import logging as _logging
    log = _logging.getLogger(__name__)

    env_key = f"{product.upper().replace('-', '_')}_DB_PATH"
    env_override = os.environ.get(env_key)
    if env_override:
        p = Path(env_override)
        home = Path.home()
        try:
            p.resolve().relative_to(home.resolve())
        except ValueError:
            raise DiscoveryError(
                f"{env_key}={env_override!r} is outside $HOME -- refusing to open it"
            )
        if p.suffix != ".db":
            raise DiscoveryError(
                f"{env_key}={env_override!r} does not end in .db -- check the path"
            )
        if not p.exists():
            raise DiscoveryError(
                f"{env_key}={env_override!r} set but file does not exist. "
                f"Check {product} installation or unset {env_key}."
            )
        # Validate it is a readable SQLite file
        try:
            import sqlite3 as _sqlite3
            c = _sqlite3.connect(_readonly_sqlite_uri(p), uri=True)
            c.execute("SELECT 1")
            c.close()
        except Exception as exc:
            raise DiscoveryError(
                f"{env_key}={env_override!r} is not a readable SQLite file: {exc}"
            )
        return p

    default = Path.home() / f".{product}" / DEFAULT_DB_FILENAMES.get(product, f"{product}.db")
    if default.exists():
        log.debug("discover_product_db: found %s at default path", product)
        return default
    log.debug("discover_product_db: %s not installed (default path absent)", product)
    return None

# Free tier limits
FREE_MAX_VAULTS = 3
FREE_MAX_DOCS_PER_VAULT = 50
FREE_MAX_STORAGE_BYTES = 500 * 1024 * 1024  # 500 MB total
FREE_MAX_VERSIONS = 5


# ---------------------------------------------------------------------------
# Text extraction helpers
# ---------------------------------------------------------------------------

# Suffixes extract_text reads directly as UTF-8 text.
TEXT_NATIVE_SUFFIXES = (
    ".txt", ".md", ".csv", ".html", ".htm", ".json", ".xml",
    ".py", ".js", ".ts", ".sql", ".yaml", ".yml", ".toml",
    ".ini", ".cfg", ".conf", ".log", ".sh", ".bat", ".ps1",
)

# Rich document suffixes extract_text handles via format-specific libraries.
RICH_DOCUMENT_SUFFIXES = (".pdf", ".docx", ".xlsx", ".pptx")


def extraction_supported(suffix: str) -> bool:
    """True when extract_text can produce searchable text for this suffix.

    SH-106649: the single answer to "can a file of this type be ingested by
    path?" -- server.py path-based add/update consult this instead of
    re-listing the suffixes extract_text understands.
    """
    return suffix.lower() in TEXT_NATIVE_SUFFIXES or suffix.lower() in RICH_DOCUMENT_SUFFIXES


def _xlsx_has_formulas(file_path: Path) -> bool:
    """True when any worksheet XML inside the workbook carries a formula tag.

    A raw byte scan of the zip members is far cheaper than a second XML parse,
    so the formula fallback pass in _extract_xlsx only runs when it can
    change the output. Each worksheet member is streamed in fixed chunks (not
    read whole via zf.read) and stops at a decompressed-byte cap, so a crafted
    .xlsx whose worksheet XML decompresses to an absurd size cannot exhaust
    memory (SH-106862 #1).
    """
    import zipfile
    with zipfile.ZipFile(str(file_path)) as zf:
        for name in zf.namelist():
            if name.startswith("xl/worksheets/") and name.endswith(".xml"):
                if _zip_member_has_formula(zf, name, _XLSX_MEMBER_MAX_UNCOMPRESSED):
                    return True
    return False


def _zip_member_has_formula(zf, name: str, max_bytes: int) -> bool:
    """Stream zip member ``name`` and return True when it holds a formula tag.

    Reads fixed-size chunks so the member is never fully materialized in
    memory, and returns False (no formula) once ``max_bytes`` decompressed
    bytes have been scanned -- a bounded degrade for an absurdly large
    worksheet member. The two-byte tail carries across chunk boundaries so a
    ``<f>`` / ``<f `` tag split between chunks is still detected.
    """
    tail = b""
    total = 0
    with zf.open(name) as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return False
            blob = tail + chunk
            if b"<f>" in blob or b"<f " in blob:
                return True
            tail = blob[-2:]
    return False


def _xlsx_row_cells(values_row, formulas_row) -> List[str]:
    """Render one worksheet row as strings, trailing blanks removed.

    Formula-cell policy (SH-106651): the cached result wins when the file has
    one (``data_only=True`` pass). A formula cell with no cached value -- a
    workbook saved by openpyxl or any writer that does not recalculate --
    falls back to the formula text itself (``=SUM(A1:A3)``) so the cell is
    still searchable instead of extracting as empty.
    """
    cells: List[str] = []
    for idx, value in enumerate(values_row):
        if value is None and formulas_row is not None and idx < len(formulas_row):
            formula = formulas_row[idx]
            if isinstance(formula, str) and formula.startswith("="):
                value = formula
        cells.append("" if value is None else str(value))
    # Sparse sheets pad every row to the widest column; drop the trailing
    # blanks so a two-value row does not end in a run of tab characters.
    while cells and cells[-1] == "":
        cells.pop()
    return cells


def _extract_xlsx(file_path: Path) -> str:
    import openpyxl
    wb_values = openpyxl.load_workbook(str(file_path), read_only=True, data_only=True)
    wb_formulas = None
    if _xlsx_has_formulas(file_path):
        wb_formulas = openpyxl.load_workbook(str(file_path), read_only=True, data_only=False)
    try:
        text_parts = []
        for sheet_name in wb_values.sheetnames:
            ws_values = wb_values[sheet_name]
            text_parts.append(f"[Sheet: {sheet_name}]")
            values_rows = ws_values.iter_rows(values_only=True)
            if wb_formulas is not None:
                formula_rows = wb_formulas[sheet_name].iter_rows(values_only=True)
            else:
                formula_rows = None
            for values_row in values_rows:
                formulas_row = next(formula_rows, None) if formula_rows is not None else None
                cells = _xlsx_row_cells(values_row, formulas_row)
                if cells:
                    text_parts.append("\t".join(cells))
        return "\n".join(text_parts)
    finally:
        wb_values.close()
        if wb_formulas is not None:
            wb_formulas.close()


def _extract_pdf(file_path: Path) -> str:
    import pdfplumber
    text_parts = []
    with pdfplumber.open(file_path) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text()
            if page_text:
                text_parts.append(page_text)
    return "\n\n".join(text_parts)


def _extract_docx(file_path: Path) -> str:
    import docx
    doc = docx.Document(str(file_path))
    return "\n\n".join(p.text for p in doc.paragraphs if p.text.strip())


def _extract_pptx(file_path: Path) -> str:
    from pptx import Presentation
    prs = Presentation(str(file_path))
    text_parts = []
    for i, slide in enumerate(prs.slides, 1):
        text_parts.append(f"[Slide {i}]")
        for shape in slide.shapes:
            if shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    text = paragraph.text.strip()
                    if text:
                        text_parts.append(text)
    return "\n\n".join(text_parts)


_RICH_EXTRACTORS = {
    ".pdf": _extract_pdf,
    ".docx": _extract_docx,
    ".xlsx": _extract_xlsx,
    ".pptx": _extract_pptx,
}


def _rich_text_is_empty(suffix: str, text: str) -> bool:
    """True when a rich-format extraction carries nothing but its own markers.

    An xlsx with only ``[Sheet: ...]`` lines or a pptx with only ``[Slide N]``
    lines parsed fine but yielded no searchable content.
    """
    if suffix == ".xlsx":
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return all(ln.startswith("[Sheet: ") for ln in lines)
    if suffix == ".pptx":
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return all(ln.startswith("[Slide ") for ln in lines)
    return not text.strip()


def extract_text_with_status(file_path: Path,
                             display_name: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """Extract searchable text and report when extraction did not succeed.

    Returns ``(text, warning)``. ``warning`` is None on success, otherwise a
    one-line explanation. For rich documents (PDF, DOCX, XLSX, PPTX) a parse
    failure or a parse that yields no text both produce a warning instead of
    an indistinguishable empty string (SH-106651). Text-native formats warn
    only when the file cannot be read. Binary/image/audio formats return
    ``("", None)``: no extraction is attempted, so none failed.

    ``display_name`` is the name used in the warning; storage callers pass
    the document's original filename because the file on disk is always
    ``current{ext}``.
    """
    suffix = file_path.suffix.lower()
    display_name = display_name or file_path.name

    if suffix in TEXT_NATIVE_SUFFIXES:
        try:
            return file_path.read_text(encoding="utf-8", errors="replace"), None
        except Exception as exc:
            return "", f"text extraction failed for {display_name}: {exc.__class__.__name__}: {exc}"

    extractor = _RICH_EXTRACTORS.get(suffix)
    if extractor is None:
        return "", None

    try:
        text = extractor(file_path)
    except Exception as exc:
        return "", f"text extraction failed for {display_name}: {exc.__class__.__name__}: {exc}"
    if _rich_text_is_empty(suffix, text):
        return text, f"text extraction produced no text for {display_name}"
    return text, None


def extract_text(file_path: Path) -> str:
    """Extract searchable text from a file based on its extension.

    For text-native formats, reads the file directly.
    For rich documents (PDF, DOCX, XLSX, PPTX), uses appropriate libraries.
    For binary/image/audio files, returns empty string (no extraction in v1).
    Callers that need to know WHY the text is empty use
    ``extract_text_with_status``.
    """
    return extract_text_with_status(file_path)[0]


# ---------------------------------------------------------------------------
# Database setup
# ---------------------------------------------------------------------------

def _is_in_memory_db(db_path) -> bool:
    """True for in-memory SQLite databases.

    In-memory databases cannot use WAL -- ``PRAGMA journal_mode=WAL`` always
    returns "memory" -- and there is no file for a second client to lock into a
    conflicting mode, so the WAL mixing guard does not apply to them. The guard
    keys on the configured path (not the returned mode) so a file DB that fails
    WAL still raises.
    """
    p = str(db_path)
    if p == ":memory:":
        return True
    if p.startswith("file:"):
        return ":memory:" in p or "mode=memory" in p
    return False


def _init_db(db_path: Path) -> None:
    """Create the SQLite database with FTS5 tables if they don't exist."""
    conn = sqlite3.connect(str(db_path))
    row = conn.execute("PRAGMA journal_mode=WAL").fetchone()
    actual_mode = row[0] if row else "unknown"
    if actual_mode != "wal" and not _is_in_memory_db(db_path):
        logger.warning(
            "Database at '%s' fell back to journal mode '%s' (WAL unavailable); "
            "continuing without WAL. This is expected on network/FUSE filesystems "
            "or other environments without shared-memory support. Concurrent write "
            "throughput may be reduced until WAL mode can be established. "
            "Close all other LoreDocs connections if you expected WAL here.",
            db_path, actual_mode,
        )
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS vaults (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            archived INTEGER DEFAULT 0,
            tags TEXT DEFAULT '[]',
            linked_projects TEXT DEFAULT '[]',
            injection_cap_tokens INTEGER DEFAULT NULL
                CHECK(injection_cap_tokens IS NULL OR injection_cap_tokens > 0)
        );

        CREATE TABLE IF NOT EXISTS documents (
            id TEXT PRIMARY KEY,
            vault_id TEXT NOT NULL,
            name TEXT NOT NULL,
            original_filename TEXT NOT NULL,
            file_extension TEXT DEFAULT '',
            category TEXT DEFAULT 'general',
            priority TEXT DEFAULT 'normal',
            tags TEXT DEFAULT '[]',
            notes TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            file_size_bytes INTEGER DEFAULT 0,
            version_count INTEGER DEFAULT 1,
            deleted INTEGER DEFAULT 0,
            origin_system TEXT DEFAULT NULL,
            origin_id TEXT DEFAULT NULL,
            -- CHECK for new DBs only; ALTER TABLE ADD COLUMN cannot add CHECK.
            -- Application-layer enforcement via _validate_origin_system() covers
            -- existing DBs that get origin_system via migration.
            CHECK (origin_system IS NULL OR (origin_system != '' AND LENGTH(origin_system) > 0)),
            FOREIGN KEY (vault_id) REFERENCES vaults(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS doc_links (
            id TEXT PRIMARY KEY,
            source_vault_id TEXT NOT NULL,
            source_doc_id TEXT NOT NULL,
            target_vault_id TEXT NOT NULL,
            target_doc_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (source_vault_id) REFERENCES vaults(id),
            FOREIGN KEY (target_vault_id) REFERENCES vaults(id)
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS doc_fts USING fts5(
            doc_id,
            vault_id,
            name,
            content,
            tags,
            notes,
            content_rowid='rowid'
        );

        CREATE INDEX IF NOT EXISTS idx_documents_vault ON documents(vault_id);
        CREATE INDEX IF NOT EXISTS idx_documents_deleted ON documents(deleted);
        CREATE INDEX IF NOT EXISTS idx_documents_category ON documents(category);
        CREATE INDEX IF NOT EXISTS idx_doc_links_target ON doc_links(target_doc_id);

        -- FTS sync triggers: keep doc_fts in sync with documents for UPDATE and DELETE.
        -- INSERT sync is handled by application code (content column requires extracted
        -- text from disk that is not available in the documents table row).
        CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
            UPDATE doc_fts SET
                vault_id = new.vault_id,
                name = new.name,
                tags = new.tags,
                notes = new.notes
            WHERE doc_id = new.id;
        END;

        CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
            DELETE FROM doc_fts WHERE doc_id = old.id;
        END;
    """)

    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Schema migrations (safe to run on every startup)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Notion import bridge -- provenance data model (SH-13220, proposal r5)
# PART:data-model: schema migration + provenance model
# ---------------------------------------------------------------------------

VALID_ORIGIN_SYSTEMS = frozenset({"notion"})
# Extended as new importers land: VALID_ORIGIN_SYSTEMS | {"obsidian", "evernote", ...}

ORIGIN_ID_MAX_BYTES = 255


class MigrationConformanceError(Exception):
    """Raised when a migration conformance pass detects data that would violate
    a new constraint.  The migration is ABORTED; no schema changes are applied.
    The operator must resolve the conflict explicitly (e.g. --force-dedup).
    """

    def __init__(self, message, duplicates=None, count=0):
        super().__init__(message)
        self.duplicates = duplicates or []
        self.count = count


def _validate_origin_system(origin_system):
    """Validate origin_system before any INSERT/UPDATE that writes a non-NULL
    value.  Enforces registry membership AND rejects empty string.

    NULL is the local-origin sentinel and is always valid.
    Raises ValueError on invalid values.
    """
    if origin_system is None:
        return  # NULL = locally created; always valid
    if origin_system == '':
        raise ValueError(
            "origin_system must be a non-empty string or NULL; "
            "empty string is not valid (would bypass dedup index)"
        )
    if origin_system not in VALID_ORIGIN_SYSTEMS:
        raise ValueError(
            f"Unknown origin_system {origin_system!r}. "
            f"Valid values: {sorted(VALID_ORIGIN_SYSTEMS)}. "
            f"Adding a new importer? Extend VALID_ORIGIN_SYSTEMS first."
        )


def normalize_origin_id(origin_system, raw_id):
    """Canonical origin_id normalization.  All importers must call this before
    storage.

    Notion: lowercase UUID without dashes (32 hex chars).
    HTTP-URL-based systems: lowercase URL, query strings stripped.
    Opaque ID systems: lowercase string, max 255 chars.
    """
    if origin_system == "notion":
        clean = raw_id.replace("-", "").lower()
        if len(clean) != 32 or not all(c in "0123456789abcdef" for c in clean):
            raise ValueError(f"Invalid Notion UUID: {raw_id!r}")
        return clean
    import urllib.parse
    lowered = raw_id.lower()
    encoded = urllib.parse.quote(lowered, safe="a-z0-9_.~-")
    if len(encoded.encode("utf-8")) > ORIGIN_ID_MAX_BYTES:
        raise ValueError(
            f"origin_id for {origin_system} exceeds "
            f"{ORIGIN_ID_MAX_BYTES} bytes: {repr(raw_id)[:80]}"
        )
    return encoded


def _column_exists(conn, table, column):
    """Check if a column exists in a table using PRAGMA table_info.

    Uses PRAGMA table_info (binary existence test), NOT sqlite_master DDL
    substring search which breaks on column renames, case variation, and
    manual schema drift.
    """
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    # Each row: (cid, name, type, notnull, dflt_value, pk)
    return any(row[1] == column for row in rows)


def _bootstrap_schema_migrations(conn):
    """One-time bootstrap when schema_migrations table is absent.

    Uses PRAGMA table_info for column existence; NOT sqlite_master DDL
    substring search.

    [r5/H7 RISK-ACCEPT] Bootstrap infers v1-v3 from single-column existence
    tests.  Reopen condition: first field report of mis-bootstrapped
    schema_migrations, or any future migration whose detection is NOT a
    single-column existence test, requires a per-version fingerprint design.
    """
    v1_applied = _column_exists(conn, 'documents', 'last_cross_linked_at')
    # v2 and v3 had no schema changes; all databases from v0.1.5+ qualify
    v2_applied = v1_applied  # v2 required v1 first
    v3_applied = v1_applied  # v3 required v1 first
    with conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        for version, applied in [(1, v1_applied), (2, v2_applied), (3, v3_applied)]:
            if applied:
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) "
                    "VALUES (?, datetime('now'))",
                    (version,)
                )


def _migrate_notion_provenance(conn, force_dedup=False):
    """Add origin_system, origin_id columns, conformance pass, UNIQUE index.

    Version 4 migration.  Uses SAVEPOINT for explicit transaction control
    so DDL (ALTER TABLE, CREATE INDEX) is transactional.  Python's sqlite3
    module in its default (legacy) isolation mode may auto-commit DDL
    outside explicit transactions; SAVEPOINT starts an implicit
    transaction if none is active, making DDL rollback possible on
    failure.

    [r5/H1] Count-first-then-decide: the conformance pass SELECT COUNTs
    duplicate tuples BEFORE any delete.  If count > 0, ABORT with
    MigrationConformanceError instead of silently deleting user documents.
    Only --force-dedup performs the dedup DELETE (keep MIN(rowid)).
    """
    conn.execute("SAVEPOINT notion_prov")
    try:
        # Add columns only if they don't already exist.  Fresh DBs get
        # them from _init_db CREATE TABLE; existing DBs get them here.
        if not _column_exists(conn, 'documents', 'origin_system'):
            conn.execute(
                "ALTER TABLE documents ADD COLUMN origin_system TEXT DEFAULT NULL"
            )
        if not _column_exists(conn, 'documents', 'origin_id'):
            conn.execute(
                "ALTER TABLE documents ADD COLUMN origin_id TEXT DEFAULT NULL"
            )

        # [r5/H1] Conformance COUNT -- detect duplicate (vault_id,
        # origin_system, origin_id) tuples BEFORE the UNIQUE constraint.
        # No delete is ever issued implicitly.
        dup_count = conn.execute(
            "SELECT COUNT(*) FROM documents "
            "WHERE origin_system IS NOT NULL "
            "  AND rowid NOT IN ("
            "    SELECT MIN(rowid) FROM documents "
            "    WHERE origin_system IS NOT NULL "
            "    GROUP BY vault_id, origin_system, origin_id"
            ")"
        ).fetchone()[0]

        if dup_count > 0 and not force_dedup:
            # Gather the offending tuples for the error message, then
            # raise.  The SAVEPOINT rollback undoes the ALTER TABLE
            # statements -- no schema change persists.
            dup_rows = conn.execute(
                "SELECT vault_id, origin_system, origin_id, COUNT(*) as n "
                "FROM documents WHERE origin_system IS NOT NULL "
                "GROUP BY vault_id, origin_system, origin_id "
                "HAVING COUNT(*) > 1"
            ).fetchall()
            duplicates = [
                {
                    "vault_id": r[0],
                    "origin_system": r[1],
                    "origin_id": r[2],
                    "row_count": r[3],
                }
                for r in dup_rows
            ]
            raise MigrationConformanceError(
                f"Migration v4 aborted: {dup_count} duplicate "
                f"(vault_id, origin_system, origin_id) tuple(s) would "
                f"violate the new UNIQUE index. "
                f"Run 'loredocs migrate --force-dedup' to deduplicate "
                f"(keep MIN(rowid)) and retry. "
                f"Affected tuples: {duplicates[:10]}",
                duplicates=duplicates,
                count=dup_count,
            )

        if dup_count > 0 and force_dedup:
            # Explicit opt-in: deduplicate keeping MIN(rowid).
            conn.execute(
                "DELETE FROM documents "
                "WHERE origin_system IS NOT NULL "
                "AND rowid NOT IN ("
                "  SELECT MIN(rowid) FROM documents "
                "  WHERE origin_system IS NOT NULL "
                "  GROUP BY vault_id, origin_system, origin_id"
                ")"
            )

        # UNIQUE partial index: safe after conformance pass.
        # Partial scope (WHERE origin_system IS NOT NULL) means NULL
        # origin_system rows (locally created docs) are excluded from
        # dedup.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_documents_origin_unique "
            "ON documents(vault_id, origin_system, origin_id) "
            "WHERE origin_system IS NOT NULL"
        )
        conn.execute(
            "INSERT OR REPLACE INTO schema_migrations(version, applied_at) "
            "VALUES (4, datetime('now'))"
        )
        conn.execute("RELEASE SAVEPOINT notion_prov")
    except Exception:
        # Roll back ALL changes (ALTER TABLE, CREATE INDEX, version row)
        # so no partial v4 state persists.  This is the transactional
        # guarantee: either all steps commit or none do.
        try:
            conn.execute("ROLLBACK TO SAVEPOINT notion_prov")
            conn.execute("RELEASE SAVEPOINT notion_prov")
        except Exception:
            pass  # Best-effort rollback; original error is re-raised
        raise


def _get_connection_file_path(conn) -> str:
    """Extract the on-disk path for the 'main' database from an open connection.

    Returns empty string for in-memory databases. Deriving the migration lock
    path from the connection itself (rather than trusting a caller-supplied
    path argument) means the lock always targets the file the connection is
    actually writing to.
    """
    rows = conn.execute("PRAGMA database_list").fetchall()
    for row in rows:
        if row[1] == "main":
            return row[2]
    raise RuntimeError("No 'main' database found in connection's database list")


def _acquire_migration_lock(lock_fd):
    """Cross-platform exclusive lock: fcntl.flock on POSIX, msvcrt.locking on Windows.

    Mirrors CheckpointManager's platform split (notion_checkpoint.py). LK_LOCK
    blocks until the lock is acquired (up to 10 one-second retries on Windows,
    then raises OSError); flock blocks until acquired on POSIX. No busy-loop
    needed on either platform.
    """
    if platform.system() == "Windows":
        import msvcrt
        lock_fd.seek(0)
        msvcrt.locking(lock_fd.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl
        fcntl.flock(lock_fd, fcntl.LOCK_EX)


def _release_migration_lock(lock_fd):
    if platform.system() == "Windows":
        import msvcrt
        lock_fd.seek(0)
        msvcrt.locking(lock_fd.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(lock_fd, fcntl.LOCK_UN)


def _run_migrations_locked(conn, force_dedup=False):
    """Run versioned migrations using the schema_migrations tracking table.

    Bootstrap assigns versions 1-3 based on column existence when
    schema_migrations is absent.  After bootstrap, apply any missing
    migrations in version order.
    """
    has_migrations_table = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='schema_migrations'"
    ).fetchone() is not None
    if not has_migrations_table:
        _bootstrap_schema_migrations(conn)
    applied = {
        row[0] for row in conn.execute(
            "SELECT version FROM schema_migrations"
        )
    }
    if 4 not in applied:
        _migrate_notion_provenance(conn, force_dedup=force_dedup)


def _migrate_db(db_path: Path) -> None:
    """Apply incremental schema migrations that are safe to run repeatedly."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    row = conn.execute("PRAGMA journal_mode").fetchone()
    actual_mode = row[0] if row else "unknown"
    if actual_mode != "wal" and not _is_in_memory_db(db_path):
        logger.warning(
            "Database at '%s' is in journal mode '%s' (WAL expected); continuing "
            "in fallback mode. This is expected on network/FUSE filesystems or "
            "other environments without shared-memory support. Concurrent write "
            "throughput may be reduced until WAL mode can be established.",
            db_path, actual_mode,
        )

    # Acquire file-level cross-process lock BEFORE any migrations.
    # All migrations (v0.2+) must run inside this lock to prevent concurrent
    # processes from racing on schema changes (SH-106171).
    file_path = _get_connection_file_path(conn)
    if file_path:
        lock_path = file_path + ".migrationlock"
        with open(lock_path, "w") as lock_fd:
            _acquire_migration_lock(lock_fd)
            try:
                _run_all_migrations(conn, db_path)
            finally:
                _release_migration_lock(lock_fd)
        # SH-101414: a leftover .migrationlock file is litter, not a blocker.
        # flock is released by the OS when the fd closes -- even on a crash --
        # so a stale lock FILE never blocks the next startup. Remove it after
        # a clean run to keep the data dir tidy. (Unlink-after-release has a
        # narrow race where a third process could open a fresh lock file while
        # a second is still blocked on the old inode; migrations are versioned
        # and idempotent, and SQLite serializes the writes, so the worst case
        # is redundant work, not corruption.)
        try:
            Path(lock_path).unlink()
        except OSError:
            pass
    else:
        # In-memory DB: no cross-process lock needed
        _run_all_migrations(conn, db_path)
    conn.close()


def _run_all_migrations(conn, db_path: Path) -> None:
    """Execute all incremental schema migrations inside the file-level lock."""
    # v0.2: add label column to doc_links if missing
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(doc_links)")}
    if "label" not in existing_cols:
        conn.execute("ALTER TABLE doc_links ADD COLUMN label TEXT DEFAULT 'related'")

    # v0.3: add FTS sync triggers for doc_fts (MEG-00073)
    conn.executescript("""
        CREATE TRIGGER IF NOT EXISTS documents_au AFTER UPDATE ON documents BEGIN
            UPDATE doc_fts SET
                vault_id = new.vault_id,
                name = new.name,
                tags = new.tags,
                notes = new.notes
            WHERE doc_id = new.id;
        END;

        CREATE TRIGGER IF NOT EXISTS documents_ad AFTER DELETE ON documents BEGIN
            DELETE FROM doc_fts WHERE doc_id = old.id;
        END;
    """)

    # v0.4: add doc_cooccurrences table for relationship layer (RON-00067)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS doc_cooccurrences (
            term    TEXT NOT NULL,
            doc_id  TEXT NOT NULL,
            frequency INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (term, doc_id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_doc_cooccurrences_doc ON doc_cooccurrences(doc_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_doc_cooccurrences_term ON doc_cooccurrences(term)"
    )

    # Populate doc_cooccurrences for existing documents if table is empty
    count = conn.execute("SELECT COUNT(*) FROM doc_cooccurrences").fetchone()[0]
    if count == 0:
        _reindex_all_docs(conn, db_path.parent / VAULTS_DIR)

    # v0.5: add workspace_path to vaults for directory-scoped auto-vault (GINA-00018)
    vault_cols = {row[1] for row in conn.execute("PRAGMA table_info(vaults)")}
    if "workspace_path" not in vault_cols:
        conn.execute("ALTER TABLE vaults ADD COLUMN workspace_path TEXT DEFAULT NULL")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_vaults_workspace ON vaults(workspace_path)"
    )

    # v0.6: Phase 2a embedding autolink schema (SH-10529)
    # Add archived_at column to doc_links (row-level visibility for downgraded users)
    link_cols = {row[1] for row in conn.execute("PRAGMA table_info(doc_links)")}
    if "archived_at" not in link_cols:
        conn.execute("ALTER TABLE doc_links ADD COLUMN archived_at TEXT DEFAULT NULL")
    # Dedup any pre-existing auto-generated link duplicates before creating the unique index.
    # Manual links are never touched. Order matters: dedupe MUST run before CREATE UNIQUE INDEX,
    # otherwise SQLite raises IntegrityError on the existing duplicate rows.
    conn.execute("""
        DELETE FROM doc_links
        WHERE label LIKE 'auto:%'
          AND id NOT IN (
            SELECT MIN(id) FROM doc_links
            WHERE label LIKE 'auto:%'
            GROUP BY source_vault_id, source_doc_id, target_vault_id, target_doc_id, label
          )
    """)
    # SQLite doesn't support ADD CONSTRAINT on existing tables; recreate is too disruptive.
    # Use a unique index instead -- enforces the same constraint without recreation.
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_doc_links_unique_key
        ON doc_links(source_vault_id, source_doc_id, target_vault_id, target_doc_id, label)
    """)

    # v0.7: Phase 2b cross-product linking (SH-10727)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS cross_product_links (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            source_product  TEXT NOT NULL,
            source_id       TEXT NOT NULL,
            target_product  TEXT NOT NULL,
            target_id       TEXT NOT NULL,
            similarity_score REAL,
            embedding_model  TEXT NOT NULL,
            embedding_dim    INTEGER NOT NULL,
            link_type        TEXT NOT NULL DEFAULT 'auto',
            tier_required    TEXT NOT NULL DEFAULT 'pro',
            created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
            UNIQUE(source_product, source_id, target_product, target_id)
        );
        CREATE INDEX IF NOT EXISTS idx_cross_links_source
            ON cross_product_links(source_product, source_id);
        CREATE INDEX IF NOT EXISTS idx_cross_links_target
            ON cross_product_links(target_product, target_id);
    """)

    # Privacy: vault-level opt-out column
    vault_cols_v7 = {row[1] for row in conn.execute("PRAGMA table_info(vaults)")}
    if "cross_link_opt_out" not in vault_cols_v7:
        conn.execute(
            "ALTER TABLE vaults ADD COLUMN cross_link_opt_out INTEGER NOT NULL DEFAULT 0"
        )

    # Debounce: last_cross_linked_at on documents
    doc_cols_v7 = {row[1] for row in conn.execute("PRAGMA table_info(documents)")}
    if "last_cross_linked_at" not in doc_cols_v7:
        conn.execute(
            "ALTER TABLE documents ADD COLUMN last_cross_linked_at TEXT DEFAULT NULL"
        )

    # v0.8: injection cap per vault (SH-12014, r4 proposal SH-13602)
    # [r4/T6a] SQLite version floor check -- fail LOUD, never assume.
    # ALTER TABLE ADD COLUMN with inline CHECK requires SQLite >= 3.25.0.
    _SQLITE_FLOOR = (3, 25, 0)
    if sqlite3.sqlite_version_info < _SQLITE_FLOOR:
        raise RuntimeError(
            f"[LOREDOCS-MIGRATE-ERROR] SQLite {sqlite3.sqlite_version} is below the "
            f"minimum {'.'.join(map(str, _SQLITE_FLOOR))} required for the "
            f"injection_cap_tokens migration. Upgrade Python/SQLite before starting."
        )

    # The vaults CREATE TABLE now includes injection_cap_tokens; only existing
    # installs need ALTER.  Fresh installs never need the ALTER at all.
    vault_cols_v8 = {row[1] for row in conn.execute("PRAGMA table_info(vaults)")}

    # Check if vaults table exists (fresh install: the CREATE TABLE above
    # already includes the col)
    tbl = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='vaults'"
    ).fetchone()

    if "injection_cap_tokens" not in vault_cols_v8:
        if tbl:
            logger.info(
                "[LOREDOCS-MIGRATE] Adding injection_cap_tokens column to vaults table"
            )
            conn.execute(
                "ALTER TABLE vaults ADD COLUMN injection_cap_tokens INTEGER DEFAULT NULL "
                "CHECK(injection_cap_tokens IS NULL OR injection_cap_tokens > 0)"
            )
    else:
        # [r4/T6c] Column already present: verify the CHECK constraint came
        # with it.  A prior crashed/partial migration attempt (or a manual
        # ALTER) can leave the column present WITHOUT the constraint -- a
        # half-migrated state with no clean re-entry.  DETECT + hard-fail +
        # documented runbook entry.  NO auto-heal (ratified decision).
        #
        # [r4/T6b] Pre-detection cleanup diagnostics: if the column exists
        # without CHECK, report any invalid values (non-integer or <= 0)
        # that would violate the constraint if it were present.  This is
        # diagnostic only -- the hard-fail below prevents starting with
        # an unconstrained column.  Recovery is via the TROUBLESHOOTING.md
        # runbook (table rebuild).
        if tbl:
            create_sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='vaults'"
            ).fetchone()
            if create_sql_row:
                create_sql = create_sql_row[0] or ""
                # Check for the CHECK constraint in the CREATE TABLE SQL.
                # Normalize whitespace for the comparison.
                normalized = create_sql.replace(" ", "").replace("\n", "")
                if (
                    "injection_cap_tokens" in create_sql
                    and "CHECK(injection_cap_tokens" not in normalized
                ):
                    # [r4/T6b] Diagnostic: count invalid values before hard-fail
                    try:
                        invalid_count = conn.execute(
                            "SELECT COUNT(*) FROM vaults WHERE "
                            "injection_cap_tokens IS NOT NULL AND "
                            "(typeof(injection_cap_tokens) != 'integer' "
                            "OR injection_cap_tokens <= 0)"
                        ).fetchone()[0]
                    except sqlite3.OperationalError:
                        invalid_count = 0
                    raise RuntimeError(
                        "[LOREDOCS-MIGRATE-ERROR] vaults.injection_cap_tokens exists "
                        "WITHOUT its CHECK constraint (half-migrated schema, likely "
                        "from a crashed migration). Manual recovery required -- see "
                        "the 'Half-migrated injection_cap_tokens schema' runbook entry "
                        "in TROUBLESHOOTING.md. Refusing to start with an unconstrained "
                        f"cap column. ({invalid_count} invalid value(s) detected.)"
                    )

    # v0.9: Notion import bridge provenance (SH-13220, proposal r5)
    # Schema-migrations-tracked migration: origin_system, origin_id,
    # UNIQUE partial index, conformance pass. Runs via the versioned
    # migration system (_run_migrations_locked).
    _run_migrations_locked(conn)


_COOCCURRENCE_CANDIDATE_POOL = 60
_COOCCURRENCE_TERMS_PER_DOC = 30

# Max auto-link results per name family (SH-107281, R4 diversity rule).
_RELATED_MAX_PER_FAMILY = 2


def _vault_idf(n: int, df: int) -> float:
    """Within-vault inverse document frequency for a term.

    ``n`` is the number of non-deleted documents in the vault; ``df`` is the
    number of those documents whose ``doc_cooccurrences`` include the term.
    Used by both ``_insert_doc_cooccurrences`` (term selection) and
    ``find_related_docs`` (read-time ranking) so the two paths share one
    definition (SH-107281).
    """
    return math.log((n + 1) / (1 + df))


def _name_family(name: str) -> str:
    """Letter-only canonical form of a document name for family grouping.

    NFKC-normalise, casefold, keep only runs of alphabetic characters, join
    with single spaces.  ``qa_report_20261023`` and
    ``qa_report_20261031_033208`` both become ``qa report``; ``publish_log``
    becomes ``publish log``.  A name with no letters returns ``""``, which is
    not a family and is never capped (SH-107281, R4).
    """
    norm = unicodedata.normalize("NFKC", name).casefold()
    runs: List[str] = []
    current: List[str] = []
    for ch in norm:
        if ch.isalpha():
            current.append(ch)
        else:
            if current:
                runs.append("".join(current))
                current = []
    if current:
        runs.append("".join(current))
    return " ".join(runs)


def _apply_family_cap(ranked: list, name_of) -> list:
    """Thin a ranked list so at most ``_RELATED_MAX_PER_FAMILY`` items of any
    one name family survive.

    Walks ``ranked`` in order and drops an item once
    ``_RELATED_MAX_PER_FAMILY`` items of its family are already kept, so the
    survivors are the best-ranked members of each family under the caller's
    order.  A letterless family (``_name_family`` returns ``""``) is never
    capped.  Given auto-link candidates only -- explicit links are untouched
    (SH-107281, R4).
    """
    kept: list = []
    family_counts: Dict[str, int] = {}
    for item in ranked:
        family = _name_family(name_of(item))
        if not family:
            kept.append(item)
            continue
        count = family_counts.get(family, 0)
        if count < _RELATED_MAX_PER_FAMILY:
            kept.append(item)
            family_counts[family] = count + 1
    return kept


def _cooccurrence_candidates(name: str, content: str) -> List[Tuple[str, int]]:
    """Candidate (term, frequency) pool for one document's co-occurrence index."""
    text = " ".join(filter(None, [name, content]))
    return _extract_keywords(text, top_n=_COOCCURRENCE_CANDIDATE_POOL)


def _insert_doc_cooccurrences(
    conn: sqlite3.Connection,
    doc_id: str,
    name: str,
    tags: List[str],
    content: str,
    candidates: Optional[List[Tuple[str, int]]] = None,
    vault_doc_freq: Optional[Dict[str, int]] = None,
) -> None:
    """(Re)index keyword co-occurrences for one document. Replaces prior index.

    SH-104433: raw in-document term frequency alone picks the same boilerplate
    words (report headers, status labels) out of every document in a templated
    vault (QA Reports, PM Dashboards, Editorial Reviews), so near-identical
    report pairs share >= min_shared_terms terms regardless of topic -- that
    inflates auto:cooccurrence link coverage without relevance (WG-32 D-10:
    60% top-5 relevance, capped at the 15-result ceiling, well under the 70%
    floor). Candidates are now re-ranked by TF * within-vault IDF (using the
    doc_cooccurrences rows already written for other docs in the vault as the
    document-frequency source) before the top 30 are kept, so a term common to
    most reports in the vault scores lower than one distinctive to this doc.

    SH-105175: relink_autolinks passes ``vault_doc_freq`` (term -> number of
    vault docs whose candidate pool contains it, self included) computed up
    front from every doc's text, so the IDF does not read a partially rebuilt
    doc_cooccurrences table. Incremental saves omit it and keep reading the
    rows already written for the vault's other docs.
    """
    conn.execute("DELETE FROM doc_cooccurrences WHERE doc_id = ?", (doc_id,))
    if candidates is None:
        candidates = _cooccurrence_candidates(name, content)
    if candidates:
        vault_row = conn.execute(
            "SELECT vault_id FROM documents WHERE id = ?", (doc_id,)
        ).fetchone()
        vault_id = vault_row[0] if vault_row else None
        doc_freq: Dict[str, int] = {}
        vault_doc_count = 0
        if vault_id:
            vault_doc_count = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE vault_id = ? AND deleted = 0",
                (vault_id,)
            ).fetchone()[0]
            terms = [t for t, _ in candidates]
            placeholders = ",".join("?" * len(terms))
        if vault_id and vault_doc_freq is not None:
            # Precomputed counts include this doc; exclude it like the query does.
            doc_freq = {t: vault_doc_freq.get(t, 1) - 1 for t in terms}
        elif vault_id:
            doc_freq = dict(conn.execute(
                f"""SELECT dc.term, COUNT(DISTINCT dc.doc_id)
                    FROM doc_cooccurrences dc
                    JOIN documents d ON d.id = dc.doc_id
                    WHERE d.vault_id = ? AND dc.doc_id != ?
                      AND dc.term IN ({placeholders})
                    GROUP BY dc.term""",
                [vault_id, doc_id] + terms
            ).fetchall())
        scored = []
        for term, freq in candidates:
            if vault_id and vault_doc_count > 0:
                idf = _vault_idf(vault_doc_count, doc_freq.get(term, 0))
            else:
                idf = 1.0
            scored.append((term, freq, freq * idf))
        # Tie-break on the term so equal weights keep the same top 30 every run.
        scored.sort(key=lambda row: (-row[2], row[0]))
        for term, freq, _weighted in scored[:_COOCCURRENCE_TERMS_PER_DOC]:
            conn.execute(
                "INSERT OR REPLACE INTO doc_cooccurrences (term, doc_id, frequency) VALUES (?, ?, ?)",
                (term, doc_id, freq)
            )
    # Boost tags as explicit terms
    for tag in tags:
        if isinstance(tag, str):
            tag_term = re.sub(r'[^a-z]', '', tag.lower())
            if len(tag_term) >= 3 and tag_term not in _STOPWORDS:
                conn.execute(
                    "INSERT OR REPLACE INTO doc_cooccurrences (term, doc_id, frequency) VALUES (?, ?, ?)",
                    (tag_term, doc_id, 5)
                )


def _auto_link_doc_cooccurrences(
    conn: sqlite3.Connection,
    doc_id: str,
    min_shared_terms: int = 5,
) -> None:
    """Create bidirectional auto-links in doc_links for docs sharing >= min_shared_terms terms.

    Uses label='auto:cooccurrence'. INSERT OR IGNORE preserves manual links.
    Scoped to same-vault only to reduce noise. Threshold raised from 3 to 5
    to avoid linking unrelated docs with minimal term overlap.
    Caps at 20 new links per document.
    """
    src_row = conn.execute(
        "SELECT vault_id FROM documents WHERE id = ?", (doc_id,)
    ).fetchone()
    if not src_row:
        return
    source_vault_id = src_row[0]

    candidates = conn.execute(
        """SELECT dc2.doc_id, COUNT(*) as shared_count, d2.name
           FROM doc_cooccurrences dc1
           JOIN doc_cooccurrences dc2 ON dc1.term = dc2.term
           JOIN documents d2 ON dc2.doc_id = d2.id
           WHERE dc1.doc_id = ?
             AND dc2.doc_id != ?
             AND d2.vault_id = ?
           GROUP BY dc2.doc_id
           HAVING COUNT(*) >= ?
           ORDER BY shared_count DESC, dc2.doc_id""",
        (doc_id, doc_id, source_vault_id, min_shared_terms)
    ).fetchall()

    # SH-107281 R4: thin same-name families before linking so one family
    # cannot take all 20 link slots.  SQL already aggregates every
    # same-vault candidate before sorting; removing LIMIT changes the rows
    # handed to Python, not the rows scanned.
    candidates = _apply_family_cap(candidates, lambda row: row[2])

    now = datetime.now(timezone.utc).isoformat()
    for row in candidates[:20]:
        other_doc_id = row[0]
        tgt_row = conn.execute(
            "SELECT vault_id FROM documents WHERE id = ? AND deleted = 0",
            (other_doc_id,)
        ).fetchone()
        if not tgt_row:
            continue
        target_vault_id = tgt_row[0]
        # Deterministic link IDs (SH-104432): required for relink_autolinks
        # idempotency. The UNIQUE INDEX is on the 5-tuple logical key, so
        # INSERT OR IGNORE dedups regardless; but deterministic IDs make a
        # purge+regenerate cycle produce byte-identical rows on rerun.
        fwd_id = _make_link_id(
            source_vault_id, doc_id, target_vault_id, other_doc_id,
            "auto:cooccurrence",
        )
        rev_id = _make_link_id(
            target_vault_id, other_doc_id, source_vault_id, doc_id,
            "auto:cooccurrence",
        )
        try:
            conn.execute(
                """INSERT OR IGNORE INTO doc_links
                   (id, source_vault_id, source_doc_id, target_vault_id, target_doc_id,
                    created_at, label)
                   VALUES (?, ?, ?, ?, ?, ?, 'auto:cooccurrence')""",
                (fwd_id, source_vault_id, doc_id,
                 target_vault_id, other_doc_id, now)
            )
            conn.execute(
                """INSERT OR IGNORE INTO doc_links
                   (id, source_vault_id, source_doc_id, target_vault_id, target_doc_id,
                    created_at, label)
                   VALUES (?, ?, ?, ?, ?, ?, 'auto:cooccurrence')""",
                (rev_id, target_vault_id, other_doc_id,
                 source_vault_id, doc_id, now)
            )
        except sqlite3.IntegrityError:
            pass


def _get_doc_text_for_embedding(conn: sqlite3.Connection, doc_id: str) -> str:
    """Get document text for embedding query. Reads extracted.txt file."""
    try:
        row = conn.execute(
            "SELECT vault_id FROM documents WHERE id = ? AND deleted = 0", (doc_id,)
        ).fetchone()
        if not row:
            return ""
        vault_id = row[0]
        # Document text is stored in extracted.txt in the vaults directory
        # The VaultStorage instance can read it via get_document_content,
        # but we're in a module function with only a connection, so read directly.
        # Derive root from the database path via PRAGMA (ground truth for open
        # connection), fall back to LOREDOCS_ROOT env var if PRAGMA fails.
        import os
        from pathlib import Path
        db_row = conn.execute("PRAGMA database_list").fetchone()
        if db_row and db_row[2]:
            db_path = Path(db_row[2]).resolve()
            loredocs_root = db_path.parent
        else:
            root_override = os.environ.get("LOREDOCS_ROOT")
            if root_override:
                loredocs_root = Path(root_override).resolve()
            else:
                loredocs_root = (Path.home() / ".loredocs").resolve()
        extracted_path = loredocs_root / "vaults" / vault_id / "docs" / doc_id / "extracted.txt"
        if extracted_path.exists():
            return extracted_path.read_text(encoding="utf-8", errors="replace")
        return ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# SH-107524: subject vectors, template-chunk detection, same-family gate.
#
# An embedding link used to be made from ONE vector for the whole document,
# which for a long templated document is its title and boilerplate. The
# query vector is now the mean of the document's non-template chunk vectors,
# read from the Lance rows already stored (no re-embed). Everything here is
# derived at relink time and rebuildable; no new table or Lance column.
# ---------------------------------------------------------------------------

_TEMPLATE_MIN_DOCS = 3
_TEMPLATE_DOC_SHARE = 0.05
_MODEL_PROBE_MIN_COSINE = 0.98
_GATE_RARE_TERM_MAX_DF = 3
_SUBJECT_MIN_CHUNKS = 2
# Distance cut (squared L2 on unit vectors). Unchanged from the whole-document
# linker; the proposal chooses any change on the TUNING split only.
_EMBEDDING_DISTANCE_CUT = 0.5

GATE_ADMIT = "ADMIT"
GATE_REJECT = "REJECT"
GATE_UNDECIDED = "UNDECIDED"

# Order matters: the first failing check names the reason (one per document).
SUBJECT_INVALID_REASONS = (
    "no_rows", "null", "dimension", "non_finite",
    "duplicate_index", "model_mismatch", "too_few_chunks",
)


def _normalize_chunk_text(text: Optional[str]) -> str:
    """Lowercase, digit runs -> '#', whitespace collapsed (template hashing)."""
    return " ".join(re.sub(r"\d+", "#", (text or "").lower()).split())


def _chunk_hash(text: Optional[str]) -> str:
    return hashlib.blake2b(
        _normalize_chunk_text(text).encode("utf-8"), digest_size=8
    ).hexdigest()


def _lance_scan(table: Any, where: str, columns: List[str]) -> List[Dict[str, Any]]:
    """Plain filtered scan (no vector query) of the Lance docs table."""
    n = table.count_rows(where)
    if not n:
        return []
    return (
        table.search().where(where, prefilter=True)
        .select(columns).limit(n).to_list()
    )


def _lance_vector_dim(table: Any) -> int:
    """Embedding dimension from the LIVE Lance schema, never a code constant."""
    return int(table.schema.field("vector").type.list_size)


def _template_chunk_hashes(lance_index: Any, vault_id: str) -> set:
    """Hashes of boilerplate chunks in one vault.

    A chunk is TEMPLATE if its normalized hash occurs in at least
    ``max(3, ceil(5% of vault documents))`` DISTINCT documents (a hash repeated
    inside one document counts once) spanning more than one name family.
    Exact-hash counting: deterministic, no ANN, no float ties. Known limit:
    paraphrased boilerplate differing beyond digits is not caught.
    """
    table = lance_index._open_table()
    safe_vault = vault_id.replace("'", "''")
    rows = _lance_scan(
        table, f"vault_id = '{safe_vault}'", ["doc_id", "name", "chunk_text"]
    )
    docs_by_hash: Dict[str, set] = {}
    families_by_hash: Dict[str, set] = {}
    all_docs = set()
    for r in rows:
        all_docs.add(r["doc_id"])
        h = _chunk_hash(r.get("chunk_text"))
        docs_by_hash.setdefault(h, set()).add(r["doc_id"])
        families_by_hash.setdefault(h, set()).add(_name_family(r.get("name") or ""))
    threshold = max(_TEMPLATE_MIN_DOCS, math.ceil(_TEMPLATE_DOC_SHARE * len(all_docs)))
    return {
        h for h, docs in docs_by_hash.items()
        if len(docs) >= threshold and len(families_by_hash[h]) > 1
    }


def _cosine(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _classify_doc_rows(
    rows: List[Dict[str, Any]],
    dim: int,
    embed_one: Any,
    template_hashes: set,
) -> Tuple[Optional[str], Optional[List[float]]]:
    """Validate ALL rows of one document, then build its subject vector.

    Returns ``(reason, None)`` for an invalid document, ``(None, vector)``
    otherwise. One bad row makes the whole document invalid: there is no
    partial mean. Checks run in ``SUBJECT_INVALID_REASONS`` order and the
    first failure is the single reason reported. A null ``chunk_index`` is
    reported as ``duplicate_index`` (the index is not a usable unique key).
    """
    if not rows:
        return "no_rows", None
    if any(r.get("vector") is None for r in rows):
        return "null", None
    vectors = [list(r["vector"]) for r in rows]
    if any(len(v) != dim for v in vectors):
        return "dimension", None
    if any(not math.isfinite(x) for v in vectors for x in v):
        return "non_finite", None
    indexes = [r.get("chunk_index") for r in rows]
    if any(i is None for i in indexes) or len(set(indexes)) != len(indexes):
        return "duplicate_index", None

    ordered = sorted(zip(indexes, rows, vectors), key=lambda t: t[0])

    # Model identity is checked per DOCUMENT (index_document writes all of a
    # document's rows from one embedding call). Re-embed its first chunk and
    # require the stored vector to agree. A probe that cannot run cannot
    # vouch for the rows, so it counts as a mismatch.
    try:
        probe = [float(x) for x in embed_one(ordered[0][1].get("chunk_text") or "")]
        agree = _cosine(probe, ordered[0][2]) >= _MODEL_PROBE_MIN_COSINE
    except Exception:
        agree = False
    if not agree:
        return "model_mismatch", None

    acc = [0.0] * dim
    used = 0
    for _idx, row, vec in ordered:
        text = row.get("chunk_text") or ""
        if not text.strip() or _chunk_hash(text) in template_hashes:
            continue
        for i, x in enumerate(vec):
            acc[i] += x
        used += 1
    if used < _SUBJECT_MIN_CHUNKS:
        return "too_few_chunks", None
    norm = math.sqrt(sum(x * x for x in acc))
    if norm == 0.0 or not math.isfinite(norm):
        return "too_few_chunks", None
    return None, [x / norm for x in acc]


class _SubjectContext:
    """Per-vault, lazily validated subject vectors for one relink run.

    Template hashes are computed once (text only). A document's rows are read
    and validated on first use and memoized, so an incremental save validates
    only the source and its candidates, while relink validates every source.
    """

    def __init__(self, lance_index: Any, vault_id: str):
        self._lance_index = lance_index
        self.vault_id = vault_id
        table = lance_index._open_table()
        self._table = table
        self._dim = _lance_vector_dim(table)
        self._template = _template_chunk_hashes(lance_index, vault_id)
        self._vectors: Dict[str, Optional[List[float]]] = {}
        self.reasons: Dict[str, str] = {}

    def _validate(self, doc_id: str) -> None:
        if doc_id in self._vectors:
            return
        if not _SAFE_DOC_ID_RE.match(doc_id or ""):
            self._vectors[doc_id] = None
            self.reasons[doc_id] = "no_rows"
            return
        rows = _lance_scan(
            self._table, f"doc_id = '{doc_id}'",
            ["doc_id", "chunk_index", "chunk_text", "vector"],
        )
        reason, vec = _classify_doc_rows(
            rows, self._dim, self._lance_index._embed_one, self._template
        )
        self._vectors[doc_id] = vec
        if reason is not None:
            self.reasons[doc_id] = reason
            if reason == "model_mismatch":
                logger.warning(
                    "autolink: vault %s has a document whose stored vectors "
                    "do not match the current embedding model; run "
                    "vault_rebuild_index", self.vault_id,
                )

    def vector(self, doc_id: str) -> Optional[List[float]]:
        self._validate(doc_id)
        return self._vectors[doc_id]

    def is_valid(self, doc_id: str) -> bool:
        return self.vector(doc_id) is not None


_SAFE_DOC_ID_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def _build_subject_context(lance_index: Any, vault_id: str) -> _SubjectContext:
    """Single construction point for a vault's subject context."""
    return _SubjectContext(lance_index, vault_id)


def _subject_vector(
    conn: sqlite3.Connection,
    lance_index: Any,
    doc_id: str,
    ctx: Optional[_SubjectContext] = None,
) -> Optional[List[float]]:
    """L2-normalized mean of the document's non-template chunk vectors.

    ``None`` when the document is invalid (see ``SUBJECT_INVALID_REASONS``);
    an invalid document gets no embedding links.
    """
    if ctx is None:
        row = conn.execute(
            "SELECT vault_id FROM documents WHERE id = ? AND deleted = 0", (doc_id,)
        ).fetchone()
        if not row:
            return None
        ctx = _build_subject_context(lance_index, row[0])
    return ctx.vector(doc_id)


class _AutolinkStats:
    """Counters a relink reports; created per run, never persisted."""

    def __init__(self) -> None:
        self.undecided_pairs: Dict[str, set] = {}
        self.degraded_vaults: set = set()
        self.contexts: Dict[str, Any] = {}

    def note_undecided(self, vault_id: str, a: str, b: str) -> bool:
        pairs = self.undecided_pairs.setdefault(vault_id, set())
        pair = frozenset((a, b))
        new = pair not in pairs
        pairs.add(pair)
        return new

    def gate_undecided(self) -> Dict[str, int]:
        return {v: len(p) for v, p in sorted(self.undecided_pairs.items()) if p}

    def subject_vector_invalid(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for ctx in self.contexts.values():
            for reason in ctx.reasons.values():
                counts[reason] = counts.get(reason, 0) + 1
        return dict(sorted(counts.items()))


def _gate_same_family_pair(
    conn: sqlite3.Connection,
    vault_id: str,
    doc_a: str,
    doc_b: str,
    vault_degraded: bool = False,
) -> str:
    """ADMIT / REJECT / UNDECIDED for an embedding link inside one name family.

    ADMIT when the pair shares a term with vault df <= 3 in
    ``doc_cooccurrences``. REJECT when the data is complete and none is
    shared. UNDECIDED (never folded into REJECT) when either document has no
    ``doc_cooccurrences`` rows or the vault's phase-1 reindex partly failed:
    missing data must not read as "unrelated".
    """
    if vault_degraded:
        return GATE_UNDECIDED
    for d in (doc_a, doc_b):
        has_rows = conn.execute(
            "SELECT 1 FROM doc_cooccurrences WHERE doc_id = ? LIMIT 1", (d,)
        ).fetchone()
        if not has_rows:
            return GATE_UNDECIDED
    shared_rare = conn.execute(
        """SELECT 1
           FROM doc_cooccurrences a
           JOIN doc_cooccurrences b ON a.term = b.term
           WHERE a.doc_id = ? AND b.doc_id = ?
             AND (SELECT COUNT(DISTINCT dc.doc_id)
                  FROM doc_cooccurrences dc
                  JOIN documents d ON d.id = dc.doc_id
                  WHERE d.vault_id = ? AND d.deleted = 0
                    AND dc.term = a.term) <= ?
           LIMIT 1""",
        (doc_a, doc_b, vault_id, _GATE_RARE_TERM_MAX_DF),
    ).fetchone()
    return GATE_ADMIT if shared_rare else GATE_REJECT


def _auto_link_doc_embeddings(
    conn: sqlite3.Connection,
    doc_id: str,
    lance_index: Any,
    cap: int = 10,
    is_pro: bool = True,
    ctx_cache: Optional[Dict[str, Any]] = None,
    stats: Optional[_AutolinkStats] = None,
    degraded_vaults: Optional[set] = None,
) -> None:
    """Create bidirectional embedding-based links in doc_links. Pro tier only.

    SH-107524: the query vector is the document's SUBJECT vector (mean of its
    non-template chunk vectors, read from Lance), not an embedding of the whole
    text. Matches are post-filtered to valid documents, and a same-name-family
    pair is kept only if the gate ADMITs it (shared rare term).

    Queries the Lance chunk index for semantically similar documents in the same
    vault. Confirms vault membership against SQLite before writing (Lance metadata
    is advisory). Uses INSERT WHERE EXISTS to atomically validate both doc IDs at
    write time. Caps at cap bidirectional pairs per document.

    ``ctx_cache`` (vault id -> context) is shared across a relink so a vault's
    template hashes are computed once; ``stats`` and ``degraded_vaults`` carry
    the relink report counters.
    """
    if not is_pro:
        return
    if os.environ.get("LOREDOCS_EMBEDDING_LINKS", "1") == "0":
        return

    src_row = conn.execute(
        "SELECT vault_id FROM documents WHERE id = ? AND deleted = 0", (doc_id,)
    ).fetchone()
    if not src_row:
        return
    source_vault_id = src_row[0]

    if not _embd_check_circuit(source_vault_id):
        return

    try:
        table = lance_index._open_table()
        # SH-107524: query with the SUBJECT vector (mean of non-template chunk
        # vectors already stored in Lance), not one vector for the whole text.
        cache = ctx_cache if ctx_cache is not None else {}
        ctx = cache.get(source_vault_id)
        if ctx is None:
            ctx = _build_subject_context(lance_index, source_vault_id)
            cache[source_vault_id] = ctx
            if stats is not None:
                stats.contexts[source_vault_id] = ctx
        q_vec = ctx.vector(doc_id)
        if q_vec is None:
            # Invalid document: counted by reason in ctx.reasons; co-occurrence
            # links only. Not a Lance failure, so the circuit breaker is untouched.
            return

        # SH-101414: pre-filter by vault BEFORE ranking. A global top-50
        # followed by a Python-side vault filter is the same post-filter
        # defect that broke scoped semantic search -- on a multi-vault store
        # the global top-k is dominated by other vaults and the filter
        # discards everything, so no embedding links are ever created.
        # LanceDB 0.30.2 has no parameterized filter API; vault ids are
        # truncated UUIDs from SQLite, but escape single quotes anyway.
        safe_vault = source_vault_id.replace("'", "''")
        raw = table.search(
            q_vec,
            vector_column_name="vector",
            query_type="vector",
        ).where(f"vault_id = '{safe_vault}'", prefilter=True).limit(50).to_list()

        # Dedup to best distance per doc_id, filter by threshold + same vault
        best: Dict[str, float] = {}
        for r in raw:
            cand_doc_id = r.get("doc_id") or r.get("session_id")
            cand_vault_id = r.get("vault_id")
            dist = r.get("_distance", 999)
            if cand_doc_id == doc_id:
                continue
            if dist > _EMBEDDING_DISTANCE_CUT:  # squared L2 > 0.5 means cosine < 0.75
                continue
            if cand_vault_id != source_vault_id:
                continue
            # Valid documents only: never match against an invalid document's rows.
            if not ctx.is_valid(cand_doc_id):
                continue
            if cand_doc_id not in best or dist < best[cand_doc_id]:
                best[cand_doc_id] = dist

        # SQLite confirmation: verify vault membership against DB (Lance metadata advisory)
        confirmed: List[str] = []
        for cand_doc_id in best:
            row = conn.execute(
                "SELECT vault_id FROM documents WHERE id = ? AND deleted = 0",
                (cand_doc_id,)
            ).fetchone()
            if row and row[0] == source_vault_id:
                confirmed.append(cand_doc_id)

        now = datetime.now(timezone.utc).isoformat()
        # SH-107281 R2: do NOT skip pairs that already have a co-occurrence
        # link.  The unique index includes ``label``, so an
        # ``auto:embedding`` row and an ``auto:cooccurrence`` row for one
        # pair are distinct keys, and ``INSERT OR IGNORE`` makes a repeat
        # write a no-op.
        # SH-107281 R4: thin same-name families before linking.
        if confirmed:
            ids = confirmed + [doc_id]
            ph = ",".join("?" * len(ids))
            name_rows = conn.execute(
                f"SELECT id, name FROM documents WHERE id IN ({ph})",
                ids,
            ).fetchall()
            name_map = {r[0]: r[1] for r in name_rows}

            # SH-107524 gate: inside one name family, keep the pair only if
            # the documents share a rare term. UNDECIDED is counted, never
            # silently treated as REJECT.
            src_family = _name_family(name_map.get(doc_id, ""))
            vault_degraded = source_vault_id in (degraded_vaults or ())
            gated: List[str] = []
            for cand in confirmed:
                if src_family and _name_family(name_map.get(cand, "")) == src_family:
                    verdict = _gate_same_family_pair(
                        conn, source_vault_id, doc_id, cand, vault_degraded
                    )
                    if verdict == GATE_UNDECIDED:
                        first = (
                            stats.note_undecided(source_vault_id, doc_id, cand)
                            if stats is not None else True
                        )
                        if first:
                            logger.warning(
                                "autolink: gate UNDECIDED for %s <-> %s in vault "
                                "%s (incomplete co-occurrence data); pair not "
                                "written, rerun relink", doc_id, cand,
                                source_vault_id,
                            )
                        continue
                    if verdict == GATE_REJECT:
                        continue
                gated.append(cand)
            confirmed = _apply_family_cap(gated, lambda did: name_map.get(did, ""))

        inserted = 0
        for other_doc_id in confirmed:
            if inserted >= cap:
                break

            fwd_id = _make_link_id(source_vault_id, doc_id, source_vault_id, other_doc_id, "auto:embedding")
            rev_id = _make_link_id(source_vault_id, other_doc_id, source_vault_id, doc_id, "auto:embedding")
            try:
                # INSERT WHERE EXISTS validates both docs exist atomically
                conn.execute(
                    """INSERT OR IGNORE INTO doc_links
                       (id, source_vault_id, source_doc_id, target_vault_id,
                        target_doc_id, created_at, label)
                       SELECT ?, ?, ?, ?, ?, ?, 'auto:embedding'
                       WHERE EXISTS (SELECT 1 FROM documents WHERE id=? AND vault_id=? AND deleted=0)
                         AND EXISTS (SELECT 1 FROM documents WHERE id=? AND vault_id=? AND deleted=0)
                    """,
                    (fwd_id, source_vault_id, doc_id, source_vault_id, other_doc_id, now,
                     doc_id, source_vault_id, other_doc_id, source_vault_id)
                )
                conn.execute(
                    """INSERT OR IGNORE INTO doc_links
                       (id, source_vault_id, source_doc_id, target_vault_id,
                        target_doc_id, created_at, label)
                       SELECT ?, ?, ?, ?, ?, ?, 'auto:embedding'
                       WHERE EXISTS (SELECT 1 FROM documents WHERE id=? AND vault_id=? AND deleted=0)
                         AND EXISTS (SELECT 1 FROM documents WHERE id=? AND vault_id=? AND deleted=0)
                    """,
                    (rev_id, source_vault_id, other_doc_id, source_vault_id, doc_id, now,
                     other_doc_id, source_vault_id, doc_id, source_vault_id)
                )
                inserted += 1
            except sqlite3.IntegrityError:
                pass
        _embd_record_success(source_vault_id)
    except Exception as exc:
        _embd_record_failure(source_vault_id)
        import logging
        logging.getLogger(__name__).error(
            "auto_link_doc_embeddings failed for doc %s: %s", doc_id, exc
        )


def _reindex_all_docs(conn: sqlite3.Connection, vaults_dir: Path) -> None:
    """Populate doc_cooccurrences for all existing documents (first-run migration)."""
    rows = conn.execute(
        "SELECT id, vault_id, name, tags FROM documents WHERE deleted = 0"
    ).fetchall()
    for row in rows:
        doc_id = row["id"]
        vault_id = row["vault_id"]
        name = row["name"]
        tags = json.loads(row["tags"] or "[]")

        extracted_path = vaults_dir / vault_id / "docs" / doc_id / "extracted.txt"
        content = ""
        if extracted_path.exists():
            try:
                content = extracted_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                pass

        _insert_doc_cooccurrences(conn, doc_id, name, tags, content)


def _extract_frontmatter_tags(content: bytes) -> List[str]:
    """Extract tags from YAML frontmatter in a markdown file (stdlib only, no PyYAML)."""
    try:
        text = content.decode("utf-8", errors="ignore")
        if not text.startswith("---"):
            return []
        end = text.find("\n---", 3)
        if end == -1:
            return []
        block = text[3:end]
        in_tags = False
        tags: List[str] = []
        for line in block.splitlines():
            if line.startswith("tags:"):
                raw = line[5:].strip()
                if raw.startswith("[") and raw.endswith("]"):
                    return [t.strip().strip("'\"") for t in raw[1:-1].split(",") if t.strip()]
                if raw:
                    return [raw.strip()]
                in_tags = True
            elif in_tags:
                stripped = line.strip()
                if stripped.startswith("- "):
                    tags.append(stripped[2:].strip().strip("'\""))
                elif stripped and not stripped.startswith("#"):
                    break
        return tags
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Storage class
# ---------------------------------------------------------------------------

def _parse_json_list(value) -> list:
    """Parse a JSON list field that may be None, empty string, or valid JSON."""
    if not value:
        return []
    try:
        result = json.loads(value)
        return result if isinstance(result, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _parse_json_list_tolerant(value) -> list:
    """Parse JSON list field tolerating bare strings (WG-32 D-26).

    Handles: None, '', JSON array, or bare string (treated as one-element list).
    Always returns a list.
    """
    if not value:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            result = json.loads(value)
            return result if isinstance(result, list) else []
        except json.JSONDecodeError:
            return [value] if value.strip() else []
    return []


class VaultStorage:
    """Manages the local filesystem and SQLite database for LoreDocs."""

    def __init__(self, root: Optional[Path] = None):
        self.root = root or DEFAULT_ROOT
        self.db_path = self.root / DB_FILE
        self.vaults_dir = self.root / VAULTS_DIR

        # Ensure directories exist
        self.root.mkdir(parents=True, exist_ok=True)
        self.vaults_dir.mkdir(parents=True, exist_ok=True)

        # Initialize database
        _init_db(self.db_path)
        _migrate_db(self.db_path)

        # Tier enforcer (reads config.json from root)
        self.enforcer = TierEnforcer(self.root)

        # Lance index: lazy init, Pro only
        self._lance_index = None

        # r6/SH-100432: DocContextManager -- the choke point for all
        # document operations (read and write).  It acquires per-document
        # locks, replays stale intent journals, computes the 5-source
        # version allocator, and checks divergence.
        tier = get_tier(self.root)
        self._ctx_mgr = DocContextManager(
            self.vaults_dir, self.db_path, tier, self.enforcer,
        )

        # r6/C2: one-time startup warning if the vault root is under a
        # known cloud-sync directory.  Path-prefix match only -- nothing
        # branches on the result.
        sub = _should_warn_substrate(self.root)
        if sub is not None:
            logger.warning(
                "LoreDocs vault root (%s) is under a cloud-sync directory "
                "(%s). Cloud-sync substrates can split writes, roll back "
                "version history, and cause divergence. Consider moving "
                "the vault root to a non-synced directory. This is a "
                "one-time advisory; no functionality is changed.",
                self.root, sub,
            )

    @contextmanager
    def _db(self):
        """Context manager for database connections."""
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        # Wait up to 5s for a competing writer instead of failing instantly
        # with "database is locked" under transient contention.
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _now(self) -> str:
        """Current UTC timestamp as ISO string."""
        return datetime.now(timezone.utc).isoformat()

    # -------------------------------------------------------------------
    # LanceDB hybrid search (Pro tier)
    # -------------------------------------------------------------------

    def _get_lance_index(self):
        """Return the DocLanceIndex instance, creating it lazily on first call."""
        if self._lance_index is None:
            from .semantic_search import DocLanceIndex
            lance_dir = self.root / 'docs.lance'
            self._lance_index = DocLanceIndex(lance_dir)
        return self._lance_index

    def relink_autolinks(self, include_embeddings: bool = True) -> Dict[str, Any]:
        """Purge all auto-generated doc_links and regenerate them with current logic.

        SH-104427 / SH-104432: the SH-103637 autolink quality fix (same-vault
        cooccurrence, threshold 5, embedding-on-text-not-name) was forward-only.
        Existing stores still held pre-fix auto:cooccurrence / auto:embedding
        rows (including cross-vault noise). This method purges every
        ``label LIKE 'auto:%'`` row and regenerates them for all non-deleted
        documents. Explicit links (any label not matching ``auto:%``) are
        untouched.

        Idempotent (a fixed point, SH-105175): a second run produces the same
        doc_cooccurrences rows and the same auto-link set (ids, endpoints,
        labels) as the first. Term indexes are rebuilt for every doc before
        any linking, IDF comes from document frequencies computed up front,
        ties sort deterministically, and both autolink writers emit
        deterministic IDs via ``_make_link_id``. ``created_at`` is refreshed
        each run.

        Args:
            include_embeddings: when True and the store is Pro with a usable
                Lance index, regenerate ``auto:embedding`` links too. When
                False, or on Free tier, or when the Lance index is missing,
                only ``auto:cooccurrence`` links are regenerated.

        Returns:
            Dict with keys ``purged``, ``regenerated``, ``docs_processed``,
            ``embedding_skipped`` (bool), and (SH-107524) ``docs_skipped``,
            ``gate_undecided`` (vault id -> pairs the same-family gate could
            not decide), ``cooccurrence_degraded_vaults`` (vaults whose
            phase-1 reindex raised), ``subject_vector_invalid`` (reason ->
            documents), ``embedding_links_by_vault`` and
            ``no_embedding_share_by_vault``. Any non-zero ``gate_undecided``
            or degraded vault logs a WARNING: rerun relink.

        The whole run is one SQLite transaction: a run that dies mid-way rolls
        back and readers keep the old link set.
        """
        is_pro = get_tier(self.root) == TIER_PRO
        lance_index = None
        embedding_skipped = True
        if include_embeddings and is_pro:
            try:
                lance_index = self._get_lance_index()
                # Probe the index is actually openable; fall back to cooccurrence-only.
                lance_index._open_table()
                embedding_skipped = False
            except Exception as exc:
                logger.warning(
                    "relink_autolinks: Lance index unavailable, "
                    "skipping embedding links: %s", exc,
                )
                lance_index = None
                embedding_skipped = True

        with self._db() as conn:
            # 1. Purge every auto-generated link. Explicit links (label NOT
            #    LIKE 'auto:%') are preserved.
            purged = conn.execute(
                "DELETE FROM doc_links WHERE label LIKE 'auto:%'"
            ).rowcount

            # 2. Regenerate. Process docs in deterministic id order so the
            #    created_at timestamps (one per doc) are stable across reruns.
            doc_rows = conn.execute(
                "SELECT id, vault_id, name, tags FROM documents "
                "WHERE deleted = 0 ORDER BY id"
            ).fetchall()
            # SH-105175: two phases. Reindexing and linking each doc inside
            # one loop made both order-dependent -- the within-vault IDF read
            # other docs' half-rebuilt term rows, and linking doc N compared
            # against docs N+1.. still holding their old term sets -- so the
            # result shifted on every rerun. Phase 1 rebuilds every term index
            # from document frequencies computed up front from each doc's own
            # text; phase 2 links against the finished index.
            #
            # SH-104433: phase 1 also backfills doc_cooccurrences for docs saved
            # via the pre-fix query_loredocs.py cmd_add_doc fallback, which
            # never got a term index; _insert_doc_cooccurrences
            # deletes-then-rebuilds, so it is safe to run on every doc.
            prepared = []
            vault_doc_freq: Dict[str, Dict[str, int]] = {}
            stats = _AutolinkStats()
            ctx_cache: Dict[str, Any] = {}
            docs_skipped = 0
            for drow in doc_rows:
                doc_id = drow["id"]
                try:
                    doc_tags = json.loads(drow["tags"]) if drow["tags"] else []
                except (json.JSONDecodeError, TypeError):
                    doc_tags = []
                extracted_path = (
                    self.vaults_dir / drow["vault_id"] / "docs" / doc_id
                    / "extracted.txt"
                )
                extracted = ""
                if extracted_path.exists():
                    try:
                        extracted = extracted_path.read_text(encoding="utf-8")
                    except OSError:
                        extracted = ""
                candidates = _cooccurrence_candidates(drow["name"], extracted)
                freq = vault_doc_freq.setdefault(drow["vault_id"], {})
                for term in {t for t, _ in candidates}:
                    freq[term] = freq.get(term, 0) + 1
                prepared.append((drow, doc_tags, extracted, candidates))

            for drow, doc_tags, extracted, candidates in prepared:
                try:
                    _insert_doc_cooccurrences(
                        conn, drow["id"], drow["name"], doc_tags, extracted,
                        candidates=candidates,
                        vault_doc_freq=vault_doc_freq[drow["vault_id"]],
                    )
                except Exception as exc:
                    # SH-107524: the vault's df counts are now incomplete, so
                    # its same-family gate decisions are UNDECIDED this run.
                    stats.degraded_vaults.add(drow["vault_id"])
                    docs_skipped += 1
                    logger.error(
                        "relink_autolinks: cooccurrence reindex failed for "
                        "doc %s: %s", drow["id"], exc,
                    )

            regenerated = 0
            for drow, _tags, _extracted, _candidates in prepared:
                doc_id = drow["id"]
                before = conn.execute("SELECT COUNT(*) FROM doc_links").fetchone()[0]
                try:
                    _auto_link_doc_cooccurrences(conn, doc_id)
                except Exception as exc:
                    logger.error(
                        "relink_autolinks: cooccurrence failed for doc %s: %s",
                        doc_id, exc,
                    )
                if lance_index is not None:
                    try:
                        _auto_link_doc_embeddings(
                            conn, doc_id, lance_index, is_pro=True,
                            ctx_cache=ctx_cache, stats=stats,
                            degraded_vaults=stats.degraded_vaults,
                        )
                    except Exception as exc:
                        docs_skipped += 1
                        logger.error(
                            "relink_autolinks: embedding failed for doc %s: %s",
                            doc_id, exc,
                        )
                after = conn.execute("SELECT COUNT(*) FROM doc_links").fetchone()[0]
                regenerated += max(0, after - before)

            # Per-vault embedding observability (SH-107524): link count and the
            # share of documents with no embedding link. A share above 50% may
            # mean template detection is hiding every embedding link.
            embedding_links_by_vault: Dict[str, int] = {}
            no_embedding_share: Dict[str, float] = {}
            if lance_index is not None:
                for vid, total, without, links in conn.execute(
                    """SELECT d.vault_id, COUNT(*),
                              SUM(CASE WHEN EXISTS (
                                    SELECT 1 FROM doc_links l
                                    WHERE l.source_doc_id = d.id
                                      AND l.label = 'auto:embedding') THEN 0 ELSE 1 END),
                              (SELECT COUNT(*) FROM doc_links l2
                               WHERE l2.source_vault_id = d.vault_id
                                 AND l2.label = 'auto:embedding')
                       FROM documents d WHERE d.deleted = 0
                       GROUP BY d.vault_id ORDER BY d.vault_id"""
                ).fetchall():
                    embedding_links_by_vault[vid] = links
                    no_embedding_share[vid] = round(without / total, 4) if total else 0.0
                    if total and without / total > 0.5:
                        logger.warning(
                            "relink_autolinks: WARNING vault %s has %.0f%% of "
                            "documents with no embedding links (template "
                            "detection may be over-aggressive)",
                            vid, 100.0 * without / total,
                        )

        gate_undecided = stats.gate_undecided()
        degraded = sorted(stats.degraded_vaults)
        if gate_undecided or degraded:
            logger.warning(
                "relink_autolinks: WARNING gate_undecided=%s "
                "cooccurrence_degraded_vaults=%s -- rerun relink to resolve",
                gate_undecided, degraded,
            )
        return {
            "purged": purged,
            "regenerated": regenerated,
            "docs_processed": len(doc_rows),
            "docs_skipped": docs_skipped,
            "embedding_skipped": embedding_skipped,
            "gate_undecided": gate_undecided,
            "cooccurrence_degraded_vaults": degraded,
            "subject_vector_invalid": stats.subject_vector_invalid(),
            "embedding_links_by_vault": embedding_links_by_vault,
            "no_embedding_share_by_vault": no_embedding_share,
        }

    def _bulk_index_and_link(self, doc_ids: List[str]) -> None:
        """Batched co-occurrence indexing + auto-linking for newly imported docs.

        Companion to add_document(defer_links=True). Runs the deferred index and
        link steps in two phases (the SH-105175 relink_autolinks pattern): rebuild
        every new doc's term index from document frequencies computed up front, then
        link against the finished index. Avoids the O(n^2) per-file IDF queries and
        per-file auto-linking that make import_directory slow on large trees.

        Errors are logged, never raised (best-effort, matching add_document).
        """
        if not doc_ids:
            return
        prepared: List[Tuple[Any, List[str], str, List[Tuple[str, int]]]] = []
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, vault_id, name, tags FROM documents "
                "WHERE id IN (%s) AND deleted = 0" % ",".join("?" * len(doc_ids)),
                doc_ids,
            ).fetchall()
            doc_rows = {r["id"]: r for r in rows}

            # Existing per-vault term frequencies (docs already in the store).
            vault_freqs: Dict[str, Dict[str, int]] = {}
            for vid in {r["vault_id"] for r in doc_rows.values()}:
                freq: Dict[str, int] = {}
                for term, cnt in conn.execute(
                    "SELECT dc.term, COUNT(DISTINCT dc.doc_id) "
                    "FROM doc_cooccurrences dc JOIN documents d ON d.id = dc.doc_id "
                    "WHERE d.vault_id = ? AND d.deleted = 0 GROUP BY dc.term",
                    (vid,),
                ).fetchall():
                    freq[term] = cnt
                vault_freqs[vid] = freq

            # Phase 1: compute candidates and fold new terms into the freq map.
            for doc_id in doc_ids:
                drow = doc_rows.get(doc_id)
                if not drow:
                    continue
                try:
                    doc_tags = json.loads(drow["tags"]) if drow["tags"] else []
                except (json.JSONDecodeError, TypeError):
                    doc_tags = []
                extracted_path = (
                    self.vaults_dir / drow["vault_id"] / "docs" / doc_id
                    / "extracted.txt"
                )
                extracted = ""
                if extracted_path.exists():
                    try:
                        extracted = extracted_path.read_text(encoding="utf-8")
                    except OSError:
                        extracted = ""
                candidates = _cooccurrence_candidates(drow["name"], extracted)
                freq = vault_freqs[drow["vault_id"]]
                for term in {t for t, _ in candidates}:
                    freq[term] = freq.get(term, 0) + 1
                prepared.append((drow, doc_tags, extracted, candidates))

            # Phase 2-3: rebuild each doc's term index then link it (interleaved per-doc
            # to avoid O(N²) join work in linking phase). The pre-computed vault_freqs
            # dict prevents the per-file IDF query cost (the original batching benefit).
            # Interleaving ensures each link operation only sees already-indexed docs.
            for drow, doc_tags, extracted, candidates in prepared:
                try:
                    _insert_doc_cooccurrences(
                        conn, drow["id"], drow["name"], doc_tags, extracted,
                        candidates=candidates,
                        vault_doc_freq=vault_freqs[drow["vault_id"]],
                    )
                except Exception as exc:
                    logger.error(
                        "_bulk_index_and_link: cooccurrence reindex failed for "
                        "doc %s: %s", drow["id"], exc,
                    )
                try:
                    _auto_link_doc_cooccurrences(conn, drow["id"])
                except Exception as exc:
                    logger.error(
                        "_bulk_index_and_link: cooccurrence link failed for "
                        "doc %s: %s", drow["id"], exc,
                    )

        # Phase 4: Lance write + embedding links (Pro only, best-effort).
        is_pro = get_tier(self.root) == TIER_PRO
        if is_pro:
            lance_index = None
            try:
                lance_index = self._get_lance_index()
            except Exception:
                lance_index = None
            for drow, _tags, extracted, _candidates in prepared:
                try:
                    self._lance_write_safe(
                        drow["id"], drow["vault_id"], drow["name"], extracted,
                    )
                except Exception:
                    pass
            # SH-107524: link only after every new doc is indexed, so the
            # shared per-vault subject context sees all of them.
            if lance_index is not None:
                ctx_cache: Dict[str, Any] = {}
                for drow, _tags, _extracted, _candidates in prepared:
                    with self._db() as conn:
                        try:
                            _auto_link_doc_embeddings(
                                conn, drow["id"], lance_index, is_pro=True,
                                ctx_cache=ctx_cache,
                            )
                        except Exception:
                            pass

        # Phase 5: cross-product linking (best-effort).
        for drow, _tags, _extracted, _candidates in prepared:
            try:
                self.cross_link_doc(drow["id"], drow["vault_id"])
            except Exception:
                pass

    def release_idle_resources(self) -> None:
        """Drop the cached Lance index handle while idle (SH-13610).

        Called by the idle watchdog instead of exiting the process. VaultStorage
        already opens/closes a fresh sqlite connection per operation (see _db()),
        so there is no held DB lock to release here; this only drops the cached
        Lance index reference so a long-idle process is not pinning it. The next
        Pro search/index call recreates it lazily via _get_lance_index().
        """
        self._lance_index = None

    def _lance_write_safe(self, doc_id: str, vault_id: str, name: str, text: str) -> None:
        """Index a document in Lance (Pro only). Errors are logged, never raised."""
        if get_tier(self.root) != TIER_PRO:
            return
        try:
            self._get_lance_index().index_document(doc_id, vault_id, name, text)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error(
                "Lance write failed for doc %s: %s", doc_id, exc
            )

    def _lance_delete_safe(self, doc_id: str) -> None:
        """Remove a document's chunks from Lance (best-effort)."""
        if get_tier(self.root) != TIER_PRO:
            return
        try:
            self._get_lance_index().delete_document(doc_id)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error(
                "Lance delete failed for doc %s: %s", doc_id, exc
            )

    def search_semantic(
        self,
        query: str,
        vault_id: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        """Hybrid semantic search (Pro only): FTS5 keyword ranking fused with
        the LanceDB ranking by Reciprocal Rank Fusion (SH-106387).

        Returns the same dict structure as search(). Falls back to FTS5 if
        the Lance index is unavailable (index not built or search error).
        Callers must check tier before calling; this does not enforce tier.

        The result carries index_coverage (and coverage_warning when the
        derived Lance index holds fewer documents than SQLite says are
        indexable in scope) -- SH-101414: a partial index must never degrade
        silently into confident wrong answers.
        """
        indexed, indexable = self._lance_coverage(vault_id)
        coverage_warning = None
        if indexed < indexable:
            coverage_warning = (
                f"Semantic index covers {indexed} of {indexable} indexable "
                f"documents in this scope; results may silently omit the "
                f"missing ones. Run vault_rebuild_index to re-sync."
            )

        doc_ids = self._get_lance_index().search(query, vault_id=vault_id, limit=limit)
        if not doc_ids:
            fallback = self.search(query, vault_id=vault_id, limit=limit)
            fallback["index_coverage"] = {"indexed_docs": indexed,
                                          "indexable_docs": indexable}
            if coverage_warning:
                fallback["coverage_warning"] = coverage_warning
            return fallback

        # SH-106387: semantic=true is a hybrid mode. Fuse the SQLite FTS5
        # ranking (Arm A) with the Lance ranking (Arm B) so switching the flag
        # on never drops the keyword search's hits from consideration. A
        # malformed-FTS5 "error" result is absorbed: Arm A is then empty and
        # the Lance order is returned as before.
        from .semantic_search import (
            _rrf_fuse_doc_ids, KEYWORD_ARM_WEIGHT, VECTOR_ARM_WEIGHT)
        keyword = self.search(query, vault_id=vault_id, limit=limit)
        keyword_rows = [] if "error" in keyword else keyword["results"]
        keyword_snippets = {r["doc_id"]: r["snippet"] for r in keyword_rows}
        doc_ids = _rrf_fuse_doc_ids(
            [r["doc_id"] for r in keyword_rows], doc_ids, limit,
            weight_a=KEYWORD_ARM_WEIGHT, weight_b=VECTOR_ARM_WEIGHT)

        results = []
        with self._db() as conn:
            for doc_id in doc_ids:
                row = conn.execute(
                    """SELECT d.id, d.vault_id, d.name, d.file_size_bytes,
                              v.name as vault_name
                       FROM documents d
                       JOIN vaults v ON d.vault_id = v.id
                       WHERE d.id = ? AND d.deleted = 0""",
                    (doc_id,)
                ).fetchone()
                if not row:
                    continue
                if vault_id and row["vault_id"] != vault_id:
                    continue

                if doc_id in keyword_snippets:
                    snippet = keyword_snippets[doc_id]
                else:
                    # Read a snippet from extracted text
                    doc_dir = self.vaults_dir / row["vault_id"] / "docs" / doc_id
                    extracted_path = doc_dir / "extracted.txt"
                    snippet = ""
                    if extracted_path.exists():
                        try:
                            snippet = extracted_path.read_text(encoding="utf-8")[:200].strip()
                        except Exception:
                            pass

                results.append({
                    "doc_id": doc_id,
                    "vault_id": row["vault_id"],
                    "vault_name": row["vault_name"],
                    "doc_name": row["name"],
                    "snippet": snippet,
                    "relevance_rank": None,
                })

        out = {
            "query": query,
            "scope": vault_id or "all_vaults",
            "count": len(results),
            "results": results,
            "semantic": True,
            "index_coverage": {"indexed_docs": indexed,
                               "indexable_docs": indexable},
        }
        if coverage_warning:
            out["coverage_warning"] = coverage_warning
        return out

    def _lance_coverage(self, vault_id: Optional[str] = None) -> tuple:
        """(indexed_docs, indexable_docs) for a scope.

        Indexable mirrors rebuild_lance_index eligibility: non-deleted docs
        with a non-empty extracted.txt. Docs with no extractable text can
        never be indexed and must not trigger a false coverage warning.
        Best-effort: returns (0, 0) on any error so search never breaks.
        """
        try:
            indexed = self._get_lance_index().indexed_doc_count(vault_id)
            indexable = 0
            with self._db() as conn:
                if vault_id:
                    rows = conn.execute(
                        "SELECT id, vault_id FROM documents "
                        "WHERE deleted = 0 AND vault_id = ?", (vault_id,)
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT id, vault_id FROM documents WHERE deleted = 0"
                    ).fetchall()
            for row in rows:
                extracted = (self.vaults_dir / row["vault_id"] / "docs"
                             / row["id"] / "extracted.txt")
                try:
                    if not extracted.exists():
                        continue
                    size = extracted.stat().st_size
                    if size == 0:
                        continue
                    # Whitespace-only files are never indexed (rebuild checks
                    # text.strip()); read tiny files to avoid a permanent
                    # false coverage warning.
                    if size <= 16 and not extracted.read_text(
                            encoding="utf-8", errors="ignore").strip():
                        continue
                    indexable += 1
                except OSError:
                    continue
            return indexed, indexable
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error("Lance coverage check failed: %s", exc)
            return 0, 0

    def rebuild_lance_index(self, progress_cb=None, state_dict=None) -> Dict[str, Any]:
        """Rebuild the LanceDB index from all non-deleted documents. Pro only.

        Reads extracted.txt for each document. Returns a summary dict.
        progress_cb, if given, is called as progress_cb(done, total) after
        each document is embedded (SH-101414: long rebuilds must report
        progress instead of blocking silently).
        state_dict, if given, is updated with progress during the scan phase.
        """
        import sys

        docs = []
        skipped_docs = {}  # {reason: [{id, vault_id, name}, ...]}

        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, vault_id, name FROM documents WHERE deleted = 0"
            ).fetchall()

            total_count = len(rows)
            if state_dict is not None:
                state_dict['total'] = total_count
                state_dict['phase'] = 'scanning'

            for idx, row in enumerate(rows):
                doc_dir = self.vaults_dir / row["vault_id"] / "docs" / row["id"]
                extracted_path = doc_dir / "extracted.txt"

                skip_reason = None

                if not extracted_path.exists():
                    # WG-32 D-16b: extracted.txt should always exist (every
                    # add_document call writes it), but can go missing out of
                    # band -- e.g. lost in a manual file-level backup/restore.
                    # The source document (current{ext}) is still on disk in
                    # that case, so re-derive extracted.txt from it instead of
                    # permanently dropping the doc from the semantic index.
                    current_files = sorted(doc_dir.glob("current.*"))
                    text = None
                    if current_files:
                        try:
                            text = extract_text(current_files[0])
                        except Exception:
                            text = None
                    if text and text.strip():
                        try:
                            extracted_path.write_text(text, encoding="utf-8")
                        except Exception:
                            pass
                        docs.append({
                            "doc_id": row["id"],
                            "vault_id": row["vault_id"],
                            "name": row["name"],
                            "text": text,
                        })
                    else:
                        skip_reason = 'missing_extracted_txt'
                else:
                    try:
                        text = extracted_path.read_text(encoding="utf-8")
                    except Exception:
                        skip_reason = 'read_error'
                    else:
                        if not text.strip():
                            skip_reason = 'empty_text'
                        else:
                            docs.append({
                                "doc_id": row["id"],
                                "vault_id": row["vault_id"],
                                "name": row["name"],
                                "text": text,
                            })

                if skip_reason:
                    if skip_reason not in skipped_docs:
                        skipped_docs[skip_reason] = []
                    skipped_docs[skip_reason].append({
                        'id': row['id'],
                        'vault_id': row['vault_id'],
                        'name': row['name']
                    })

                # Update state and progress
                if state_dict is not None:
                    state_dict['progress'] = idx + 1
                    if total_count > 0:
                        state_dict['progress_pct'] = int((idx + 1) * 100 / total_count)

                # Log every 10 docs
                if (idx + 1) % 10 == 0:
                    sys.stderr.write(f"[LoreDocs] Scanned {idx+1}/{total_count} docs\n")
                    sys.stderr.flush()

        if state_dict is not None:
            state_dict['phase'] = 'indexing'

        def _phase_cb(phase):
            if state_dict is not None:
                state_dict['phase'] = phase

        chunk_count = self._get_lance_index().rebuild(
            docs, progress_cb=progress_cb, phase_cb=_phase_cb)
        return {
            "docs_indexed": len(docs),
            "total_in_db": total_count,
            "chunks_indexed": chunk_count,
            "docs_skipped": skipped_docs,
        }

    # -------------------------------------------------------------------
    # Vault operations
    # -------------------------------------------------------------------

    def get_total_storage_bytes(self) -> int:
        """Return total bytes used across all non-deleted documents."""
        with self._db() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(file_size_bytes), 0) as total FROM documents WHERE deleted = 0"
            ).fetchone()
            return int(row["total"])

    def create_vault(self, name: str, description: str = "",
                     tags: Optional[List[str]] = None,
                     linked_projects: Optional[List[str]] = None,
                     workspace_path: Optional[str] = None) -> Dict[str, Any]:
        """Create a new vault. Returns vault metadata dict.

        Raises TierLimitError if the Free tier vault limit would be exceeded.
        """
        # Tier check: count active (non-archived) vaults
        with self._db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) as cnt FROM vaults WHERE archived = 0"
            ).fetchone()
            current_count = int(row["cnt"])
        self.enforcer.check_vault_count(current_count)

        # Check for duplicate vault name. Matching is case-insensitive and
        # includes archived vaults (an archived vault still reserves its name)
        # -- SH-105511 F20: duplicate checks were case-sensitive while
        # find_vault_by_name is case-insensitive, so "App" and "app" could
        # coexist and make name lookups ambiguous.
        with self._db() as conn:
            existing = conn.execute(
                "SELECT id, name FROM vaults"
            ).fetchall()
            name_folded = name.casefold()
            for row in existing:
                if row["name"].casefold() == name_folded:
                    raise ValueError(f"Vault name '{name}' already exists. Please choose a unique name.")

        vault_id = str(uuid.uuid4())[:12]
        now = self._now()
        tags = tags or []
        linked_projects = linked_projects or []

        vault_dir = self.vaults_dir / vault_id / "docs"
        vault_dir.mkdir(parents=True, exist_ok=True)

        with self._db() as conn:
            conn.execute(
                """INSERT INTO vaults
                   (id, name, description, created_at, updated_at, tags, linked_projects, workspace_path)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (vault_id, name, description, now, now,
                 json.dumps(tags), json.dumps(linked_projects), workspace_path)
            )

        return {
            "id": vault_id,
            "name": name,
            "description": description,
            "created_at": now,
            "updated_at": now,
            "tags": tags,
            "linked_projects": linked_projects,
            "workspace_path": workspace_path,
            "doc_count": 0,
            "total_size_bytes": 0,
        }

    def list_vaults(self, include_archived: bool = False) -> List[Dict[str, Any]]:
        """List all vaults with summary statistics."""
        with self._db() as conn:
            if include_archived:
                rows = conn.execute("SELECT * FROM vaults ORDER BY updated_at DESC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM vaults WHERE archived = 0 ORDER BY updated_at DESC"
                ).fetchall()

            result = []
            for row in rows:
                vault_id = row["id"]
                stats = conn.execute(
                    """SELECT COUNT(*) as doc_count, COALESCE(SUM(file_size_bytes), 0) as total_size
                       FROM documents WHERE vault_id = ? AND deleted = 0""",
                    (vault_id,)
                ).fetchone()

                result.append({
                    "id": vault_id,
                    "name": row["name"],
                    "description": row["description"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "archived": bool(row["archived"]),
                    "tags": _parse_json_list(row["tags"]),
                    "linked_projects": _parse_json_list(row["linked_projects"]),
                    "workspace_path": row["workspace_path"] if "workspace_path" in row.keys() else None,
                    "doc_count": stats["doc_count"],
                    "total_size_bytes": stats["total_size"],
                })
            return result

    def get_vault(self, vault_id: str) -> Optional[Dict[str, Any]]:
        """Get a single vault by ID. Returns None if not found."""
        with self._db() as conn:
            row = conn.execute("SELECT * FROM vaults WHERE id = ?", (vault_id,)).fetchone()
            if not row:
                return None

            stats = conn.execute(
                """SELECT COUNT(*) as doc_count, COALESCE(SUM(file_size_bytes), 0) as total_size
                   FROM documents WHERE vault_id = ? AND deleted = 0""",
                (vault_id,)
            ).fetchone()

            docs = conn.execute(
                """SELECT id, name, category, tags, updated_at, file_size_bytes
                   FROM documents WHERE vault_id = ? AND deleted = 0
                   ORDER BY updated_at DESC""",
                (vault_id,)
            ).fetchall()

            return {
                "id": row["id"],
                "name": row["name"],
                "description": row["description"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "archived": bool(row["archived"]),
                "tags": _parse_json_list(row["tags"]),
                "linked_projects": _parse_json_list(row["linked_projects"]),
                "workspace_path": row["workspace_path"] if "workspace_path" in row.keys() else None,
                "doc_count": stats["doc_count"],
                "total_size_bytes": stats["total_size"],
                "documents": [
                    {
                        "id": d["id"],
                        "name": d["name"],
                        "category": d["category"],
                        "tags": json.loads(d["tags"]),
                        "updated_at": d["updated_at"],
                        "file_size_bytes": d["file_size_bytes"],
                    }
                    for d in docs
                ],
            }

    def unique_vault_name(self, base: str) -> str:
        """Return base, or "base (N)" for the lowest N >= 2 not already taken.

        Matching is case-insensitive and includes archived vaults, mirroring
        create_vault's duplicate check, so the result is always accepted
        (SH-105506, SH-105511 F20). Vault names are unique case-insensitively:
        "App" and "app" are the same name.
        """
        with self._db() as conn:
            all_vaults = conn.execute("SELECT name FROM vaults").fetchall()
            base_folded = base.casefold()
            taken = {r["name"].casefold() for r in all_vaults
                     if r["name"].casefold().startswith(base_folded)}
        if base.casefold() not in taken:
            return base
        n = 2
        while f"{base} ({n})".casefold() in taken:
            n += 1
        return f"{base} ({n})"

    def find_vault_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        """Find a vault by name (case-insensitive). Returns first match."""
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, name FROM vaults WHERE archived = 0"
            ).fetchall()
            name_folded = name.casefold()
            for row in rows:
                if row["name"].casefold() == name_folded:
                    return self.get_vault(row["id"])
            return None

    def get_vault_by_workspace_path(self, workspace_path: str) -> Optional[Dict[str, Any]]:
        """Find a non-archived vault by its exact workspace_path. Returns None if not found."""
        with self._db() as conn:
            row = conn.execute(
                "SELECT id FROM vaults WHERE workspace_path = ? AND archived = 0",
                (workspace_path,)
            ).fetchone()
            if row:
                return self.get_vault(row["id"])
            return None

    def archive_vault(self, vault_id: str) -> bool:
        """Archive a vault (soft delete). Returns True if found."""
        with self._db() as conn:
            cursor = conn.execute(
                "UPDATE vaults SET archived = 1, updated_at = ? WHERE id = ?",
                (self._now(), vault_id)
            )
            return cursor.rowcount > 0

    def delete_vault(self, vault_id: str) -> bool:
        """Permanently delete a vault and all its documents. Returns True if found.

        Also cleans up doc_cooccurrences and Lance rows for all docs in the
        vault (SH-104431/WG-32).
        """
        vault_dir = self.vaults_dir / vault_id
        with self._db() as conn:
            # Collect doc IDs for Lance cleanup (before deleting rows)
            doc_ids = [
                row[0] for row in conn.execute(
                    "SELECT id FROM documents WHERE vault_id = ?", (vault_id,)
                ).fetchall()
            ]
            # Remove FTS entries for all docs in this vault
            conn.execute("DELETE FROM doc_fts WHERE vault_id = ?", (vault_id,))
            # Remove doc_links
            conn.execute(
                "DELETE FROM doc_links WHERE source_vault_id = ? OR target_vault_id = ?",
                (vault_id, vault_id)
            )
            # Remove doc_cooccurrences for all docs in this vault (SH-104431)
            conn.execute(
                "DELETE FROM doc_cooccurrences WHERE doc_id IN "
                "(SELECT id FROM documents WHERE vault_id = ?)",
                (vault_id,)
            )
            # Remove documents
            conn.execute("DELETE FROM documents WHERE vault_id = ?", (vault_id,))
            # Remove vault
            cursor = conn.execute("DELETE FROM vaults WHERE id = ?", (vault_id,))
            found = cursor.rowcount > 0

        # Remove Lance rows for each doc (best-effort, after DB commit)
        for doc_id in doc_ids:
            self._lance_delete_safe(doc_id)

        if vault_dir.exists():
            shutil.rmtree(vault_dir)

        return found

    def link_project(self, vault_id: str, project_name: str) -> bool:
        """Associate a Claude Project name with a vault."""
        with self._db() as conn:
            row = conn.execute(
                "SELECT linked_projects FROM vaults WHERE id = ?", (vault_id,)
            ).fetchone()
            if not row:
                return False
            projects = _parse_json_list(row["linked_projects"])
            if project_name not in projects:
                projects.append(project_name)
                conn.execute(
                    "UPDATE vaults SET linked_projects = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(projects), self._now(), vault_id)
                )
            return True

    # -------------------------------------------------------------------
    # Document operations
    # -------------------------------------------------------------------

    def add_document(self, vault_id: str, name: str, content: bytes,
                     filename: str, tags: Optional[List[str]] = None,
                     category: str = "general", priority: str = "normal",
                     notes: str = "", defer_links: bool = False) -> Optional[Dict[str, Any]]:
        """Add a document to a vault. Content is raw bytes.
        Returns document metadata dict, or None if vault not found.

        defer_links=True (bulk-import fast path): skips co-occurrence
        indexing, auto-linking, Lance write, and cross-product linking so
        import_directory can run them in one batched pass over all new docs
        instead of O(n^2) per-file passes. Callers MUST run
        ``_bulk_index_and_link`` on the returned doc IDs afterwards.
        """
        # Verify vault exists
        vault = self.get_vault(vault_id)
        if not vault:
            return None

        # OPP-006: Validate filename -- reject path traversal, absolute paths, null bytes
        if not filename or '..' in filename or '\x00' in filename or os.path.isabs(filename):
            raise ValueError('Invalid filename: must be a plain name with no path components')
        if os.path.basename(filename) != filename:
            raise ValueError('Invalid filename: must not contain directory separators')

        # OPP-009: Enforce per-file size limit before writing anything to disk
        if len(content) > MAX_FILE_SIZE:
            raise ValueError(
                f'Document exceeds maximum file size ({MAX_FILE_SIZE // (1024 * 1024)} MB)'
            )

        # Tier checks before writing anything
        self.enforcer.check_doc_count(vault["doc_count"], vault_name=vault["name"])
        self.enforcer.check_storage(self.get_total_storage_bytes(), len(content))

        doc_id = str(uuid.uuid4())[:12]
        now = self._now()
        tags = tags or []
        ext = Path(filename).suffix.lower()

        # Write file to disk
        doc_dir = self.vaults_dir / vault_id / "docs" / doc_id
        doc_dir.mkdir(parents=True, exist_ok=True)
        (doc_dir / "history").mkdir(exist_ok=True)

        current_file = doc_dir / f"current{ext}"
        current_file.write_bytes(content)

        # Extract text for search indexing. The document is stored either
        # way; a failed or empty rich-format extraction is reported to the
        # caller on the returned dict (SH-106651).
        extracted, extraction_warning = extract_text_with_status(
            current_file, display_name=filename,
        )
        (doc_dir / "extracted.txt").write_text(extracted, encoding="utf-8")

        # Write metadata
        meta = {
            "id": doc_id,
            "vault_id": vault_id,
            "name": name,
            "original_filename": filename,
            "file_extension": ext,
            "category": category,
            "priority": priority,
            "tags": tags,
            "notes": notes,
            "created_at": now,
            "updated_at": now,
            "file_size_bytes": len(content),
            "version_count": 1,
            "_derived": True,
            "_comment": "Derived from DB. DB is source of truth.",
        }
        (doc_dir / "metadata.json").write_text(
            json.dumps(meta, indent=2), encoding="utf-8"
        )

        file_size = len(content)

        # Insert into database
        with self._db() as conn:
            conn.execute(
                """INSERT INTO documents
                   (id, vault_id, name, original_filename, file_extension,
                    category, priority, tags, notes, created_at, updated_at,
                    file_size_bytes, version_count)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (doc_id, vault_id, name, filename, ext, category, priority,
                 json.dumps(tags), notes, now, now, file_size, 1)
            )

            # Index in FTS
            conn.execute(
                """INSERT INTO doc_fts (doc_id, vault_id, name, content, tags, notes)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (doc_id, vault_id, name, extracted, " ".join(tags), notes)
            )

            # Update vault timestamp
            conn.execute(
                "UPDATE vaults SET updated_at = ? WHERE id = ?", (now, vault_id)
            )

            # Index co-occurrences and auto-link related docs (best-effort)
            if not defer_links:
                try:
                    _insert_doc_cooccurrences(conn, doc_id, name, tags, extracted)
                    _auto_link_doc_cooccurrences(conn, doc_id)
                except Exception:
                    pass

        if not defer_links:
            self._lance_write_safe(doc_id, vault_id, name, extracted)
            # Phase 2a: embedding-based auto-link (Pro only, errors never propagate)
            is_pro = get_tier(self.root) == TIER_PRO
            if is_pro and self._lance_index is not None:
                with self._db() as conn:
                    try:
                        _auto_link_doc_embeddings(conn, doc_id, self._lance_index, is_pro=True)
                    except Exception:
                        pass
            # Phase 2b: save-triggered cross-product linking (Pro only, best-effort)
            try:
                self.cross_link_doc(doc_id, vault_id)
            except Exception:
                pass
        if extraction_warning:
            meta["extraction_warning"] = extraction_warning
        return meta

    def add_document_from_text(self, vault_id: str, name: str, text_content: str,
                               filename: Optional[str] = None,
                               tags: Optional[List[str]] = None,
                               category: str = "general", priority: str = "normal",
                               notes: str = "") -> Optional[Dict[str, Any]]:
        """Convenience method to add a text/markdown document from a string."""
        if filename is None:
            safe_name = name.replace(" ", "_").lower()
            filename = f"{safe_name}.md"
        content_bytes = text_content.encode("utf-8")
        return self.add_document(
            vault_id, name, content_bytes, filename,
            tags=tags, category=category, priority=priority, notes=notes
        )

    def update_document(self, doc_id: str, content: Optional[bytes] = None,
                        filename: Optional[str] = None,
                        name: Optional[str] = None,
                        tags: Optional[List[str]] = None,
                        category: Optional[str] = None,
                        priority: Optional[str] = None,
                        notes: Optional[str] = None,
                        author: Optional[str] = None,
                        session_id: Optional[str] = None,
                        note: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Update a document. Auto-versions the previous file if content changes.

        Implements the r6 proposal write ordering (SH-100432):
        1. Read DB row for doc_id.
        2. If content is changing:
           a. Determine new ext from filename.
           b. Acquire _doc_context (write=True), which validates lock and
              divergence before retention planning.
           c. Plan retention rotation without deleting content.
           d. Check the prospective vault history budget, subtracting the
              planned rotation bytes, before filesystem mutation.
           e. Write and hash-validate current.new{ext_new} (temp + fsync).
           f. Write .intent.json, including the first rotation target.
           g. Write .highwater (BEFORE content creation in history).
           h. Step 3a: Archive current -> history/v{from_version}{ext_old}.
           i. Step 3b: Write v{from_version}.meta.json sidecar.
           j. Verify current.new hash, os.replace to current{ext_new}.
           k. Apply journaled rotation after the replacement is accepted.
           l. Step 3e: If ext changed, unlink current{ext_old}.
           m. Step 3f: Rewrite extracted.txt.
           n. Step 4: Rewrite metadata.json with _derived: true.
           o. Step 5: DB update + FTS + vault timestamp.
           p. Step 6: Delete .intent.json.
        3. If only metadata changed, just do the DB update + metadata.json.
        4. Return result dict.

        Returns updated metadata, or None if not found.
        """
        # 1. Read the DB row for doc_id.
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE id = ? AND deleted = 0", (doc_id,)
            ).fetchone()
            if not row:
                return None
            vault_id = row["vault_id"]
            ext_old = row["file_extension"]
            version_count = row["version_count"]
            doc_name = row["name"]

        now = self._now()
        doc_dir = self.vaults_dir / vault_id / "docs" / doc_id
        history_dir = doc_dir / "history"

        version_rotated = False
        rotate_version = None
        extraction_warning = None

        if content is not None:
            # 2a. Determine new ext from filename if provided.
            ext_new = ext_old
            if filename:
                ext_new = Path(filename).suffix.lower()

            # 2b. Acquire _doc_context (write=True).
            # This takes the lock, replays stale journals, computes
            # next_version, and checks divergence (raises on divergence).
            tier = get_tier(self.root)
            ctx = self._ctx_mgr.acquire(
                doc_id, vault_id, ext_old, version_count, write=True,
            )
            try:
                # 2c. Plan retention without deleting content. The first
                # selected version is journaled for crash recovery; deletion
                # happens only at Step 3c under this lock.
                depth = _compute_retention_depth(tier, self.enforcer)
                max_history = depth - 1
                content_files = sorted(
                    _content_file_glob(history_dir),
                    key=lambda path: (
                        _parse_version_number(path.name) or 0,
                        path.name,
                    ),
                )
                rotate_count = max(0, len(content_files) - max_history + 1)
                rotation_versions = []
                for content_file in content_files[:rotate_count]:
                    planned = _parse_version_number(content_file.name)
                    if planned is not None and planned not in rotation_versions:
                        rotation_versions.append(planned)
                if rotation_versions:
                    rotate_version = rotation_versions[0]

                # 2d. Validate the prospective history budget without
                # deleting anything. This update archives current_old, while
                # the incoming content remains current and does not consume
                # history budget. Subtract only files selected for rotation.
                rotation_bytes = 0
                for content_file in content_files[:rotate_count]:
                    try:
                        rotation_bytes += content_file.stat().st_size
                    except OSError:
                        pass
                current_old = doc_dir / f"current{ext_old}"
                try:
                    outgoing_current_bytes = current_old.stat().st_size
                except OSError:
                    outgoing_current_bytes = 0
                cap = _compute_history_budget(tier)
                current_history_bytes = _vault_history_bytes(
                    self.vaults_dir, vault_id
                )
                prospective_history_bytes = (
                    current_history_bytes
                    - rotation_bytes
                    + outgoing_current_bytes
                )
                if prospective_history_bytes > cap:
                    raise HistoryBudgetExceededError(
                        f"Vault history budget exceeded: current="
                        f"{current_history_bytes} bytes, archived content="
                        f"{outgoing_current_bytes} bytes, cap={cap} bytes. "
                        f"Remove old versions or upgrade tier."
                    )

                from_version = version_count  # current version to archive
                to_version = ctx.next_version  # new version number

                # Compute hash of current file (for journal).
                sha256_old = ""
                if current_old.is_file():
                    try:
                        sha256_old = _hash_file(current_old)
                    except OSError:
                        sha256_old = ""

                # Compute hash of new content (for journal + verification).
                sha256_new = hashlib.sha256(content).hexdigest()

                # 2e. Write new bytes to current.new{ext_new} (temp + fsync)
                # and validate them before journaling any destructive work.
                current_new_path = doc_dir / f"current.new{ext_new}"
                _safe_write_bytes(current_new_path, content, mode=0o600)
                try:
                    staged_new_hash = _hash_file(current_new_path)
                except OSError:
                    staged_new_hash = ""
                if staged_new_hash != sha256_new:
                    ts = _timestamp_suffix()
                    orphan_path = doc_dir / f"current.new.orphan-{ts}{ext_new}"
                    try:
                        os.replace(str(current_new_path), str(orphan_path))
                    except OSError:
                        orphan_path = current_new_path
                    raise RecoveryAbortedError(
                        f"current.new hash mismatch during update of "
                        f"doc {doc_id}. Expected {sha256_new[:16]}..., "
                        f"got {staged_new_hash[:16]}... Orphan at: "
                        f"{orphan_path}. Run vault_verify(doc_id='{doc_id}', "
                        f"repair=True)."
                    )

                # 2f. Write .intent.json with all the fields.
                journal_payload = {
                    "op": "update",
                    "doc_id": doc_id,
                    "from_version": from_version,
                    "to_version": to_version,
                    "ext_old": ext_old,
                    "ext_new": ext_new,
                    "sha256_old": sha256_old,
                    "sha256_new": sha256_new,
                    "rotate_version": rotate_version,
                    "started_at": now,
                }
                _write_intent_journal(doc_dir, journal_payload)

                # 2g. Write .highwater with the new version number
                # (BEFORE content creation in history).
                _write_highwater(history_dir, to_version)

                # Step 3a: Archive current -> history/v{from_version}{ext_old}
                # If absent or hash mismatch, stage to .partial, verify,
                # os.replace. If destination has different hash: rename
                # to v{N}.conflict-{ts}{ext} (r6/C3).
                dest_path = history_dir / f"v{from_version}{ext_old}"
                need_archive = True
                if dest_path.is_file():
                    try:
                        if _hash_file(dest_path) == sha256_old:
                            need_archive = False
                    except OSError:
                        pass

                if need_archive and current_old.is_file():
                    partial_path = history_dir / f".v{from_version}.partial{ext_old}"
                    try:
                        content_bytes = current_old.read_bytes()
                        _safe_write_bytes(partial_path, content_bytes, mode=0o600)
                        staged_hash = _hash_file(partial_path)
                        if staged_hash != sha256_old:
                            # Hash mismatch on staged file -- check
                            # destination for conflict (r6/C3).
                            if dest_path.is_file():
                                ts = _timestamp_suffix()
                                conflict_path = history_dir / f"v{from_version}.conflict-{ts}{ext_old}"
                                os.replace(str(dest_path), str(conflict_path))
                                logger.warning(
                                    "History conflict at %s: existing file "
                                    "hash differs. Renamed to %s (r6/C3).",
                                    dest_path, conflict_path,
                                )
                            os.replace(str(partial_path), str(dest_path))
                            _fsync_dir(history_dir)
                        else:
                            os.replace(str(partial_path), str(dest_path))
                            _fsync_dir(history_dir)
                    except Exception:
                        try:
                            partial_path.unlink(missing_ok=True)
                        except Exception:
                            pass
                        raise

                # Step 3b: Write v{from_version}.meta.json sidecar.
                sidecar_path = history_dir / f"v{from_version}.meta.json"
                if not sidecar_path.is_file():
                    try:
                        dest_stat = dest_path.stat()
                        dest_size = dest_stat.st_size
                    except OSError:
                        dest_size = 0
                    _write_sidecar(
                        history_dir,
                        version=from_version,
                        doc_id=doc_id,
                        ext=ext_old,
                        size_bytes=dest_size,
                        op="update",
                        saved_at=now,
                        author=author,
                        session_id=session_id,
                        note=note,
                    )

                # Re-verify current.new and replace it before destructive
                # retention rotation. If validation rejects the update,
                # retained history and its sidecars remain unchanged.
                current_dest_path = doc_dir / f"current{ext_new}"
                try:
                    new_hash = _hash_file(current_new_path)
                except OSError:
                    new_hash = ""
                if new_hash != sha256_new:
                    ts = _timestamp_suffix()
                    orphan_path = doc_dir / f"current.new.orphan-{ts}{ext_new}"
                    try:
                        os.replace(str(current_new_path), str(orphan_path))
                    except OSError:
                        orphan_path = current_new_path
                    _delete_intent_journal(doc_dir)
                    raise RecoveryAbortedError(
                        f"current.new hash mismatch during update of "
                        f"doc {doc_id}. Expected {sha256_new[:16]}..., "
                        f"got {new_hash[:16]}... Orphan at: {orphan_path}. "
                        f"Run vault_verify(doc_id='{doc_id}', repair=True)."
                    )
                os.replace(str(current_new_path), str(current_dest_path))
                _fsync_dir(doc_dir)

                # Apply the journaled retention rotation while the document
                # lock is held. Replay uses the same helper. The journal
                # remains present if a crash occurs before rotation finishes.
                if rotation_versions:
                    rotated_versions = []
                    for version in rotation_versions:
                        if _rotate_history_version(history_dir, version):
                            rotated_versions.append(version)
                    if rotated_versions:
                        version_rotated = True
                        for rotated in rotated_versions:
                            logger.debug(
                                "Rotated out v%d for doc '%s' "
                                "(retention depth=%d)",
                                rotated,
                                doc_name,
                                depth,
                            )

                # Step 3e: If ext changed, unlink current{ext_old}.
                if ext_old and ext_new and ext_old != ext_new:
                    old_current = doc_dir / f"current{ext_old}"
                    if old_current.is_file():
                        try:
                            old_current.unlink()
                        except Exception as exc:
                            logger.warning(
                                "Failed to unlink old current%s: %s",
                                ext_old, exc,
                            )

                # Step 3f: Rewrite extracted.txt.
                extracted, extraction_warning = extract_text_with_status(
                    current_dest_path,
                    display_name=filename if filename else row["original_filename"],
                )
                _safe_write_bytes(
                    doc_dir / "extracted.txt",
                    extracted.encode("utf-8"),
                    mode=0o600,
                )

                # Step 4: Rewrite metadata.json with _derived: true.
                meta = {
                    "id": doc_id,
                    "vault_id": vault_id,
                    "name": name if name is not None else doc_name,
                    "original_filename": filename if filename else row["original_filename"],
                    "file_extension": ext_new,
                    "category": category if category is not None else row["category"],
                    "priority": priority if priority is not None else row["priority"],
                    "tags": tags if tags is not None else _parse_json_list(row["tags"]),
                    "notes": notes if notes is not None else row["notes"],
                    "created_at": row["created_at"],
                    "updated_at": now,
                    "file_size_bytes": len(content),
                    "version_count": to_version,
                    "_derived": True,
                    "_comment": "Derived from DB. DB is source of truth.",
                }
                _safe_write_json(
                    doc_dir / "metadata.json", meta, mode=0o600,
                )

                # Step 5: DB update + FTS + vault timestamp.
                new_version_count = to_version
                file_size = len(content)
                final_ext = ext_new
            finally:
                self._ctx_mgr.release(ctx)

            # DB update (outside the lock to avoid holding it during DB I/O).
            with self._db() as conn:
                updates = {
                    "updated_at": now,
                    "version_count": new_version_count,
                    "file_size_bytes": file_size,
                    "file_extension": final_ext,
                }
                if name is not None:
                    updates["name"] = name
                if tags is not None:
                    updates["tags"] = json.dumps(tags)
                if category is not None:
                    updates["category"] = category
                if priority is not None:
                    updates["priority"] = priority
                if notes is not None:
                    updates["notes"] = notes
                if filename:
                    updates["original_filename"] = filename

                set_clause = ", ".join(f"{k} = ?" for k in updates)
                values = list(updates.values()) + [doc_id]
                conn.execute(
                    f"UPDATE documents SET {set_clause} WHERE id = ?", values
                )

                # Update FTS index
                conn.execute("DELETE FROM doc_fts WHERE doc_id = ?", (doc_id,))
                final_name = name if name is not None else doc_name
                final_tags = tags if tags is not None else _parse_json_list(row["tags"])
                final_notes = notes if notes is not None else row["notes"]
                conn.execute(
                    """INSERT INTO doc_fts (doc_id, vault_id, name, content, tags, notes)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (doc_id, vault_id, final_name, extracted,
                     " ".join(final_tags), final_notes)
                )

                # Update vault timestamp
                conn.execute(
                    "UPDATE vaults SET updated_at = ? WHERE id = ?", (now, vault_id)
                )

                # Re-index co-occurrences and auto-link (best-effort)
                try:
                    _insert_doc_cooccurrences(conn, doc_id, final_name, final_tags, extracted)
                    _auto_link_doc_cooccurrences(conn, doc_id)
                except Exception:
                    pass

            # Step 6: Delete .intent.json.
            _delete_intent_journal(doc_dir)

        else:
            # 3. Only metadata changed (no content).
            # Guard: if no updatable fields were provided, return unchanged doc.
            has_updates = (name is not None or tags is not None or
                          category is not None or priority is not None or notes is not None)
            if not has_updates:
                # Return current doc metadata unchanged, don't update updated_at
                meta = {
                    "id": doc_id,
                    "vault_id": vault_id,
                    "name": row["name"],
                    "original_filename": row["original_filename"],
                    "file_extension": row["file_extension"],
                    "category": row["category"],
                    "priority": row["priority"],
                    "tags": _parse_json_list(row["tags"]),
                    "notes": row["notes"],
                    "file_size_bytes": row["file_size_bytes"],
                    "version_count": row["version_count"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                }

                # Report divergence on the no-op path, matching get_document().
                divergence = None
                try:
                    ctx = self._ctx_mgr.acquire(
                        doc_id,
                        row["vault_id"],
                        row["file_extension"],
                        row["version_count"],
                        write=False,
                    )
                    try:
                        divergence = ctx.divergence
                    finally:
                        self._ctx_mgr.release(ctx)
                except Exception as exc:
                    # On any lock/divergence error during a read, report None
                    # rather than blocking the read. The caller can use
                    # vault_verify to inspect.
                    logger.debug(
                        "divergence check failed for doc %s: %s", doc_id, exc
                    )

                meta["divergence"] = divergence
                return meta

            file_size = row["file_size_bytes"]
            extracted = None

            with self._db() as conn:
                updates = {"updated_at": now}
                if name is not None:
                    updates["name"] = name
                if tags is not None:
                    updates["tags"] = json.dumps(tags)
                if category is not None:
                    updates["category"] = category
                if priority is not None:
                    updates["priority"] = priority
                if notes is not None:
                    updates["notes"] = notes

                set_clause = ", ".join(f"{k} = ?" for k in updates)
                values = list(updates.values()) + [doc_id]
                conn.execute(
                    f"UPDATE documents SET {set_clause} WHERE id = ?", values
                )

                # Update FTS index
                conn.execute("DELETE FROM doc_fts WHERE doc_id = ?", (doc_id,))
                final_name = name if name is not None else doc_name
                final_tags = tags if tags is not None else _parse_json_list(row["tags"])
                final_notes = notes if notes is not None else row["notes"]
                extracted_path = doc_dir / "extracted.txt"
                extracted = extracted_path.read_text(encoding="utf-8") if extracted_path.exists() else ""
                conn.execute(
                    """INSERT INTO doc_fts (doc_id, vault_id, name, content, tags, notes)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (doc_id, vault_id, final_name, extracted,
                     " ".join(final_tags), final_notes)
                )

                # Update vault timestamp
                conn.execute(
                    "UPDATE vaults SET updated_at = ? WHERE id = ?", (now, vault_id)
                )

                # Re-index co-occurrences and auto-link (best-effort)
                try:
                    _insert_doc_cooccurrences(conn, doc_id, final_name, final_tags, extracted)
                    _auto_link_doc_cooccurrences(conn, doc_id)
                except Exception:
                    pass

            # Rewrite metadata.json with _derived: true.
            meta = {
                "id": doc_id,
                "vault_id": vault_id,
                "name": final_name,
                "original_filename": row["original_filename"],
                "file_extension": ext_old,
                "category": category if category is not None else row["category"],
                "priority": priority if priority is not None else row["priority"],
                "tags": final_tags,
                "notes": final_notes,
                "created_at": row["created_at"],
                "updated_at": now,
                "file_size_bytes": file_size,
                "version_count": version_count,
                "_derived": True,
                "_comment": "Derived from DB. DB is source of truth.",
            }
            _safe_write_json(
                doc_dir / "metadata.json", meta, mode=0o600,
            )

        # Post-DB: Lance indexing + cross-product linking.
        if content is not None or name is not None:
            self._lance_write_safe(doc_id, vault_id, final_name, extracted)
            # Phase 2a: embedding-based auto-link (Pro only, errors never propagate)
            is_pro = get_tier(self.root) == TIER_PRO
            if is_pro and self._lance_index is not None:
                with self._db() as conn:
                    try:
                        _auto_link_doc_embeddings(conn, doc_id, self._lance_index, is_pro=True)
                    except Exception:
                        pass
            # Phase 2b: save-triggered cross-product linking (Pro only, best-effort)
            try:
                self.cross_link_doc(doc_id, vault_id)
            except Exception:
                pass

        # Return fresh metadata
        result = self.get_document(doc_id)
        if version_rotated and result:
            result['version_rotated_warning'] = (
                'Free-tier version cap reached; oldest version rotated out. '
                'Upgrade to Pro for unlimited version history.'
            )
        if extraction_warning and result:
            result["extraction_warning"] = extraction_warning
        return result

    def remove_document(self, doc_id: str) -> bool:
        """Soft-delete a document. Returns True if found.

        Also cleans up doc_links (both directions), doc_cooccurrences,
        and Lance rows so stale relationship data never surfaces in
        find_related or inflates cooccurrence counts (SH-104431/WG-32).
        """
        deleted = False
        with self._db() as conn:
            cursor = conn.execute(
                "UPDATE documents SET deleted = 1, updated_at = ? WHERE id = ? AND deleted = 0",
                (self._now(), doc_id)
            )
            if cursor.rowcount > 0:
                conn.execute("DELETE FROM doc_fts WHERE doc_id = ?", (doc_id,))
                # Clean up link rows in both directions (SH-104431)
                conn.execute(
                    "DELETE FROM doc_links WHERE source_doc_id = ? OR target_doc_id = ?",
                    (doc_id, doc_id)
                )
                # Clean up cooccurrence rows (SH-104431)
                conn.execute(
                    "DELETE FROM doc_cooccurrences WHERE doc_id = ?",
                    (doc_id,)
                )
                deleted = True
        if deleted:
            self._lance_delete_safe(doc_id)
        return deleted

    def get_document(self, doc_id: str) -> Optional[Dict[str, Any]]:
        """Get document metadata by ID.

        Includes a ``divergence`` field (r6/SH-100432): None if the
        version history is clean, or a dict with ``kind``, ``detail``,
        and ``remedy`` keys if divergence is detected.  For reads,
        divergence is reported but does not block (r6/H2).
        """
        with self._db() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE id = ? AND deleted = 0", (doc_id,)
            ).fetchone()
            if not row:
                return None
            result = {
                "id": row["id"],
                "vault_id": row["vault_id"],
                "name": row["name"],
                "original_filename": row["original_filename"],
                "file_extension": row["file_extension"],
                "category": row["category"],
                "priority": row["priority"],
                "tags": _parse_json_list(row["tags"]),
                "notes": row["notes"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "file_size_bytes": row["file_size_bytes"],
                "version_count": row["version_count"],
            }

        # r6: report divergence for reads (non-blocking).
        divergence = None
        try:
            ctx = self._ctx_mgr.acquire(
                doc_id, row["vault_id"], row["file_extension"],
                row["version_count"], write=False,
            )
            try:
                divergence = ctx.divergence
            finally:
                self._ctx_mgr.release(ctx)
        except Exception as exc:
            # On any lock/divergence error during a read, report None
            # rather than blocking the read.  The caller can use
            # vault_verify to inspect.
            logger.debug(
                "divergence check failed for doc %s: %s", doc_id, exc,
            )
        result["divergence"] = divergence
        return result

    def get_document_content(self, doc_id: str) -> Optional[str]:
        """Read the extracted text content of a document."""
        with self._db() as conn:
            row = conn.execute(
                "SELECT vault_id FROM documents WHERE id = ? AND deleted = 0", (doc_id,)
            ).fetchone()
            if not row:
                return None
            extracted_path = self.vaults_dir / row["vault_id"] / "docs" / doc_id / "extracted.txt"
            if extracted_path.exists():
                return extracted_path.read_text(encoding="utf-8")
            return ""

    def get_document_raw_path(self, doc_id: str) -> Optional[Path]:
        """Get the path to the raw document file."""
        with self._db() as conn:
            row = conn.execute(
                "SELECT vault_id, file_extension FROM documents WHERE id = ? AND deleted = 0",
                (doc_id,)
            ).fetchone()
            if not row:
                return None
            return self.vaults_dir / row["vault_id"] / "docs" / doc_id / f"current{row['file_extension']}"

    def list_documents(self, vault_id: str, sort_by: str = "updated_at",
                       sort_order: str = "desc", category: Optional[str] = None,
                       tag: Optional[str] = None,
                       limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        """List documents in a vault with filtering and sorting."""
        valid_sorts = {"name", "updated_at", "created_at", "file_size_bytes", "category"}
        if sort_by not in valid_sorts:
            sort_by = "updated_at"
        if sort_order.lower() not in ("asc", "desc"):
            sort_order = "desc"

        with self._db() as conn:
            where_parts = ["vault_id = ?", "deleted = 0"]
            params: list = [vault_id]

            if category:
                where_parts.append("category = ?")
                params.append(category)

            if tag:
                where_parts.append("tags LIKE ?")
                params.append(f'%"{tag}"%')

            where_clause = " AND ".join(where_parts)

            # Get total count
            total = conn.execute(
                f"SELECT COUNT(*) as cnt FROM documents WHERE {where_clause}", params
            ).fetchone()["cnt"]

            # Get page
            rows = conn.execute(
                f"""SELECT * FROM documents WHERE {where_clause}
                    ORDER BY {sort_by} {sort_order}
                    LIMIT ? OFFSET ?""",
                params + [limit, offset]
            ).fetchall()

            docs = []
            for row in rows:
                docs.append({
                    "id": row["id"],
                    "name": row["name"],
                    "original_filename": row["original_filename"],
                    "file_extension": row["file_extension"],
                    "category": row["category"],
                    "priority": row["priority"],
                    "tags": _parse_json_list(row["tags"]),
                    "notes": row["notes"],
                    "updated_at": row["updated_at"],
                    "file_size_bytes": row["file_size_bytes"],
                    "version_count": row["version_count"],
                })

            return {
                "total": total,
                "count": len(docs),
                "offset": offset,
                "has_more": total > offset + len(docs),
                "documents": docs,
            }

    # -------------------------------------------------------------------
    # Search
    # -------------------------------------------------------------------

    # Defined in fts_query.py -- the single definition shared with the
    # fallback script. Kept as a staticmethod so existing callers work.
    _sanitize_fts_query = staticmethod(sanitize_fts_query)

    def search(self, query: str, vault_id: Optional[str] = None,
               limit: int = 20, offset: int = 0) -> Dict[str, Any]:
        """Full-text search across document contents using FTS5.

        If vault_id is provided, searches only that vault.
        Otherwise searches all vaults (cross-vault search).

        Returns a dict with an "error" key (and empty results) when the
        query is malformed FTS5 syntax, so callers can surface a structured
        error instead of silently-sanitized results (WG-32 D-35).
        """
        # WG-32 D-35: reject malformed FTS5 input before sanitization hides it.
        fts_error = validate_fts_query(query)
        if fts_error is not None:
            return {
                "query": query,
                "scope": vault_id or "all_vaults",
                "count": 0,
                "results": [],
                "error": fts_error,
            }
        # OPP-010: Sanitize FTS5 MATCH input to prevent operator injection
        safe_query = self._sanitize_fts_query(query)
        with self._db() as conn:
            if vault_id:
                rows = conn.execute(
                    """SELECT doc_id, vault_id, name,
                              snippet(doc_fts, 3, '>>>', '<<<', '...', 40) as snippet,
                              rank
                       FROM doc_fts
                       WHERE doc_fts MATCH ? AND vault_id = ?
                       ORDER BY rank
                       LIMIT ? OFFSET ?""",
                    (safe_query, vault_id, limit, offset)
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT doc_id, vault_id, name,
                              snippet(doc_fts, 3, '>>>', '<<<', '...', 40) as snippet,
                              rank
                       FROM doc_fts
                       WHERE doc_fts MATCH ?
                       ORDER BY rank
                       LIMIT ? OFFSET ?""",
                    (safe_query, limit, offset)
                ).fetchall()

            results = []
            for row in rows:
                # Get vault name for context
                vault_row = conn.execute(
                    "SELECT name FROM vaults WHERE id = ?", (row["vault_id"],)
                ).fetchone()
                vault_name = vault_row["name"] if vault_row else "Unknown"

                results.append({
                    "doc_id": row["doc_id"],
                    "vault_id": row["vault_id"],
                    "vault_name": vault_name,
                    "doc_name": row["name"],
                    "snippet": row["snippet"],
                    "relevance_rank": row["rank"],
                })

            return {
                "query": query,
                "scope": vault_id or "all_vaults",
                "count": len(results),
                "results": results,
            }

    def search_by_tag(self, tag: str, vault_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Find all documents with a specific tag."""
        with self._db() as conn:
            if vault_id:
                rows = conn.execute(
                    """SELECT d.*, v.name as vault_name FROM documents d
                       JOIN vaults v ON d.vault_id = v.id
                       WHERE d.tags LIKE ? AND d.vault_id = ? AND d.deleted = 0
                       ORDER BY d.updated_at DESC""",
                    (f'%"{tag}"%', vault_id)
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT d.*, v.name as vault_name FROM documents d
                       JOIN vaults v ON d.vault_id = v.id
                       WHERE d.tags LIKE ? AND d.deleted = 0
                       ORDER BY d.updated_at DESC""",
                    (f'%"{tag}"%',)
                ).fetchall()

            return [
                {
                    "id": r["id"],
                    "vault_id": r["vault_id"],
                    "vault_name": r["vault_name"],
                    "name": r["name"],
                    "category": r["category"],
                    "tags": json.loads(r["tags"]),
                    "updated_at": r["updated_at"],
                    "file_size_bytes": r["file_size_bytes"],
                }
                for r in rows
            ]

    # -------------------------------------------------------------------
    # Injection cap (SH-12014)
    # -------------------------------------------------------------------

    def get_vault_max_updated_at(self, vault_id: str) -> str:
        """Return MAX(updated_at) for documents in a vault, or '' if empty."""
        with self._db() as conn:
            row = conn.execute(
                "SELECT MAX(updated_at) FROM documents WHERE vault_id = ? AND deleted = 0",
                (vault_id,)
            ).fetchone()
            return row[0] or ""

    def get_injection_cap(self, vault_id: str) -> Optional[int]:
        """Return vault-level injection_cap_tokens, or None if not set."""
        with self._db() as conn:
            row = conn.execute(
                "SELECT injection_cap_tokens FROM vaults WHERE id = ?", (vault_id,)
            ).fetchone()
            if row is None:
                return None
            return row[0]  # int or None

    def set_injection_cap(self, vault_id: str, tokens: int) -> bool:
        """Set injection_cap_tokens for a vault. Returns False if vault not found."""
        with self._db() as conn:
            row = conn.execute("SELECT id FROM vaults WHERE id = ?", (vault_id,)).fetchone()
            if not row:
                return False
            conn.execute(
                "UPDATE vaults SET injection_cap_tokens = ? WHERE id = ?",
                (tokens, vault_id)
            )
            return True

    def get_docs_for_injection(
        self,
        vault_id: str,
        query: str = "",
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """Return ranked docs for injection.

        With query: ranked by FTS5 score DESC, priority_weight DESC, updated_at DESC, doc_id DESC.
        Without query: ranked by priority_weight DESC, updated_at DESC, doc_id DESC.

        Returns list of dicts with keys: doc_id, name, priority, updated_at, content.
        Content is the extracted text from disk.
        """
        _PWEIGHT = "CASE priority WHEN 'authoritative' THEN 4 WHEN 'normal' THEN 3 " \
                   "WHEN 'draft' THEN 2 WHEN 'outdated' THEN 1 ELSE 3 END"

        with self._db() as conn:
            if query.strip():
                safe_q = self._sanitize_fts_query(query)
                rows = conn.execute(
                    f"""SELECT d.id, d.name, d.priority, d.updated_at,
                               {_PWEIGHT} AS priority_weight,
                               fts.rank AS fts_rank
                        FROM doc_fts fts
                        JOIN documents d ON d.id = fts.doc_id
                        WHERE fts.doc_fts MATCH ?
                          AND d.vault_id = ?
                          AND d.deleted = 0
                        ORDER BY fts.rank DESC, priority_weight DESC, d.updated_at DESC, d.id DESC
                        LIMIT ?""",
                    (safe_q, vault_id, limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""SELECT id, name, priority, updated_at,
                               {_PWEIGHT} AS priority_weight
                        FROM documents
                        WHERE vault_id = ? AND deleted = 0
                        ORDER BY priority_weight DESC, updated_at DESC, id DESC
                        LIMIT ?""",
                    (vault_id, limit)
                ).fetchall()

        # Fetch content from disk (outside DB connection to avoid long-held locks)
        result = []
        for row in rows:
            doc_id = row[0]
            extracted_path = self.vaults_dir / vault_id / "docs" / doc_id / "extracted.txt"
            content = ""
            if extracted_path.exists():
                try:
                    content = extracted_path.read_text(encoding="utf-8")
                except OSError:
                    content = ""
            result.append({
                "doc_id": doc_id,
                "name": row[1],
                "priority": row[2],
                "updated_at": row[3],
                "content": content,
            })
        return result

    def get_docs_for_injection_by_tags(
        self,
        vault_id: str,
        tags: List[str],
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        """Return docs matching any of the given tags, ordered by priority + recency."""
        if not tags:
            return []

        _PWEIGHT = "CASE priority WHEN 'authoritative' THEN 4 WHEN 'normal' THEN 3 " \
                   "WHEN 'draft' THEN 2 WHEN 'outdated' THEN 1 ELSE 3 END"

        tag_clauses = " OR ".join(f'tags LIKE ?' for _ in tags)
        tag_params = [f'%"{t}"%' for t in tags]

        with self._db() as conn:
            rows = conn.execute(
                f"""SELECT id, name, priority, updated_at,
                           {_PWEIGHT} AS priority_weight
                    FROM documents
                    WHERE vault_id = ? AND deleted = 0
                      AND ({tag_clauses})
                    ORDER BY priority_weight DESC, updated_at DESC, id DESC
                    LIMIT ?""",
                [vault_id] + tag_params + [limit]
            ).fetchall()

        result = []
        for row in rows:
            doc_id = row[0]
            extracted_path = self.vaults_dir / vault_id / "docs" / doc_id / "extracted.txt"
            content = ""
            if extracted_path.exists():
                try:
                    content = extracted_path.read_text(encoding="utf-8")
                except OSError:
                    content = ""
            result.append({
                "doc_id": doc_id,
                "name": row[1],
                "priority": row[2],
                "updated_at": row[3],
                "content": content,
            })
        return result

    # -------------------------------------------------------------------
    # Tagging and metadata
    # -------------------------------------------------------------------

    def tag_document(self, doc_id: str, add_tags: Optional[List[str]] = None,
                     remove_tags: Optional[List[str]] = None) -> Optional[List[str]]:
        """Add or remove tags from a document. Returns final tag list, or None if not found."""
        with self._db() as conn:
            row = conn.execute(
                "SELECT tags FROM documents WHERE id = ? AND deleted = 0", (doc_id,)
            ).fetchone()
            if not row:
                return None

            current_tags = set(_parse_json_list(row["tags"]))
            if add_tags:
                current_tags.update(add_tags)
            if remove_tags:
                current_tags -= set(remove_tags)

            final_tags = sorted(current_tags)
            conn.execute(
                "UPDATE documents SET tags = ?, updated_at = ? WHERE id = ?",
                (json.dumps(final_tags), self._now(), doc_id)
            )

            # Update FTS
            fts_row = conn.execute(
                "SELECT rowid, name, content, notes FROM doc_fts WHERE doc_id = ?", (doc_id,)
            ).fetchone()
            if fts_row:
                conn.execute("DELETE FROM doc_fts WHERE doc_id = ?", (doc_id,))
                conn.execute(
                    """INSERT INTO doc_fts (doc_id, vault_id, name, content, tags, notes)
                       VALUES (?, (SELECT vault_id FROM documents WHERE id = ?),
                               ?, ?, ?, ?)""",
                    (doc_id, doc_id, fts_row["name"], fts_row["content"],
                     " ".join(final_tags), fts_row["notes"])
                )

            return final_tags

    def bulk_tag(self, doc_ids: List[str], add_tags: Optional[List[str]] = None,
                 remove_tags: Optional[List[str]] = None) -> int:
        """Apply tag changes to multiple documents in a single transaction. Returns count of modified docs."""
        if not doc_ids:
            return 0
        with self._db() as conn:
            placeholders = ','.join('?' * len(doc_ids))
            rows = conn.execute(
                f"SELECT id, tags FROM documents WHERE id IN ({placeholders}) AND deleted = 0",
                doc_ids
            ).fetchall()
            count = 0
            now = self._now()
            for row in rows:
                current_tags = set(_parse_json_list(row["tags"]))
                if add_tags:
                    current_tags.update(add_tags)
                if remove_tags:
                    current_tags -= set(remove_tags)
                final_tags = sorted(current_tags)
                conn.execute(
                    "UPDATE documents SET tags = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(final_tags), now, row["id"])
                )
                fts_row = conn.execute(
                    "SELECT name, content, notes FROM doc_fts WHERE doc_id = ?", (row["id"],)
                ).fetchone()
                if fts_row:
                    conn.execute("DELETE FROM doc_fts WHERE doc_id = ?", (row["id"],))
                    conn.execute(
                        """INSERT INTO doc_fts (doc_id, vault_id, name, content, tags, notes)
                           VALUES (?, (SELECT vault_id FROM documents WHERE id = ?),
                                   ?, ?, ?, ?)""",
                        (row["id"], row["id"], fts_row["name"], fts_row["content"],
                         " ".join(final_tags), fts_row["notes"])
                    )
                count += 1
        return count

    # -------------------------------------------------------------------
    # Version history
    # -------------------------------------------------------------------

    def get_doc_history(self, doc_id: str) -> Optional[Dict[str, Any]]:
        """Get version history for a document. Returns list of versions.

        Implements the r6 proposal (SH-100432):
        1. Read DB row for vault_id, file_extension, version_count.
        2. Acquire _doc_context (write=False) -- reads hold lock in
           shared mode.
        3. Glob history/v* content files and v{N}.meta.json sidecars.
        4. For each version number 1..max_evidenced:
           - content file exists: status="present", read sidecar for
             annotation.
           - no content file but sidecar has rotated_at: status="rotated".
           - no content file and no rotation record: status="missing".
        5. Mark current version (highest present content file ==
           current{ext}).
        6. Include divergence field from DocContext.
        7. Fix the file_size_bytes=0 bug for current version.
        """
        with self._db() as conn:
            row = conn.execute(
                "SELECT vault_id, file_extension, version_count, "
                "file_size_bytes FROM documents "
                "WHERE id = ? AND deleted = 0",
                (doc_id,)
            ).fetchone()
            if not row:
                return None
            vault_id = row["vault_id"]
            ext = row["file_extension"]
            version_count = row["version_count"]
            db_file_size = row["file_size_bytes"]

        doc_dir = self.vaults_dir / vault_id / "docs" / doc_id
        history_dir = doc_dir / "history"

        # 2. Acquire _doc_context (write=False) for divergence check.
        divergence = None
        try:
            ctx = self._ctx_mgr.acquire(
                doc_id, vault_id, ext, version_count, write=False,
            )
            try:
                divergence = ctx.divergence
            finally:
                self._ctx_mgr.release(ctx)
        except Exception as exc:
            # On lock/divergence error during a read, report None.
            logger.debug(
                "divergence check failed for doc %s history: %s",
                doc_id, exc,
            )

        # 3. Glob content files and sidecars.
        content_files = _content_file_glob(history_dir)
        sidecar_files = _sidecar_glob(history_dir)

        # Build version-number -> content_file and version_number ->
        # sidecar maps.
        content_map: Dict[int, Path] = {}
        for cf in content_files:
            v = _parse_version_number(cf.name)
            if v is not None:
                content_map[v] = cf

        sidecar_map: Dict[int, Path] = {}
        for sc in sidecar_files:
            v = _parse_version_number(sc.name)
            if v is not None:
                sidecar_map[v] = sc

        # 4. Determine max_evidenced version number.
        all_evidenced = _all_evidenced_numbers(history_dir)
        max_evidenced = max(all_evidenced) if all_evidenced else 0
        # Include the current version (from DB) in the range.
        check_max = max(max_evidenced, version_count)

        versions: List[Dict[str, Any]] = []
        current_version_number = version_count

        for v in range(1, check_max + 1):
            cf = content_map.get(v)
            sc_path = sidecar_map.get(v)

            if cf is not None:
                # Content file exists: status="present".
                try:
                    stat_info = cf.stat()
                    size = stat_info.st_size
                    mtime = datetime.fromtimestamp(
                        stat_info.st_mtime, tz=timezone.utc
                    ).isoformat()
                except OSError:
                    size = 0
                    mtime = self._now()

                entry: Dict[str, Any] = {
                    "version": v,
                    "status": "present",
                    "file_size_bytes": size,
                    "modified_at": mtime,
                }

                # Read sidecar for annotation (non-blocking on code paths).
                if sc_path is not None:
                    sc = _validate_sidecar(sc_path, v)
                    if sc is not None:
                        entry["annotation"] = {
                            "saved_at": sc.get("saved_at"),
                            "author": sc.get("author"),
                            "session_id": sc.get("session_id"),
                            "note": sc.get("note"),
                            "op": sc.get("op"),
                            "provenance": sc.get("provenance"),
                        }

                # Check if this is the current version.
                current_path = doc_dir / f"current{ext}"
                if cf.resolve() == current_path.resolve():
                    entry["current"] = True
                    current_version_number = v
                versions.append(entry)

            elif sc_path is not None:
                # No content file but sidecar exists.
                sc = _validate_sidecar(sc_path, v)
                if sc is not None and sc.get("rotated_at"):
                    # Rotated version.
                    entry = {
                        "version": v,
                        "status": "rotated",
                        "file_size_bytes": sc.get("size_bytes", 0),
                        "modified_at": sc.get("rotated_at"),
                        "annotation": {
                            "saved_at": sc.get("saved_at"),
                            "author": sc.get("author"),
                            "session_id": sc.get("session_id"),
                            "note": sc.get("note"),
                            "op": sc.get("op"),
                            "provenance": sc.get("provenance"),
                            "rotated_at": sc.get("rotated_at"),
                        },
                    }
                else:
                    # Sidecar exists but no rotation record.
                    entry = {
                        "version": v,
                        "status": "missing",
                        "file_size_bytes": sc.get("size_bytes", 0) if sc else 0,
                        "modified_at": sc.get("saved_at") if sc else self._now(),
                    }
                    if sc is not None:
                        entry["annotation"] = {
                            "saved_at": sc.get("saved_at"),
                            "author": sc.get("author"),
                            "session_id": sc.get("session_id"),
                            "note": sc.get("note"),
                            "op": sc.get("op"),
                            "provenance": sc.get("provenance"),
                        }
                versions.append(entry)

            else:
                # No content file and no sidecar.
                versions.append({
                    "version": v,
                    "status": "missing",
                    "file_size_bytes": 0,
                    "modified_at": self._now(),
                })

        # 5. Ensure the current version is marked. The current version
        # is the one whose content file matches current{ext}. If no
        # history content file matches (e.g., version_count is ahead),
        # add the current version from DB.
        has_current = any(e.get("current") for e in versions)
        if not has_current:
            # The current version is version_count (from DB).
            # Fix the file_size_bytes=0 bug: use the DB value.
            current_entry = {
                "version": version_count,
                "status": "present",
                "file_size_bytes": db_file_size,
                "modified_at": self._now(),
                "current": True,
            }
            # Check if there's already an entry for this version.
            found = False
            for e in versions:
                if e["version"] == version_count:
                    e["current"] = True
                    e["file_size_bytes"] = db_file_size
                    e["status"] = "present"
                    found = True
                    break
            if not found:
                versions.append(current_entry)

        # 6. Include divergence field.
        result = {
            "versions": versions,
            "divergence": divergence,
        }
        return result

    # -------------------------------------------------------------------
    # Document version restore (vault_doc_restore core, SH-102198)
    # -------------------------------------------------------------------

    def restore_document_version(
        self, doc_id: str, version: int
    ) -> Dict[str, Any]:
        """Restore a document to a previous version (vault_doc_restore core).

        Extracted from server.py's inline vault_doc_restore (SH-102198) so
        the fallback script and loredocs-cli are second callers of this
        logic, never a second implementation. Resolution follows the r6
        convention:

        1. The version's content file is resolved through the canonical
           _content_file_glob / _parse_version_number helpers (never a raw
           glob or regex).
        2. A missing content file with a rotated sidecar reports the
           rotation record instead of a bare not-found.
        3. The bytes are written back through update_document(), so the
           current version is archived first (r6 write ordering) and the
           restored bytes become current.

        Restoring a version twice is idempotent: the second restore
        archives the (identical) current bytes and update_document() skips
        the duplicate archive by hash comparison.

        Returns {"ok": bool, "message": str}. Failure messages carry the
        same "Error: ..." strings the MCP tool returned before the
        extraction, so server.py's response text is unchanged.
        """
        doc = self.get_document(doc_id)
        if not doc:
            return {
                "ok": False,
                "message": f"Error: Document '{doc_id}' not found.",
            }
        previous_count = doc["version_count"]

        doc_dir = self.vaults_dir / doc["vault_id"] / "docs" / doc_id
        history_dir = doc_dir / "history"

        content_files = sorted(
            _content_file_glob(history_dir),
            key=lambda p: (_parse_version_number(p.name) or 0, p.name),
        )
        version_file = next(
            (
                p for p in content_files
                if _parse_version_number(p.name) == version
            ),
            None,
        )
        if version_file is None or not version_file.is_file():
            sidecar = _validate_sidecar(
                history_dir / f"v{version}.meta.json", version
            )
            if sidecar is not None and sidecar.get("rotated_at"):
                return {
                    "ok": False,
                    "message": (
                        f"Error: Version {version} of document '{doc_id}' "
                        f"was rotated (removed by retention). "
                        f"Rotated at: {sidecar['rotated_at']}."
                    ),
                }
            return {
                "ok": False,
                "message": (
                    f"Error: Version {version} not found for document "
                    f"'{doc_id}'."
                ),
            }

        content = version_file.read_bytes()
        result = self.update_document(
            doc_id,
            content=content,
            filename=doc["original_filename"],
        )
        if result:
            return {
                "ok": True,
                "message": (
                    f"Document '{doc['name']}' restored to version {version}. "
                    f"Previous content saved as v{previous_count}."
                ),
            }
        return {"ok": False, "message": "Error: Could not restore version."}


    # -------------------------------------------------------------------
    # Vault verification (r6 / SH-100432)
    # -------------------------------------------------------------------

    def verify_document(self, doc_id: str, repair: bool = False,
                        confirm: Optional[str] = None) -> str:
        """Read-only verification of a single document's version history.

        Reports: stale journals, recovery orphans, missing/invalid/too-new
        sidecars, missing versions, annotation disagreements,
        version_count drift, divergence, unrecognized files, conflict
        files, permissions advisory.

        repair=True: replay stale journals, move invalid/too-new sidecars
        aside, realign version_count. Never deletes content. Never
        overwrites.

        confirm gates: 'history-loss', 'history-jump', 'history-rollback',
        'history-holes', 'lock-unusable'. Each writes a marker file and
        removes nothing.

        Returns a human-readable report string.
        """
        with self._db() as conn:
            row = conn.execute(
                "SELECT vault_id, file_extension, version_count, name "
                "FROM documents WHERE id = ? AND deleted = 0",
                (doc_id,)
            ).fetchone()
            if not row:
                return f"Document {doc_id} not found."
            vault_id = row["vault_id"]
            ext = row["file_extension"]
            version_count = row["version_count"]
            doc_name = row["name"]

        doc_dir = self.vaults_dir / vault_id / "docs" / doc_id
        history_dir = doc_dir / "history"

        report_lines: List[str] = []
        report_lines.append(f"Verify document: {doc_id} ('{doc_name}')")
        report_lines.append(f"  vault_id: {vault_id}")
        report_lines.append(f"  ext: {ext}, version_count (DB): {version_count}")
        report_lines.append("")

        # 1. Check for stale intent journal.
        journal = _read_intent_journal(doc_dir)
        if journal is not None:
            report_lines.append(
                "  [ISSUE] Stale intent journal found (.intent.json)."
            )
            report_lines.append(
                f"    op={journal.get('op')}, "
                f"from_version={journal.get('from_version')}, "
                f"to_version={journal.get('to_version')}"
            )
            if repair:
                # Replay the journal via DocContextManager.
                try:
                    ctx = self._ctx_mgr.acquire(
                        doc_id, vault_id, ext, version_count, write=True,
                    )
                    try:
                        # The acquire() already replays the journal.
                        report_lines.append(
                            "  [REPAIR] Journal replayed during acquire."
                        )
                    finally:
                        self._ctx_mgr.release(ctx)
                except Exception as exc:
                    report_lines.append(
                        f"  [REPAIR] Journal replay failed: {exc}"
                    )
            report_lines.append("")

        # 2. Check for recovery orphans.
        orphan_files = []
        if doc_dir.is_dir():
            for entry in doc_dir.iterdir():
                if "current.new.orphan-" in entry.name:
                    orphan_files.append(entry.name)
        if orphan_files:
            report_lines.append(
                f"  [ISSUE] Recovery orphan(s) found: {orphan_files}"
            )
            report_lines.append(
                "    These are unattributable current.new bytes from a "
                "failed update. Review and remove manually if not needed."
            )
            report_lines.append("")

        # 3. Check lock health.
        lock_path = doc_dir / ".lock"
        if lock_path.exists():
            if not _check_lock_health(lock_path):
                report_lines.append(
                    f"  [ISSUE] Lock file at {lock_path} is malformed."
                )
                if confirm == "lock-unusable" and repair:
                    ts = _timestamp_suffix()
                    unusable_path = doc_dir / f".lock.unusable-{ts}"
                    try:
                        os.replace(str(lock_path), str(unusable_path))
                        report_lines.append(
                            f"  [REPAIR] Renamed malformed lock to {unusable_path.name}."
                        )
                    except OSError as exc:
                        report_lines.append(
                            f"  [REPAIR FAILED] Could not rename lock: {exc}"
                        )
            report_lines.append("")

        # 4. Acquire context (read-only) for divergence check.
        divergence = None
        try:
            ctx = self._ctx_mgr.acquire(
                doc_id, vault_id, ext, version_count, write=False,
            )
            try:
                divergence = ctx.divergence
                fs_max = ctx.fs_max
                sidecar_max = ctx.sidecar_max
                highwater = ctx.highwater
                reset_floor = ctx.reset_floor
            finally:
                self._ctx_mgr.release(ctx)
        except Exception as exc:
            report_lines.append(f"  [ISSUE] Could not acquire context: {exc}")
            fs_max = _fs_max_version(history_dir)
            sidecar_max = _sidecar_max_version(history_dir)
            highwater = _read_highwater(history_dir)
            reset_floor = _read_reset_floor(doc_dir)

        report_lines.append(
            f"  Identity sources: fs_max={fs_max}, sidecar_max={sidecar_max}, "
            f"highwater={highwater}, reset_floor={reset_floor}, "
            f"db_count={version_count}"
        )

        # 5. Report divergence.
        if divergence is not None:
            report_lines.append(
                f"  [DIVERGENCE] kind={divergence['kind']}"
            )
            report_lines.append(f"    detail: {divergence['detail']}")
            report_lines.append(f"    remedy: {divergence['remedy']}")

            # Confirm-gated repairs for divergence.
            if repair and confirm == divergence["kind"]:
                if divergence["kind"] in (
                    "history-loss", "history-jump", "history-rollback",
                    "history-holes",
                ):
                    # Write a .history_reset.json marker file.
                    reset_data = {
                        "observed_fs_max": fs_max,
                        "db_version_count": version_count,
                        "direction": divergence["kind"],
                        "reset_at": self._now(),
                        "confirm": confirm,
                    }
                    reset_path = doc_dir / ".history_reset.json"
                    _safe_write_json(reset_path, reset_data, mode=0o600)
                    report_lines.append(
                        f"  [REPAIR] Wrote {reset_path.name} with floor="
                        f"{max(fs_max, version_count)}."
                    )
        else:
            report_lines.append("  [OK] No divergence detected.")
        report_lines.append("")

        # 6. Check sidecars.
        sidecars = _sidecar_glob(history_dir)
        for sc_path in sidecars:
            v = _parse_version_number(sc_path.name)
            if v is None:
                continue
            sc = _validate_sidecar(sc_path, v)
            if sc is None:
                report_lines.append(
                    f"  [ISSUE] Invalid sidecar: {sc_path.name}"
                )
                if repair:
                    ts = _timestamp_suffix()
                    invalid_path = history_dir / f"{sc_path.name}.invalid-{ts}"
                    try:
                        os.replace(str(sc_path), str(invalid_path))
                        report_lines.append(
                            f"  [REPAIR] Moved invalid sidecar to {invalid_path.name}."
                        )
                    except OSError as exc:
                        report_lines.append(
                            f"  [REPAIR FAILED] {exc}"
                        )

            # Check for too-new sidecars (version > max_evidenced + 1).
            if v > max(fs_max, sidecar_max, version_count) + 1:
                report_lines.append(
                    f"  [ISSUE] Too-new sidecar: {sc_path.name} "
                    f"(version {v} exceeds observed max + 1)"
                )
                if repair:
                    ts = _timestamp_suffix()
                    superseded_path = history_dir / f"{sc_path.name}.superseded-{ts}"
                    try:
                        os.replace(str(sc_path), str(superseded_path))
                    except OSError as exc:
                        report_lines.append(
                            f"  [REPAIR FAILED] {exc}"
                        )
        report_lines.append("")

        # 7. Check for missing versions (holes).
        all_evidenced = _all_evidenced_numbers(history_dir)
        # The current version lives in current{ext}, NOT in history/, so it is
        # never evidenced by a numbered history file or sidecar.  The highest
        # version we can expect to be evidenced in history/ is
        # version_count - 1 (the most recently archived version); the current
        # version itself is excluded from the gap-free range.  Including
        # version_count here made every fresh document report a false
        # "Missing version numbers" for its own current version (WG-32 VERIF-10
        # / D-33: 1617/1617 docs flagged identically).
        check_max = max(fs_max, sidecar_max, version_count - 1)
        missing = [n for n in range(1, check_max + 1) if n not in all_evidenced]
        if missing:
            if len(missing) <= 20:
                missing_str = ", ".join(str(n) for n in missing)
            else:
                missing_str = ", ".join(str(n) for n in missing[:20]) + "..."
            report_lines.append(
                f"  [ISSUE] Missing version numbers: [{missing_str}]"
            )
        report_lines.append("")

        # 8. Check for conflict files.
        if history_dir.is_dir():
            conflicts = [
                f.name for f in history_dir.iterdir()
                if ".conflict-" in f.name
            ]
            if conflicts:
                report_lines.append(
                    f"  [ISSUE] Conflict files in history: {conflicts}"
                )
                report_lines.append(
                    "    These are byte sequences that differed from the "
                    "journal. Review and remove manually if not needed."
                )
        report_lines.append("")

        # 9. Check for unrecognized files in history.
        if history_dir.is_dir():
            # Import the regexes from version_storage for pattern matching.
            from .version_storage import _RE_CONTENT_FILE, _RE_SIDECAR_FILE
            infra_names = {".highwater"}
            for entry in history_dir.iterdir():
                if entry.name.startswith("."):
                    if entry.name not in infra_names and not entry.name.startswith(".v"):
                        report_lines.append(
                            f"  [WARN] Unrecognized dot-file in history: {entry.name}"
                        )
                    continue
                if not _RE_CONTENT_FILE.match(entry.name) and not _RE_SIDECAR_FILE.match(entry.name):
                    if ".conflict-" not in entry.name and ".invalid-" not in entry.name:
                        report_lines.append(
                            f"  [WARN] Unrecognized file in history: {entry.name}"
                        )
        report_lines.append("")

        # 10. version_count drift check.
        if fs_max > version_count + 1:
            report_lines.append(
                f"  [ISSUE] version_count drift: DB={version_count}, "
                f"fs_max={fs_max}. DB is behind the filesystem."
            )
            if repair:
                # Realign version_count to fs_max.
                with self._db() as conn:
                    conn.execute(
                        "UPDATE documents SET version_count = ? WHERE id = ?",
                        (fs_max, doc_id),
                    )
                report_lines.append(
                    f"  [REPAIR] Realigned version_count to {fs_max}."
                )
        report_lines.append("")

        # 11. Permissions advisory (macOS).
        if platform.system() == "Darwin":
            report_lines.append(
                "  [INFO] macOS: ensure vault directory is not under "
                "a cloud-synced path (iCloud, Dropbox, OneDrive, "
                "Google Drive). Cloud sync can split writes and roll "
                "back version history."
            )

        return "\n".join(report_lines)

    def _verify_link_integrity(self, vault_id: str) -> List[str]:
        """Report dangling doc_links / doc_cooccurrences rows for a vault.

        A doc_link is dangling when its source_doc_id or target_doc_id does not
        resolve to a live (deleted=0) document row -- i.e. the referenced
        document was soft-deleted (deleted=1) or hard-deleted (row removed via
        SQL).  A doc_cooccurrence is dangling when its doc_id does not resolve
        to a live document row.

        Scoping:
        - doc_links are scoped to this vault via source_vault_id /
          target_vault_id (the columns survive even when the referenced
          document row is gone).
        - doc_cooccurrences carry no vault id.  A soft-deleted document still
          has a documents row, so those are scoped via d.vault_id.  A
          hard-deleted document has no row at all, so its orphan
          co-occurrence rows cannot be attributed to a vault and are reported
          under every vault that is verified.

        Read-only: never mutates the database.
        """
        lines: List[str] = []
        with self._db() as conn:
            live_ids = {r["id"] for r in conn.execute(
                "SELECT id FROM documents WHERE deleted = 0"
            ).fetchall()}

            links = conn.execute(
                "SELECT id, source_doc_id, target_doc_id FROM doc_links "
                "WHERE source_vault_id = ? OR target_vault_id = ?",
                (vault_id, vault_id),
            ).fetchall()
            for link in links:
                if (link["source_doc_id"] not in live_ids
                        or link["target_doc_id"] not in live_ids):
                    lines.append(
                        f"  [ISSUE] Dangling doc_link {link['id']}: "
                        f"source={link['source_doc_id']} -> "
                        f"target={link['target_doc_id']}"
                    )

            cooc = conn.execute(
                "SELECT dc.doc_id, dc.term FROM doc_cooccurrences dc "
                "LEFT JOIN documents d ON d.id = dc.doc_id "
                "WHERE d.id IS NULL OR (d.deleted = 1 AND d.vault_id = ?)",
                (vault_id,),
            ).fetchall()
            for row in cooc:
                lines.append(
                    f"  [ISSUE] Dangling doc_cooccurrence: "
                    f"doc_id={row['doc_id']} (term='{row['term']}')"
                )

        return lines

    def verify_vault(self, vault_id: str, repair: bool = False,
                     confirm: Optional[str] = None) -> str:
        """Verify all documents in a vault. Calls verify_document for each.

        Also reports dangling doc_links / doc_cooccurrences rows (references to
        missing or soft-deleted documents) -- a vault-level integrity check that
        verify_document cannot see because links/co-occurrences are stored at
        the vault/DB level, not under a single document.

        Returns a human-readable report string.
        """
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, name FROM documents WHERE vault_id = ? AND deleted = 0",
                (vault_id,)
            ).fetchall()

        report_lines: List[str] = []
        report_lines.append(f"Vault verification: {vault_id}")
        report_lines.append(f"  Documents: {len(rows)}")
        report_lines.append("")

        if not rows:
            report_lines.append("  No live documents in this vault.")
            report_lines.append("")

        for row in rows:
            doc_report = self.verify_document(
                row["id"], repair=repair, confirm=confirm
            )
            report_lines.append(doc_report)
            report_lines.append("-" * 40)

        # Dangling link / co-occurrence integrity (vault-scoped).
        report_lines.append("Link/co-occurrence integrity:")
        dangling = self._verify_link_integrity(vault_id)
        if dangling:
            report_lines.extend(dangling)
        else:
            report_lines.append("  [OK] No dangling links or co-occurrences.")
        report_lines.append("")

        return "\n".join(report_lines)

    def pre_upgrade_scan(self, vault_id: str) -> str:
        """Read-only pre-upgrade scan. Records .upgrade_scan.json.

        No code branches on the scan result. The scan is recorded for
        manual review before a LoreDocs version upgrade.
        """
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, name, file_extension, version_count "
                "FROM documents WHERE vault_id = ? AND deleted = 0",
                (vault_id,)
            ).fetchall()

        scan_entries: List[Dict[str, Any]] = []
        for row in rows:
            doc_id = row["id"]
            ext = row["file_extension"]
            version_count = row["version_count"]
            doc_dir = self.vaults_dir / vault_id / "docs" / doc_id
            history_dir = doc_dir / "history"

            divergence = None
            try:
                ctx = self._ctx_mgr.acquire(
                    doc_id, vault_id, ext, version_count, write=False,
                )
                try:
                    divergence = ctx.divergence
                    fs_max = ctx.fs_max
                    sidecar_max = ctx.sidecar_max
                    highwater = ctx.highwater
                finally:
                    self._ctx_mgr.release(ctx)
            except Exception:
                divergence = None
                fs_max = _fs_max_version(history_dir)
                sidecar_max = _sidecar_max_version(history_dir)
                highwater = _read_highwater(history_dir)

            # Check for stale journal.
            has_journal = (doc_dir / ".intent.json").is_file()

            # Check for orphans.
            orphans = []
            if doc_dir.is_dir():
                orphans = [
                    f.name for f in doc_dir.iterdir()
                    if "orphan-" in f.name
                ]

            scan_entries.append({
                "doc_id": doc_id,
                "name": row["name"],
                "version_count": version_count,
                "fs_max": fs_max,
                "sidecar_max": sidecar_max,
                "highwater": highwater,
                "divergence": divergence,
                "has_stale_journal": has_journal,
                "orphans": orphans,
            })

        scan_data = {
            "vault_id": vault_id,
            "scanned_at": self._now(),
            "documents": scan_entries,
        }

        # Write .upgrade_scan.json in the vault root.
        vault_root = self.vaults_dir / vault_id
        scan_path = vault_root / ".upgrade_scan.json"
        _safe_write_json(scan_path, scan_data, mode=0o600)

        report_lines: List[str] = []
        report_lines.append(f"Pre-upgrade scan for vault {vault_id}")
        report_lines.append(f"  Documents scanned: {len(scan_entries)}")
        report_lines.append(f"  Scan recorded at: {scan_path}")
        issues = 0
        for entry in scan_entries:
            if entry["divergence"] or entry["has_stale_journal"] or entry["orphans"]:
                issues += 1
                report_lines.append(
                    f"  [ATTENTION] doc {entry['doc_id']} ('{entry['name']}')"
                )
                if entry["divergence"]:
                    report_lines.append(
                        f"    divergence: {entry['divergence']['kind']}"
                    )
                if entry["has_stale_journal"]:
                    report_lines.append("    stale journal: yes")
                if entry["orphans"]:
                    report_lines.append(f"    orphans: {entry['orphans']}")
        if issues == 0:
            report_lines.append("  No issues found.")
        else:
            report_lines.append(f"  Total documents needing attention: {issues}")
        report_lines.append("")
        report_lines.append(
            "This scan is read-only. No code branches on its results."
        )

        return "\n".join(report_lines)

    # -------------------------------------------------------------------
    # Cross-vault operations
    # -------------------------------------------------------------------

    def copy_document(self, doc_id: str, target_vault_id: str) -> Optional[Dict[str, Any]]:
        """Copy a document to another vault. Returns new document metadata."""
        source_doc = self.get_document(doc_id)
        if not source_doc:
            return None

        target_vault = self.get_vault(target_vault_id)
        if not target_vault:
            return None

        # Read the raw file
        raw_path = self.get_document_raw_path(doc_id)
        if not raw_path or not raw_path.exists():
            return None

        content = raw_path.read_bytes()
        return self.add_document(
            target_vault_id,
            name=source_doc["name"],
            content=content,
            filename=source_doc["original_filename"],
            tags=source_doc["tags"],
            category=source_doc["category"],
            priority=source_doc["priority"],
            notes=source_doc["notes"],
        )

    def move_document(self, doc_id: str, target_vault_id: str) -> Optional[Dict[str, Any]]:
        """Move a document to another vault. Returns new document metadata.

        Preserves explicit and auto links by re-pointing them to the new document id.
        """
        new_doc = self.copy_document(doc_id, target_vault_id)
        if new_doc:
            new_doc_id = new_doc["id"]
            with self._db() as conn:
                conn.execute(
                    "UPDATE doc_links SET source_doc_id = ? WHERE source_doc_id = ?",
                    (new_doc_id, doc_id)
                )
                conn.execute(
                    "UPDATE doc_links SET target_doc_id = ? WHERE target_doc_id = ?",
                    (new_doc_id, doc_id)
                )
                # UPDATE OR IGNORE -- copy_document -> add_document may already
                # have created fresh auto:embedding / auto:cooccurrence links
                # between the new document and existing docs in the target vault.
                # Repointing the old doc's auto-links onto the same
                # (source_vault_id, source_doc_id, target_vault_id, target_doc_id,
                # label) key as one of those fresh rows would violate
                # idx_doc_links_unique_key (SH-104973 / SH-104974). OR IGNORE keeps
                # the freshly-generated link and leaves the stale repointed row at
                # its pre-move vault_id; that stale row is cross-vault and is
                # removed when either vault is deleted (delete_vault matches on
                # vault_id), so no dangling same-vault duplicate survives.
                conn.execute(
                    "UPDATE OR IGNORE doc_links SET source_vault_id = ? WHERE source_doc_id = ?",
                    (target_vault_id, new_doc_id)
                )
                conn.execute(
                    "UPDATE OR IGNORE doc_links SET target_vault_id = ? WHERE target_doc_id = ?",
                    (target_vault_id, new_doc_id)
                )
                conn.execute(
                    "INSERT OR IGNORE INTO doc_cooccurrences (term, doc_id, frequency) "
                    "SELECT term, ?, frequency FROM doc_cooccurrences WHERE doc_id = ?",
                    (new_doc_id, doc_id)
                )
            self.remove_document(doc_id)
        return new_doc

    # -------------------------------------------------------------------
    # Import / Export
    # -------------------------------------------------------------------

    def _stored_file_differs(self, vault_id: str, doc_id: str, ext: str,
                             stored_size: int, content: bytes) -> bool:
        """True when ``content`` (the on-disk file) differs from the stored
        current copy of ``doc_id``.

        SH-106650: size is compared first; equal sizes fall through to a
        SHA-256 comparison against ``current{ext}`` (the hash
        ``update_document`` already journals). A missing stored file counts
        as changed so a re-import can repair it.
        """
        if stored_size != len(content):
            return True
        current = self.vaults_dir / vault_id / "docs" / doc_id / f"current{ext}"
        if not current.is_file():
            return True
        try:
            return _hash_file(current) != hashlib.sha256(content).hexdigest()
        except OSError:
            return True

    def import_directory(self, vault_id: str, dir_path: Path,
                         tags: Optional[List[str]] = None,
                         category: str = "imported",
                         recursive: bool = True,
                         skip_config_files: bool = True) -> List[Dict[str, Any]]:
        """Bulk import all supported files from a directory into a vault.

        Returns the list of newly imported documents. For the full
        classification (unchanged / changed-on-disk / updated) use
        ``import_directory_detailed``; this wrapper exists so existing
        callers that only want the new documents keep working.
        """
        return self.import_directory_detailed(
            vault_id, dir_path, tags=tags, category=category,
            recursive=recursive, skip_config_files=skip_config_files,
        )["imported"]

    def import_directory_detailed(self, vault_id: str, dir_path: Path,
                                  tags: Optional[List[str]] = None,
                                  category: str = "imported",
                                  recursive: bool = True,
                                  skip_config_files: bool = True,
                                  update_changed: bool = False) -> Dict[str, Any]:
        """Bulk import all supported files from a directory into a vault.

        Preserves relative folder paths so same-named files from different
        folders are distinguishable (path stored in document notes).
        By default skips config files (.css, .js, .json).

        A file whose (filename, relative folder) key was imported before is
        compared byte-for-byte against the stored copy (SH-106650):
        identical files are counted under ``unchanged``; files that differ
        are listed under ``changed`` with their doc_id. With
        ``update_changed=True`` each changed file is pushed through
        ``update_document`` -- same doc_id, one more history version, no
        new document -- and listed under ``updated`` instead. The default
        leaves the vault untouched for changed files.

        Args:
            vault_id: Target vault ID
            dir_path: Directory to import from
            tags: Tags to apply to all imports
            category: Category for imported documents
            recursive: If True, recurse into subdirectories
            skip_config_files: If True, skip .css, .js, .json files
            update_changed: If True, refresh changed files in place

        Returns a dict with keys ``imported`` (list of new document dicts),
        ``unchanged`` (int), ``changed`` (list of ``{"doc_id", "name",
        "original_filename"}``), ``updated`` (list of updated document
        dicts), ``errors`` (list of ``{"doc_id", "original_filename",
        "error"}`` for in-place updates that failed) and ``warnings`` (list
        of ``{"doc_id", "original_filename", "warning"}`` for files that were
        stored but whose text extraction failed or produced no text,
        SH-106651).
        """
        import time

        imported: List[Dict[str, Any]] = []
        updated: List[Dict[str, Any]] = []
        changed: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        warnings: List[Dict[str, Any]] = []
        unchanged = 0
        summary: Dict[str, Any] = {
            "imported": imported, "unchanged": 0, "changed": changed,
            "updated": updated, "errors": errors, "warnings": warnings,
        }

        def _note_extraction_warning(doc: Dict[str, Any]) -> None:
            if doc.get("extraction_warning"):
                warnings.append({
                    "doc_id": doc["id"],
                    "original_filename": doc["original_filename"],
                    "warning": doc["extraction_warning"],
                })
        if not dir_path.is_dir():
            return summary

        start_time = time.perf_counter()
        # WG-32 D-27: idempotent re-import. A file is identified by its
        # original filename plus the stored relative path (notes), so the
        # same directory imported twice does not double the document count.
        # SH-106650: the map carries what the change check needs.
        existing: Dict[tuple, Dict[str, Any]] = {}
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, name, original_filename, notes, file_extension, "
                "file_size_bytes FROM documents "
                "WHERE vault_id = ? AND deleted = 0",
                (vault_id,),
            ).fetchall()
            for r in rows:
                existing[(r["original_filename"], r["notes"])] = {
                    "doc_id": r["id"],
                    "name": r["name"],
                    "ext": r["file_extension"],
                    "size": r["file_size_bytes"],
                }

        iterator = sorted(dir_path.rglob("*")) if recursive else sorted(dir_path.iterdir())
        for file_path in iterator:
            if file_path.is_symlink():
                continue
            if file_path.is_file() and not file_path.name.startswith("."):
                if skip_config_files and file_path.suffix.lower() in ('.css', '.js', '.json'):
                    continue
                if file_path.stat().st_size > MAX_FILE_SIZE:
                    continue
                try:
                    content = file_path.read_bytes()
                    doc_name = file_path.stem.replace("_", " ").replace("-", " ").title()
                    relative_path = str(file_path.relative_to(dir_path))
                    path_note = f"Path: {relative_path}"
                    dedup_key = (file_path.name, path_note)
                    prior = existing.get(dedup_key)
                    if prior is not None:
                        # Already imported in a prior run. Skip only if the
                        # bytes on disk still match the stored copy.
                        if not self._stored_file_differs(
                            vault_id, prior["doc_id"], prior["ext"],
                            prior["size"], content,
                        ):
                            unchanged += 1
                            continue
                        entry = {
                            "doc_id": prior["doc_id"],
                            "name": prior["name"],
                            "original_filename": file_path.name,
                        }
                        if not update_changed:
                            changed.append(entry)
                            continue
                        try:
                            refreshed = self.update_document(
                                prior["doc_id"], content=content,
                                filename=file_path.name,
                                note=f"vault_import_dir: refreshed from {relative_path}",
                            )
                        except Exception as exc:
                            errors.append({
                                "doc_id": prior["doc_id"],
                                "original_filename": file_path.name,
                                "error": str(exc),
                            })
                            continue
                        if refreshed:
                            updated.append(refreshed)
                            _note_extraction_warning(refreshed)
                        continue
                    doc_tags = list(tags) if tags else []
                    if file_path.suffix.lower() == ".md":
                        fm_tags = _extract_frontmatter_tags(content)
                        for t in fm_tags:
                            if t and t not in doc_tags:
                                doc_tags.append(t)
                    result = self.add_document(
                        vault_id, name=doc_name, content=content,
                        filename=file_path.name,
                        tags=doc_tags if doc_tags else None,
                        category=category,
                        notes=path_note,
                        defer_links=True
                    )
                    if result:
                        imported.append(result)
                        _note_extraction_warning(result)
                except Exception as exc:
                    # SH-106862 #4: a new-file add failure must surface in
                    # `errors`, not vanish. The changed-file path already
                    # records its failures; this branch did not.
                    errors.append({
                        "original_filename": file_path.name,
                        "error": str(exc),
                    })
                    continue

        # Batch the deferred index + auto-link work (SH-104967): one pass for
        # co-occurrence indexing and one for linking, instead of per-file
        # O(n^2) passes inside add_document.
        new_doc_ids = [r["id"] for r in imported if r and r.get("id")]
        self._bulk_index_and_link(new_doc_ids)

        end_time = time.perf_counter()
        elapsed = end_time - start_time
        avg_per_file = elapsed / len(imported) if imported else 0
        logger.debug(
            f"import_directory: {len(imported)} new, {unchanged} unchanged, "
            f"{len(changed)} changed, {len(updated)} updated in {elapsed:.2f}s "
            f"({avg_per_file:.3f}s/file)"
        )

        summary["unchanged"] = unchanged
        return summary

    def export_vault(self, vault_id: str, output_dir: Path,
                     include_history: bool = False) -> int:
        """Export all current documents from a vault to a directory.
        Returns number of files exported.

        When include_history=True (r6/SH-100432):
        - Export each document's history/ directory alongside current.
        - Include v{N}.meta.json sidecars.
        - Write an export_manifest.json with divergence info per document.
        """
        output_dir.mkdir(parents=True, exist_ok=True)
        count = 0

        # Collect divergence info for the export manifest.
        manifest_entries: List[Dict[str, Any]] = []

        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, original_filename, file_extension, version_count "
                "FROM documents WHERE vault_id = ? AND deleted = 0",
                (vault_id,)
            ).fetchall()

            real_output_dir = os.path.realpath(str(output_dir))
            for row in rows:
                doc_id = row["id"]
                ext = row["file_extension"]
                raw_path = self.vaults_dir / vault_id / "docs" / doc_id / f"current{ext}"
                if raw_path.exists():
                    # OPP-006: Sanitize original_filename to a plain basename before
                    # constructing the destination path, then confirm it stays inside
                    # output_dir (guards against stored traversal sequences).
                    safe_export_name = os.path.basename(row["original_filename"])
                    if not safe_export_name:
                        safe_export_name = f"{doc_id}{ext}"
                    dest = output_dir / safe_export_name
                    real_dest = os.path.realpath(str(dest))
                    if not real_dest.startswith(real_output_dir + os.sep):
                        continue  # skip malicious path -- log ID only, not content
                    # Avoid filename collisions. lexists() (not exists()) so a
                    # dangling symlink still counts as "taken" -- exists() is
                    # False for a dangling symlink, which would otherwise let
                    # the loop settle on it and copy2 write through it to
                    # wherever the symlink points (SH-105845).
                    counter = 1
                    while os.path.lexists(dest):
                        stem = Path(safe_export_name).stem
                        dest = output_dir / f"{stem}_{counter}{ext}"
                        counter += 1
                    shutil.copy2(raw_path, dest)
                    count += 1

                    if include_history:
                        # Export the history/ directory alongside current.
                        history_dir = self.vaults_dir / vault_id / "docs" / doc_id / "history"
                        if history_dir.is_dir():
                            # Create a per-doc history subdirectory.
                            stem = Path(safe_export_name).stem
                            doc_history_dest = output_dir / f"{stem}_history"
                            hist_counter = 1
                            while os.path.lexists(doc_history_dest):
                                doc_history_dest = output_dir / f"{stem}_history_{hist_counter}"
                                hist_counter += 1
                            doc_history_dest.mkdir(parents=True, exist_ok=True)

                            # Copy content files and sidecars.
                            for cf in _content_file_glob(history_dir):
                                shutil.copy2(cf, doc_history_dest / cf.name)
                            for sc in _sidecar_glob(history_dir):
                                shutil.copy2(sc, doc_history_dest / sc.name)

                            # Copy infrastructure files (.highwater).
                            hw_path = history_dir / ".highwater"
                            if hw_path.is_file():
                                shutil.copy2(hw_path, doc_history_dest / ".highwater")

                        # Collect divergence info for the manifest.
                        divergence = None
                        try:
                            ctx = self._ctx_mgr.acquire(
                                doc_id, vault_id, ext,
                                row["version_count"], write=False,
                            )
                            try:
                                divergence = ctx.divergence
                            finally:
                                self._ctx_mgr.release(ctx)
                        except Exception:
                            divergence = None

                        manifest_entries.append({
                            "doc_id": doc_id,
                            "original_filename": safe_export_name,
                            "version_count": row["version_count"],
                            "divergence": divergence,
                        })

        if include_history and manifest_entries:
            manifest_path = output_dir / "export_manifest.json"
            manifest = {
                "vault_id": vault_id,
                "exported_at": self._now(),
                "documents": manifest_entries,
            }
            _safe_write_json(manifest_path, manifest, mode=0o600)

        return count

    # -------------------------------------------------------------------
    # Document linking (Phase 2)
    # -------------------------------------------------------------------

    def link_doc(self, source_doc_id: str, target_doc_id: str,
                 label: str = "related") -> Optional[Dict[str, Any]]:
        """Create a link between two documents.

        Links are stored bidirectionally: one row per direction so queries
        work without UNION.  If the link already exists it is returned as-is.
        Returns the link record, or None if either document is not found.
        """
        with self._db() as conn:
            # Verify both documents exist and are not deleted
            src = conn.execute(
                "SELECT id, vault_id, name FROM documents WHERE id = ? AND deleted = 0",
                (source_doc_id,)
            ).fetchone()
            tgt = conn.execute(
                "SELECT id, vault_id, name FROM documents WHERE id = ? AND deleted = 0",
                (target_doc_id,)
            ).fetchone()
            if not src or not tgt:
                return None

            now = self._now()
            link_id = str(uuid.uuid4())
            reverse_id = str(uuid.uuid4())

            # Check if a link with THIS label already exists for the pair. A
            # row under a different label (e.g. auto:cooccurrence) must not
            # short-circuit an explicit link request -- the unique index
            # (idx_doc_links_unique_key) keys on label too, so an explicit
            # and an auto row coexist on the same pair.
            existing = conn.execute(
                "SELECT id FROM doc_links WHERE source_doc_id = ? AND target_doc_id = ? AND label = ?",
                (source_doc_id, target_doc_id, label)
            ).fetchone()
            if existing:
                return {
                    "id": existing["id"],
                    "source_doc_id": source_doc_id,
                    "source_doc_name": src["name"],
                    "target_doc_id": target_doc_id,
                    "target_doc_name": tgt["name"],
                    "label": label,
                    "already_existed": True,
                }

            conn.execute(
                """INSERT INTO doc_links (id, source_vault_id, source_doc_id,
                                          target_vault_id, target_doc_id, created_at, label)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (link_id, src["vault_id"], source_doc_id,
                 tgt["vault_id"], target_doc_id, now, label)
            )
            # Store reverse direction for symmetric lookup
            conn.execute(
                """INSERT INTO doc_links (id, source_vault_id, source_doc_id,
                                          target_vault_id, target_doc_id, created_at, label)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (reverse_id, tgt["vault_id"], target_doc_id,
                 src["vault_id"], source_doc_id, now, label)
            )

            return {
                "id": link_id,
                "source_doc_id": source_doc_id,
                "source_doc_name": src["name"],
                "target_doc_id": target_doc_id,
                "target_doc_name": tgt["name"],
                "label": label,
                "created_at": now,
                "already_existed": False,
            }

    def unlink_doc(self, source_doc_id: str, target_doc_id: str,
                   label: Optional[str] = None) -> int:
        """Remove links between two documents (both directions).

        label=None (default) removes every manually-created link on the pair
        but never an auto-generated one (label LIKE 'auto:%') -- a caller
        that didn't ask to remove the system-maintained relationship
        shouldn't lose it as a side effect. Pass an explicit label (e.g.
        'auto:cooccurrence') to target an auto link specifically.

        Returns the number of link rows deleted (0 if no matching link existed).
        """
        with self._db() as conn:
            if label is None:
                cursor = conn.execute(
                    """DELETE FROM doc_links
                       WHERE ((source_doc_id = ? AND target_doc_id = ?)
                           OR (source_doc_id = ? AND target_doc_id = ?))
                         AND label NOT LIKE 'auto:%'""",
                    (source_doc_id, target_doc_id, target_doc_id, source_doc_id)
                )
            else:
                cursor = conn.execute(
                    """DELETE FROM doc_links
                       WHERE ((source_doc_id = ? AND target_doc_id = ?)
                           OR (source_doc_id = ? AND target_doc_id = ?))
                         AND label = ?""",
                    (source_doc_id, target_doc_id, target_doc_id, source_doc_id, label)
                )
            return cursor.rowcount

    def archive_embedding_links(self) -> int:
        """Set archived_at on all auto:embedding links (Pro->Free downgrade).

        Defense-in-depth: find_related_docs already filters by archived_at IS NULL,
        but setting this flag at downgrade time makes the exclusion data-layer enforced
        and independent of per-call filter logic.
        """
        now = self._now()
        with self._db() as conn:
            cursor = conn.execute(
                "UPDATE doc_links SET archived_at = ? "
                "WHERE label = 'auto:embedding' AND archived_at IS NULL",
                (now,)
            )
            return cursor.rowcount

    def unarchive_embedding_links(self) -> int:
        """Clear archived_at on all auto:embedding links (Free->Pro re-upgrade)."""
        with self._db() as conn:
            cursor = conn.execute(
                "UPDATE doc_links SET archived_at = NULL "
                "WHERE label = 'auto:embedding' AND archived_at IS NOT NULL"
            )
            return cursor.rowcount

    def find_related_docs(self, doc_id: str) -> List[Dict[str, Any]]:
        """Return the strongest documents linked to or from the given document.

        Each result includes the related document's metadata and the link label.
        Embedding links (label='auto:embedding') are excluded for free-tier callers
        and deduplicated: if the same pair has both co-occurrence and embedding links,
        the co-occurrence entry wins.

        When a pair has both an explicit and an automatic link, BOTH are shown:
        the explicit entry (user label) first, then the auto entry. The explicit
        label is never hidden by the automatic one (SH-107296).

        Ordering (SH-107281):
        1. Explicit links (label not ``auto:%``) first, recency-ordered, never capped.
        2. Auto-linked targets, one entry per target, ordered by:
           - evidence tier (SH-107524): T1 both auto:cooccurrence and
             auto:embedding links, T2 co-occurrence only, T3 embedding only.
             Free tier never sees embedding links, so every target is T2;
           - IDF-weighted shared-term strength DESC;
           - target doc id ASC.
        3. ``_apply_family_cap`` (max 2 per name family) applied to the auto list.
        4. Explicit + auto truncated to ``FIND_RELATED_MAX_RESULTS``.

        Strength is the sum over terms shared by probe and target of
        ``_vault_idf(N, df(term))``, where ``N`` is the count of non-deleted
        documents in the probe's vault and ``df(term)`` is the number of those
        documents whose ``doc_cooccurrences`` include the term.  A tag present
        on most vault documents adds about 0; a tag on two documents adds the
        most.  Takes effect on upgrade with no relink: stored links are ranked
        by the new read order immediately.  Until a relink, link generation
        still used the old rule, so a document whose 20 stored links are all
        one family shows 2 auto results.  Run ``vault_rebuild_index`` or the
        ``loredocs-relink-autolinks`` console script to regenerate links
        under the new selection.
        """
        is_pro = get_tier(self.root) == TIER_PRO
        with self._db() as conn:
            # 1. Explicit links first, recency-ordered, never capped.
            explicit_rows = conn.execute(
                """SELECT d.id, d.vault_id, d.name, d.category, d.tags, d.notes,
                          d.updated_at, dl.label, v.name as vault_name
                   FROM doc_links dl
                   JOIN documents d ON dl.target_doc_id = d.id
                   JOIN vaults v ON d.vault_id = v.id
                   WHERE dl.source_doc_id = ?
                     AND d.deleted = 0
                     AND dl.archived_at IS NULL
                     AND dl.label NOT LIKE 'auto:%'
                   ORDER BY dl.created_at DESC""",
                (doc_id,)
            ).fetchall()

            explicit: List[Dict[str, Any]] = []
            for row in explicit_rows:
                item = dict(row)
                item["tags"] = json.loads(item.get("tags") or "[]")
                item["cooc_strength"] = 0
                explicit.append(item)

            # 2. Auto-linked targets, one entry per target.
            auto_rows = conn.execute(
                """SELECT d.id, d.vault_id, d.name, d.category, d.tags, d.notes,
                          d.updated_at, dl.label, v.name as vault_name
                   FROM doc_links dl
                   JOIN documents d ON dl.target_doc_id = d.id
                   JOIN vaults v ON d.vault_id = v.id
                   WHERE dl.source_doc_id = ?
                     AND d.deleted = 0
                     AND dl.archived_at IS NULL
                     AND dl.label LIKE 'auto:%'
                   ORDER BY dl.created_at DESC""",
                (doc_id,)
            ).fetchall()

            # Filter embedding for non-Pro; dedup (cooccurrence wins).
            seen: Dict[str, dict] = {}
            for row in auto_rows:
                item = dict(row)
                item["tags"] = json.loads(item.get("tags") or "[]")
                label = item.get("label", "")
                target_id = item["id"]

                if label == "auto:embedding" and not is_pro:
                    continue

                if target_id in seen:
                    existing_label = seen[target_id].get("label", "")
                    if existing_label == "auto:cooccurrence" and label == "auto:embedding":
                        continue
                    if label == "auto:cooccurrence":
                        seen[target_id] = item
                else:
                    seen[target_id] = item

            auto_targets = list(seen.values())
            if not auto_targets:
                return explicit[:FIND_RELATED_MAX_RESULTS]

            target_ids = [item["id"] for item in auto_targets]

            # has_embedding: 1 if a non-archived auto:embedding link exists and Pro.
            if is_pro:
                ph_targets = ",".join("?" * len(target_ids))
                emb_rows = conn.execute(
                    f"""SELECT DISTINCT target_doc_id FROM doc_links
                        WHERE source_doc_id = ?
                          AND label = 'auto:embedding'
                          AND archived_at IS NULL
                          AND target_doc_id IN ({ph_targets})""",
                    [doc_id] + target_ids
                ).fetchall()
                emb_ids = {r[0] for r in emb_rows}
            else:
                emb_ids = set()

            # IDF-weighted strength computation.
            probe_row = conn.execute(
                "SELECT vault_id FROM documents WHERE id = ? AND deleted = 0",
                (doc_id,)
            ).fetchone()
            if not probe_row:
                return explicit[:FIND_RELATED_MAX_RESULTS]
            probe_vault = probe_row[0]

            N = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE vault_id = ? AND deleted = 0",
                (probe_vault,)
            ).fetchone()[0]

            probe_terms = [r[0] for r in conn.execute(
                "SELECT term FROM doc_cooccurrences WHERE doc_id = ?",
                (doc_id,)
            ).fetchall()]

            if probe_terms:
                # df per term (chunked in 500s).
                df_map: Dict[str, int] = {}
                for i in range(0, len(probe_terms), 500):
                    chunk = probe_terms[i:i + 500]
                    ph = ",".join("?" * len(chunk))
                    rows = conn.execute(
                        f"""SELECT dc.term, COUNT(DISTINCT dc.doc_id)
                            FROM doc_cooccurrences dc
                            JOIN documents d ON d.id = dc.doc_id
                            WHERE d.vault_id = ? AND d.deleted = 0
                              AND dc.term IN ({ph})
                            GROUP BY dc.term""",
                        [probe_vault] + chunk
                    ).fetchall()
                    for r in rows:
                        df_map[r[0]] = r[1]

                # (target_doc_id, term) for linked targets sharing probe terms.
                ph_targets = ",".join("?" * len(target_ids))
                shared_terms: Dict[str, list] = {}
                for i in range(0, len(probe_terms), 500):
                    chunk = probe_terms[i:i + 500]
                    ph = ",".join("?" * len(chunk))
                    rows = conn.execute(
                        f"""SELECT dc2.doc_id, dc2.term
                            FROM doc_cooccurrences dc1
                            JOIN doc_cooccurrences dc2 ON dc1.term = dc2.term
                            WHERE dc1.doc_id = ? AND dc2.doc_id != ?
                              AND dc2.doc_id IN ({ph_targets})
                              AND dc2.term IN ({ph})""",
                        [doc_id, doc_id] + target_ids + chunk
                    ).fetchall()
                    for r in rows:
                        shared_terms.setdefault(r[0], []).append(r[1])

                for item in auto_targets:
                    tid = item["id"]
                    terms = shared_terms.get(tid, [])
                    strength = 0.0
                    for term in terms:
                        strength += _vault_idf(N, df_map.get(term, 0))
                    item["cooc_strength"] = strength
            else:
                for item in auto_targets:
                    item["cooc_strength"] = 0.0

            # Evidence tier (internal, removed before return). SH-107524:
            # T1 = both auto:cooccurrence and auto:embedding links,
            # T2 = co-occurrence only, T3 = embedding only. The embedding-only
            # tier ranked 5% precise in WG-32 D-10, so it sorts last.
            cooc_ids = {
                r["id"] for r in auto_rows
                if r["label"] == "auto:cooccurrence"
            }
            for item in auto_targets:
                has_emb = item["id"] in emb_ids
                has_cooc = item["id"] in cooc_ids
                if has_emb and has_cooc:
                    item["_tier"] = 1
                elif has_emb:
                    item["_tier"] = 3
                else:
                    item["_tier"] = 2

            # Order: evidence tier ASC (T1 first), strength DESC, target doc id.
            auto_targets.sort(
                key=lambda x: (x["_tier"], -x["cooc_strength"], x["id"])
            )

            # 3. Family cap over the ordered auto list.
            auto_capped = _apply_family_cap(
                auto_targets, lambda x: x.get("name", "")
            )

            # Remove internal sort key before returning.
            for item in auto_capped:
                item.pop("_tier", None)

            # 4. Explicit + auto truncated.
            result = explicit + auto_capped
            return result[:FIND_RELATED_MAX_RESULTS]

    # -------------------------------------------------------------------
    # Vault manifest export (Phase 2)
    # -------------------------------------------------------------------

    def get_vault_manifest(self, vault_id: str) -> Optional[Dict[str, Any]]:
        """Return a JSON-serializable manifest of the vault.

        Includes vault metadata, all document metadata (not file contents),
        tag index, and document count by category.  Useful for quick overviews
        and for generating marketplace showcase exports.
        """
        with self._db() as conn:
            vault = conn.execute(
                "SELECT * FROM vaults WHERE id = ? AND archived = 0",
                (vault_id,)
            ).fetchone()
            if not vault:
                return None

            vault_dict = dict(vault)
            vault_dict["tags"] = json.loads(vault_dict.get("tags") or "[]")
            vault_dict["linked_projects"] = _parse_json_list_tolerant(vault_dict.get("linked_projects"))

            docs = conn.execute(
                """SELECT id, name, original_filename, category, priority, tags,
                          notes, created_at, updated_at, file_size_bytes, version_count
                   FROM documents
                   WHERE vault_id = ? AND deleted = 0
                   ORDER BY updated_at DESC""",
                (vault_id,)
            ).fetchall()

            doc_list = []
            tag_counts: Dict[str, int] = {}
            category_counts: Dict[str, int] = {}

            for doc in docs:
                d = dict(doc)
                d["tags"] = json.loads(d.get("tags") or "[]")
                for t in d["tags"]:
                    tag_counts[t] = tag_counts.get(t, 0) + 1
                category_counts[d["category"]] = category_counts.get(d["category"], 0) + 1
                doc_list.append(d)

            # Link count (stored bidirectionally so divide by 2)
            link_row = conn.execute(
                "SELECT COUNT(*) as cnt FROM doc_links WHERE source_vault_id = ?",
                (vault_id,)
            ).fetchone()
            link_count = (link_row["cnt"] // 2) if link_row else 0

            return {
                "vault": vault_dict,
                "document_count": len(doc_list),
                "link_count": link_count,
                "category_counts": category_counts,
                "tag_counts": tag_counts,
                "documents": doc_list,
                "generated_at": self._now(),
            }

    # -------------------------------------------------------------------
    # Cross-product linking (Phase 2b, SH-10727)
    # -------------------------------------------------------------------

    def _write_cross_product_link(
        self,
        conn: sqlite3.Connection,
        source_product: str,
        source_id: str,
        target_product: str,
        target_id: str,
        similarity_score: Optional[float],
        embedding_model: str,
        embedding_dim: int,
        link_type: str = "auto",
        tier_required: str = "pro",
    ) -> str:
        """Write a single cross-product link. All cross-product writes go through here.

        Design note: link direction varies by link_type:
        - Manual links (link_session_to_doc): session as source, doc as target
        - Auto links (cross_link_doc): doc as source, session as target

        This asymmetry is intentional. The read side (get_cross_product_links) is
        deliberately bidirectional (UNION ALL) to compensate, so both products can
        query links regardless of write direction.

        Manual links are always free-tier accessible (tier_required='free').
        If a manual link is requested and an auto link already exists for this pair,
        the auto link is upgraded to manual. The pair is matched in EITHER
        direction (SH-106805): a loredocs->loreconvo auto row satisfies a
        loreconvo->loredocs manual request and is upgraded in place, so one
        pair never holds two rows.

        Returns:
            str: "created" (new row inserted), "upgraded_from_auto" (auto upgraded to manual),
                 "already_manual" (already exists as manual), "noop_auto" (auto link, no change)
        """
        if link_type == "manual":
            tier_required = "free"

        pair_params = (source_product, source_id, target_product, target_id) * 2
        row = conn.execute(
            f"""SELECT id, link_type FROM cross_product_links
                WHERE {_CROSS_LINK_PAIR_WHERE_SQL}""",
            pair_params,
        ).fetchone()

        if row:
            existing_link_type = row["link_type"]
            if link_type == "manual" and existing_link_type == "auto":
                conn.execute(
                    """UPDATE cross_product_links
                       SET link_type = ?, tier_required = ?,
                           similarity_score = ?, embedding_model = ?,
                           embedding_dim = ?
                       WHERE id = ?""",
                    (link_type, tier_required, similarity_score, embedding_model,
                     embedding_dim, row["id"]),
                )
                return "upgraded_from_auto"
            elif link_type == "manual" and existing_link_type == "manual":
                return "already_manual"
            else:
                return "noop_auto"
        else:
            conn.execute(
                """INSERT INTO cross_product_links
                   (source_product, source_id, target_product, target_id,
                    similarity_score, embedding_model, embedding_dim,
                    link_type, tier_required)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (source_product, source_id, target_product, target_id,
                 similarity_score, embedding_model, embedding_dim,
                 link_type, tier_required),
            )
            return "created"

    def get_cross_product_links(
        self,
        source_product: str,
        source_id: str,
        current_embedding_model: str,
        limit: int = 5,
        is_pro: bool = False,
    ) -> Dict[str, Any]:
        """Return cross-product links for a source entity (bidirectional).

        Searches for links where the entity is the source OR target, supporting
        round-trip queries for vault_get_session_links and vault_get_linked_sessions.

        Filters stale-model links (marks them is_stale=True, still returned so
        callers can surface an upgrade message). Manual links bypass model check.

        Returns a dict with:
          schema_version, cross_product_available, tier_gate, links
        """
        if not is_pro:
            return {
                "schema_version": CROSS_LINK_SCHEMA_VERSION,
                "cross_product_available": True,
                "tier_gate": "pro_required",
                "message": "Cross-product linking requires Pro tier.",
                "links": [],
            }
        with self._db() as conn:
            rows = conn.execute(
                """SELECT
                     target_product, target_id, similarity_score,
                     embedding_model, embedding_dim, link_type, created_at
                   FROM (
                     SELECT target_product, target_id, similarity_score,
                            embedding_model, embedding_dim, link_type, created_at
                     FROM cross_product_links
                     WHERE source_product = ? AND source_id = ?
                     UNION ALL
                     SELECT source_product AS target_product, source_id AS target_id,
                            similarity_score, embedding_model, embedding_dim, link_type, created_at
                     FROM cross_product_links
                     WHERE target_product = ? AND target_id = ?
                   ) AS combined
                   ORDER BY
                     CASE link_type WHEN 'manual' THEN 0 ELSE 1 END,
                     CASE WHEN embedding_model = ? THEN 0 ELSE 1 END,
                     similarity_score DESC
                   LIMIT ?""",
                (source_product, source_id, source_product, source_id, current_embedding_model, limit),
            ).fetchall()

        # WG-32 D-31 (AC1): filter dead LoreConvo session links on read.
        # If the LoreConvo DB can be discovered, omit loreconvo endpoints whose
        # session id is absent from the sessions table (one batched lookup).
        # If the LoreConvo DB cannot be discovered, return links unfiltered.
        lc_session_ids = {row[1] for row in rows if row[0] == "loreconvo"}
        if lc_session_ids:
            try:
                lc_db = discover_product_db("loreconvo")
            except DiscoveryError:
                lc_db = None
            if lc_db is not None:
                try:
                    import sqlite3 as _sqlite3
                    lc_conn = _sqlite3.connect(
                        _readonly_sqlite_uri(lc_db), uri=True
                    )
                    placeholders = ",".join("?" * len(lc_session_ids))
                    existing = lc_conn.execute(
                        f"SELECT id FROM sessions WHERE id IN ({placeholders})",
                        tuple(lc_session_ids),
                    ).fetchall()
                    live_ids = {r[0] for r in existing}
                    lc_conn.close()
                    rows = [
                        r for r in rows
                        if r[0] != "loreconvo" or r[1] in live_ids
                    ]
                except Exception:
                    pass  # return unfiltered on any error

        seen: set = set()
        links = []
        for row in rows:
            target_product = row[0]
            target_id = row[1]

            link_key = (target_product, target_id)
            if link_key in seen:
                continue
            seen.add(link_key)

            is_stale = (row[5] != "manual" and
                        row[3] != current_embedding_model)
            entry: Dict[str, Any] = {
                "target_product": target_product,
                "target_id": target_id,
                "similarity_score": row[2],
                "link_type": row[5],
                "created_at": row[6],
                "is_stale": is_stale,
            }
            if is_stale:
                entry["upgrade_message"] = (
                    "This link was created with a different embedding model. "
                    "Re-index both products to refresh cross-product links."
                )
            links.append(entry)

        return {
            "schema_version": CROSS_LINK_SCHEMA_VERSION,
            "cross_product_available": True,
            "tier_gate": "satisfied",
            "links": links,
        }

    def link_session_to_doc(
        self,
        session_id: str,
        doc_id: str,
        vault_id: str,
        link_type: str = "manual",
        similarity_score: Optional[float] = None,
        is_pro: bool = False,
    ) -> Dict[str, Any]:
        """Write a manual cross-product link from a LoreConvo session to a LoreDocs doc.

        Checks vault opt-out, session existence, and doc fan-out cap. Manual links use
        embedding_model='manual', dim=0, tier_required='free' (free-tier accessible).
        """
        if not is_pro and link_type == "manual":
            # Manual links allowed for all tiers per architecture decision
            pass

        with self._db() as conn:
            vault_row = conn.execute(
                "SELECT cross_link_opt_out FROM vaults WHERE id = ?", (vault_id,)
            ).fetchone()
            if not vault_row:
                return {"ok": False, "reason": "vault not found"}
            if vault_row["cross_link_opt_out"]:
                return {"ok": False, "reason": "vault has cross-linking disabled"}

            doc_row = conn.execute(
                "SELECT 1 FROM documents WHERE id = ? AND deleted = 0", (doc_id,)
            ).fetchone()
            if not doc_row:
                return {"ok": False, "reason": "document not found"}

            # Check session exists in loreconvo (SH-104537: prevent dangling links from manual vault_link_session)
            try:
                lc_db = discover_product_db("loreconvo")
            except DiscoveryError:
                lc_db = None

            if lc_db:
                import sqlite3 as _sqlite3
                try:
                    lc_conn = _sqlite3.connect(_readonly_sqlite_uri(lc_db), uri=True, timeout=2.0)
                    lc_conn.row_factory = _sqlite3.Row
                    session_exists = lc_conn.execute(
                        "SELECT 1 FROM sessions WHERE id = ?", (session_id,)
                    ).fetchone()
                    lc_conn.close()
                    if not session_exists:
                        return {"ok": False, "reason": "session not found"}
                except Exception:
                    # If we can't check loreconvo, let the link through (graceful degrade)
                    pass

            # Check if a row already exists for this (session, doc) pair in
            # either direction (SH-106805: a loredocs->loreconvo auto row is
            # upgraded, not duplicated).
            # SH-106221: UPDATEs should skip the cap check; only INSERTs are subject to the cap
            existing_row = conn.execute(
                f"SELECT 1 FROM cross_product_links WHERE {_CROSS_LINK_PAIR_WHERE_SQL}",
                ("loreconvo", session_id, "loredocs", doc_id) * 2,
            ).fetchone()

            # Check fan-out cap per doc only for new rows (SH-104537: prevent unbounded growth, max 11,739 in WG-32)
            if existing_row is None:
                link_count = count_doc_links_either_direction(conn, doc_id)
                if link_count >= _CROSS_LINK_CAP_PER_DOC:
                    return {
                        "ok": False,
                        "reason": f"document has reached maximum allowed cross-product links ({_CROSS_LINK_CAP_PER_DOC})"
                    }

            link_status = self._write_cross_product_link(
                conn,
                source_product="loreconvo",
                source_id=session_id,
                target_product="loredocs",
                target_id=doc_id,
                similarity_score=similarity_score,
                embedding_model="manual",
                embedding_dim=0,
                link_type="manual",
                tier_required="free",
            )

        return {
            "ok": True,
            "session_id": session_id,
            "doc_id": doc_id,
            "link_status": link_status
        }

    def cross_link_doc(self, doc_id: str, vault_id: str) -> int:
        """Trigger save-time cross-product linking for a LoreDocs document.

        Queries the LoreConvo sessions.lance index for semantically similar sessions,
        writes up to _CROSS_LINK_CAP links. Pro-only, best-effort (never fails a save).

        Returns count of links written (0 if product unavailable, not Pro, etc).
        Updates documents.last_cross_linked_at.
        """
        import logging as _logging
        log = _logging.getLogger(__name__)

        if get_tier(self.root) != TIER_PRO:
            return 0

        # Check debounce
        now_str = self._now()
        with self._db() as conn:
            row = conn.execute(
                "SELECT last_cross_linked_at FROM documents WHERE id = ?", (doc_id,)
            ).fetchone()
        if row and row["last_cross_linked_at"]:
            try:
                from datetime import datetime as _dt, timezone as _tz
                last = _dt.fromisoformat(row["last_cross_linked_at"].replace("Z", "+00:00"))
                now_dt = _dt.now(_tz.utc)
                if (now_dt - last).total_seconds() < _CROSS_LINK_DEBOUNCE_SECS:
                    return 0
            except Exception:
                pass

        # Discover LoreConvo sessions.lance
        try:
            lc_db = discover_product_db("loreconvo")
        except DiscoveryError:
            return 0
        if lc_db is None:
            return 0

        # Find LoreConvo sessions.lance directory
        lc_lance_dir = lc_db.parent / "sessions.lance"
        if not lc_lance_dir.exists():
            return 0

        # Get the document's text for embedding
        with self._db() as conn:
            vault_row = conn.execute(
                "SELECT cross_link_opt_out FROM vaults WHERE id = ?", (vault_id,)
            ).fetchone()
            if not vault_row or vault_row["cross_link_opt_out"]:
                return 0
            doc_row = conn.execute(
                "SELECT name FROM documents WHERE id = ? AND deleted = 0", (doc_id,)
            ).fetchone()
        if not doc_row:
            return 0

        extracted_path = self.vaults_dir / vault_id / "docs" / doc_id / "extracted.txt"
        doc_text = doc_row["name"]
        if extracted_path.exists():
            try:
                doc_text = extracted_path.read_text(encoding="utf-8", errors="replace")[:2000]
            except Exception:
                pass

        try:
            import lancedb as _lancedb

            # Same BGE-small model as before, ONNX-quantized. Vectors differ
            # slightly from the old torch fp32 output, which is why the 0.1.16
            # CHANGELOG recommends a one-time vault_rebuild_index. Cached
            # singleton (SH-104967) so a bulk import loads it once, not per file.
            model = _get_cross_link_embedder()
            q_vec = next(iter(model.embed([doc_text]))).tolist()

            lc_lance_db = _lancedb.connect(str(lc_lance_dir))
            table = lc_lance_db.open_table("sessions")
            raw = table.search(
                q_vec, vector_column_name="vector", query_type="vector"
            ).limit(50).to_list()

            # Deduplicate to best distance per session_id
            best: Dict[str, float] = {}
            for r in raw:
                sid = r.get("session_id")
                dist = r.get("_distance", 999.0)
                if not sid:
                    continue
                if dist > _CROSS_LINK_L2_THRESHOLD:
                    continue
                if sid not in best or dist < best[sid]:
                    best[sid] = dist

            # Check LoreConvo DB for session opt-out
            import sqlite3 as _sqlite3
            lc_conn = _sqlite3.connect(_readonly_sqlite_uri(lc_db), uri=True)
            lc_conn.row_factory = _sqlite3.Row
            written = 0
            with self._db() as conn:
                # Prune stale auto-links for this doc (model changed since last run).
                # Manual links are unaffected. INSERT OR IGNORE below then writes
                # fresh links, so model-upgraded content self-heals on next save.
                conn.execute(
                    """DELETE FROM cross_product_links
                       WHERE source_product = 'loredocs' AND source_id = ?
                         AND link_type = 'auto'
                         AND embedding_model != ?""",
                    (doc_id, _CROSS_LINK_EMBEDDING_MODEL),
                )
                # WG-32 D-31 (AC4): lifetime cap -- never grow a doc's auto
                # session links past _LIFETIME_AUTO_LINK_CAP (500). When at
                # cap, replace the lowest-similarity existing auto link only
                # if the new one scores higher. Manual links are never
                # counted or removed. Counted on the document endpoint in
                # both directions (SH-106620).
                current_auto_count = count_doc_auto_links(conn, doc_id)
                existing_auto_rows = []
                if current_auto_count >= _LIFETIME_AUTO_LINK_CAP:
                    existing_auto_rows = doc_auto_links_lowest_first(conn, doc_id)
                for sid, dist in sorted(best.items(), key=lambda x: x[1])[:_CROSS_LINK_CAP]:
                    if written >= _CROSS_LINK_CAP:
                        break
                    row = lc_conn.execute(
                        "SELECT cross_link_opt_out FROM sessions WHERE id = ?", (sid,)
                    ).fetchone()
                    if row is None:
                        # WG-32 D-31: the LoreConvo sessions.lance vector index
                        # is not pruned when a session row is deleted/expired,
                        # so a stale embedding can still surface here. Writing
                        # a link anyway produces a permanently dangling
                        # cross_product_links endpoint -- skip instead.
                        continue
                    # cross_link_opt_out may not exist on older schemas -- treat as 0
                    if row[0]:
                        continue
                    new_score = round(max(0.0, 1.0 - dist), 4)
                    if current_auto_count < _LIFETIME_AUTO_LINK_CAP:
                        # Room to add without exceeding the lifetime cap
                        self._write_cross_product_link(
                            conn,
                            source_product="loredocs",
                            source_id=doc_id,
                            target_product="loreconvo",
                            target_id=sid,
                            similarity_score=new_score,
                            embedding_model=_CROSS_LINK_EMBEDDING_MODEL,
                            embedding_dim=_CROSS_LINK_EMBEDDING_DIM,
                            link_type="auto",
                            tier_required="pro",
                        )
                        written += 1
                        current_auto_count += 1
                    elif existing_auto_rows and new_score > existing_auto_rows[0]["similarity_score"]:
                        # SH-106637: if this doc<->session pair already has a
                        # row (either direction, SH-106805) the insert below is
                        # a no-op, so evicting the lowest row first would
                        # silently shrink the link set.
                        if conn.execute(
                            f"""SELECT 1 FROM cross_product_links
                                WHERE {_CROSS_LINK_PAIR_WHERE_SQL}""",
                            ("loredocs", doc_id, "loreconvo", sid) * 2,
                        ).fetchone():
                            continue
                        # At cap: replace the lowest-similarity existing auto
                        # link only if the new one scores higher
                        conn.execute(
                            "DELETE FROM cross_product_links WHERE id = ?",
                            (existing_auto_rows[0]["id"],),
                        )
                        self._write_cross_product_link(
                            conn,
                            source_product="loredocs",
                            source_id=doc_id,
                            target_product="loreconvo",
                            target_id=sid,
                            similarity_score=new_score,
                            embedding_model=_CROSS_LINK_EMBEDDING_MODEL,
                            embedding_dim=_CROSS_LINK_EMBEDDING_DIM,
                            link_type="auto",
                            tier_required="pro",
                        )
                        written += 1
                        existing_auto_rows = existing_auto_rows[1:]
                conn.execute(
                    "UPDATE documents SET last_cross_linked_at = ? WHERE id = ?",
                    (now_str, doc_id),
                )
            lc_conn.close()
            log.debug("cross_link_doc: wrote %d cross-product links for doc %s", written, doc_id)
            return written
        except Exception as exc:
            log.warning("cross_link_doc: unavailable (%s)", type(exc).__name__)
            return 0

    def _backup_db(self):
        """Take a timestamped, WAL-consistent backup of loredocs.db.

        Uses the SQLite online backup API so the copy includes all
        WAL-journaled pages -- a plain shutil.copy2 of the main file
        skips the -wal sidecar and loses recent writes (SH-105859).

        Returns the backup file path on success.
        Raises RuntimeError on failure so callers can abort the delete
        instead of proceeding without a valid backup (SH-105859).
        """
        from datetime import datetime as _dt, timezone as _tz
        ts = _dt.now(_tz.utc).strftime("%Y%m%dT%H%M%S")
        dest = self.db_path.parent / f"loredocs.db.backup-{ts}"
        src = sqlite3.connect(str(self.db_path))
        try:
            dst = sqlite3.connect(str(dest))
            try:
                src.backup(dst)
            finally:
                dst.close()
        except Exception as exc:
            # Clean up a partial backup file so the next attempt does
            # not collide or look like a valid backup.
            try:
                dest.unlink(missing_ok=True)
            except Exception:
                pass
            raise RuntimeError(f"backup failed: {exc}") from exc
        finally:
            src.close()
        # SH-106862 #3: sqlite3.connect creates the backup with the process
        # umask (typically 0644). The live DB is 0600; keep the backup (which
        # holds the same contents) equally private.
        dest.chmod(0o600)
        return dest

    def _check_loreconvo_for_maintenance(self):
        """Discover and validate the LoreConvo DB for maintenance operations.

        Returns (lc_db_path, all_session_ids) on success, or (None, None)
        with an error message if the DB cannot be discovered or its sessions
        table is empty.  Raises DiscoveryError if the env-var override is
        misconfigured (surfaced to the caller).
        """
        try:
            lc_db = discover_product_db("loreconvo")
        except DiscoveryError:
            raise
        if lc_db is None:
            return None, "LoreConvo database not found -- cannot verify session existence"
        import sqlite3 as _sqlite3
        lc_conn = _sqlite3.connect(_readonly_sqlite_uri(lc_db), uri=True)
        try:
            count = lc_conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        except Exception as exc:
            lc_conn.close()
            return None, f"Cannot read LoreConvo sessions table: {exc}"
        if count == 0:
            lc_conn.close()
            return None, (
                "LoreConvo sessions table is empty -- refusing to proceed "
                "(a wrong path would make every link look dangling)"
            )
        all_ids = {r[0] for r in lc_conn.execute("SELECT id FROM sessions").fetchall()}
        lc_conn.close()
        return lc_db, all_ids

    def prune_dangling_auto_links(self, execute=False, confirm_path=None, force_high_ratio=False):
        """Find and optionally delete dangling auto cross-product links.

        A dangling link is one where the LoreConvo session (source or target)
        no longer exists.  Only link_type='auto' rows are deleted; manual
        links are never touched.

        Args:
            execute -- if True, delete dangling links; if False, dry-run
            confirm_path -- path to LoreConvo DB to confirm identity (required for execute if ratio > 50%)
            force_high_ratio -- if True, bypass the confirm_path check for high-ratio dangling links

        Returns a dict with keys:
            ok          -- bool
            total_auto  -- total auto links in the table
            dangling_auto    -- dangling auto links found
            dangling_manual  -- dangling manual links (left alone)
            over_cap_docs    -- docs with > _LIFETIME_AUTO_LINK_CAP auto links
            deleted          -- rows deleted (0 if dry run)
            error            -- str if ok is False
            loreconvo_db_path    -- path to discovered LoreConvo database
            loreconvo_session_count -- count of sessions in LoreConvo DB
            ratio        -- dangling_auto / total_auto (0.0 to 1.0)
        """
        try:
            lc_db, all_session_ids = self._check_loreconvo_for_maintenance()
        except DiscoveryError as exc:
            return {"ok": False, "error": str(exc)}
        if lc_db is None:
            return {"ok": False, "error": all_session_ids}

        backup_path = None

        with self._db() as conn:
            total_auto = conn.execute(
                "SELECT COUNT(*) FROM cross_product_links WHERE link_type = 'auto'"
            ).fetchone()[0]

            rows = conn.execute(
                """SELECT source_product, source_id, target_product, target_id, link_type
                   FROM cross_product_links
                   WHERE source_product = 'loreconvo' OR target_product = 'loreconvo'"""
            ).fetchall()

            dangling_auto_ids = []
            dangling_manual = 0
            for r in rows:
                session_id = r["source_id"] if r["source_product"] == "loreconvo" else r["target_id"]
                if session_id not in all_session_ids:
                    if r["link_type"] == "auto":
                        dangling_auto_ids.append(session_id)
                    else:
                        dangling_manual += 1

            over_cap_docs = len(overcap_docs(conn, _LIFETIME_AUTO_LINK_CAP))

            dangling_count = len(dangling_auto_ids)
            lc_session_count = len(all_session_ids)
            ratio = (dangling_count / total_auto) if total_auto > 0 else 0

            # Dry-run always returns counts (never refuses on ratio alone)
            if not execute:
                return {
                    "ok": True,
                    "total_auto": total_auto,
                    "dangling_auto": dangling_count,
                    "dangling_manual": dangling_manual,
                    "over_cap_docs": over_cap_docs,
                    "deleted": 0,
                    "backup_path": None,
                    "loreconvo_db_path": lc_db,
                    "loreconvo_session_count": lc_session_count,
                    "ratio": ratio,
                }

            # Execute mode: enforce identity confirmation above 50% ratio
            if ratio > 0.5:
                # Normalize paths before comparison (confirm_path comes as str, lc_db is Path)
                normalized_confirm = Path(confirm_path).resolve() if confirm_path else None
                normalized_lc_db = lc_db.resolve()
                if not (normalized_confirm == normalized_lc_db or force_high_ratio):
                    return {
                        "ok": False,
                        "error": f"High ratio of dangling auto links ({ratio:.0%}) detected. To proceed, pass confirm_path='{lc_db}' or force_high_ratio=True",
                        "total_auto": total_auto,
                        "dangling_auto": dangling_count,
                        "dangling_manual": dangling_manual,
                        "over_cap_docs": over_cap_docs,
                        "deleted": 0,
                        "backup_path": None,
                        "loreconvo_db_path": lc_db,
                        "loreconvo_session_count": lc_session_count,
                        "ratio": ratio,
                    }

            try:
                backup_path = self._backup_db()
            except RuntimeError as exc:
                return {"ok": False, "error": str(exc)}

            deleted = 0
            if execute and dangling_auto_ids:
                for i in range(0, len(dangling_auto_ids), 500):
                    batch = dangling_auto_ids[i:i + 500]
                    placeholders = ",".join("?" * len(batch))
                    conn.execute(
                        f"""DELETE FROM cross_product_links
                           WHERE link_type = 'auto'
                             AND (
                               (source_product = 'loreconvo' AND source_id IN ({placeholders}))
                               OR
                               (target_product = 'loreconvo' AND target_id IN ({placeholders}))
                             )""",
                        batch + batch,
                    )
                deleted = conn.execute(
                    "SELECT COUNT(*) FROM cross_product_links WHERE link_type = 'auto'"
                ).fetchone()[0]
                deleted = total_auto - deleted

            return {
                "ok": True,
                "total_auto": total_auto,
                "dangling_auto": len(dangling_auto_ids),
                "dangling_manual": dangling_manual,
                "over_cap_docs": over_cap_docs,
                "deleted": deleted,
                "backup_path": str(backup_path) if backup_path else None,
                "loreconvo_db_path": lc_db,
                "loreconvo_session_count": lc_session_count,
                "ratio": ratio,
            }

    def trim_overcap_auto_links(self, execute=False):
        """Trim each doc's auto session links to the top _LIFETIME_AUTO_LINK_CAP
        by similarity_score (deterministic tie-break: created_at then session id).

        A doc's auto links are counted on the document endpoint in both
        directions (loredocs->loreconvo and loreconvo->loredocs, SH-106620);
        the ranking, count and delete all go through the module helpers.
        Manual links are never counted against or removed by the trim.

        Order of operations on a real store: run prune_dangling_auto_links
        FIRST, then trim. Trimming first spends the 500 kept slots on links
        whose session no longer exists (96% of auto links were dangling on
        the 2026-11-18 store, WG-32 D-31).

        Returns a dict with keys:
            ok            -- bool
            over_cap_docs -- count of docs over cap (trimmed when execute)
            excess_by_doc -- {doc_id: rows over cap} for each of those docs
            total_trimmed -- rows removed (0 if dry run)
            note          -- prune-before-trim reminder
            error         -- str if ok is False
        """
        try:
            lc_db, _ = self._check_loreconvo_for_maintenance()
        except DiscoveryError as exc:
            return {"ok": False, "error": str(exc)}
        if lc_db is None:
            return {"ok": False, "error": _}

        backup_path = None
        if execute:
            try:
                backup_path = self._backup_db()
            except RuntimeError as exc:
                return {"ok": False, "error": str(exc)}

        with self._db() as conn:
            over_cap = overcap_docs(conn, _LIFETIME_AUTO_LINK_CAP)

            total_trimmed = 0
            excess_by_doc = {}
            for doc_row in over_cap:
                doc_id = doc_row["doc_id"]
                excess = doc_row["cnt"] - _LIFETIME_AUTO_LINK_CAP
                excess_by_doc[doc_id] = excess
                to_remove = doc_auto_links_lowest_first(conn, doc_id, limit=excess)
                if execute:
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    # A manual promotion may have committed after the first
                    # ranking. Recheck the count and victims while holding the
                    # writer lock so a stale row cannot erase a manual link.
                    current_excess = max(
                        0, count_doc_auto_links(conn, doc_id) - _LIFETIME_AUTO_LINK_CAP,
                    )
                    to_remove = doc_auto_links_lowest_first(
                        conn, doc_id, limit=current_excess,
                    )
                    for tr in to_remove:
                        deleted = conn.execute(
                            "DELETE FROM cross_product_links "
                            "WHERE id = ? AND link_type = 'auto'",
                            (tr["id"],),
                        )
                        total_trimmed += deleted.rowcount

            return {
                "ok": True,
                "over_cap_docs": len(over_cap),
                "excess_by_doc": excess_by_doc,
                "total_trimmed": total_trimmed if execute else 0,
                "backup_path": str(backup_path) if backup_path else None,
                "note": "Run vault_prune_dangling_links before trimming: "
                        "trimming first keeps links to deleted sessions.",
            }

    def _repair_bare_string_linked_projects(self) -> int:
        """Repair vaults with bare-string linked_projects (WG-32 D-26).

        Converts bare strings to JSON lists, idempotent and non-destructive.
        Returns count of vaults repaired.
        """
        repaired_count = 0
        with self._db() as conn:
            rows = conn.execute(
                "SELECT id, linked_projects FROM vaults WHERE linked_projects IS NOT NULL"
            ).fetchall()

            for vault_id, linked_projects in rows:
                try:
                    json.loads(linked_projects)
                except json.JSONDecodeError:
                    parsed = _parse_json_list_tolerant(linked_projects)
                    new_value = json.dumps(parsed)
                    conn.execute(
                        "UPDATE vaults SET linked_projects = ? WHERE id = ?",
                        (new_value, vault_id)
                    )
                    repaired_count += 1

        return repaired_count

    # -------------------------------------------------------------------
    # Suggestions (Phase 2)
    # -------------------------------------------------------------------

    def get_suggestions(self, vault_id: Optional[str] = None,
                        limit: int = 5) -> List[Dict[str, Any]]:
        """Return suggested documents to review or improve.

        Surfaces documents that may need attention:
        - Recently added with no notes (undocumented)
        - No tags (unorganized)
        - Never linked to any other document (isolated)

        Optionally scoped to a single vault.
        """
        suggestions: List[Dict[str, Any]] = []

        with self._db() as conn:
            vault_filter = "AND d.vault_id = ?" if vault_id else ""
            params_base: List[Any] = [vault_id] if vault_id else []

            # 1. Recently added but no notes
            rows = conn.execute(
                f"""SELECT d.id, d.name, d.vault_id, v.name as vault_name,
                           d.category, d.created_at, d.updated_at
                    FROM documents d
                    JOIN vaults v ON d.vault_id = v.id
                    WHERE d.deleted = 0 AND (d.notes IS NULL OR d.notes = '')
                    {vault_filter}
                    ORDER BY d.created_at DESC
                    LIMIT ?""",
                params_base + [limit]
            ).fetchall()
            for row in rows:
                suggestions.append({
                    "reason": "no_notes",
                    "label": "Add notes to describe this document",
                    "doc_id": row["id"],
                    "doc_name": row["name"],
                    "vault_id": row["vault_id"],
                    "vault_name": row["vault_name"],
                    "category": row["category"],
                    "updated_at": row["updated_at"],
                })

            if len(suggestions) >= limit:
                return suggestions[:limit]

            # 2. Documents with no tags
            rows = conn.execute(
                f"""SELECT d.id, d.name, d.vault_id, v.name as vault_name,
                           d.category, d.updated_at
                    FROM documents d
                    JOIN vaults v ON d.vault_id = v.id
                    WHERE d.deleted = 0
                      AND (d.tags IS NULL OR d.tags = '[]')
                    {vault_filter}
                    ORDER BY d.updated_at DESC
                    LIMIT ?""",
                params_base + [limit - len(suggestions)]
            ).fetchall()
            for row in rows:
                if not any(s["doc_id"] == row["id"] for s in suggestions):
                    suggestions.append({
                        "reason": "no_tags",
                        "label": "Tag this document for better discoverability",
                        "doc_id": row["id"],
                        "doc_name": row["name"],
                        "vault_id": row["vault_id"],
                        "vault_name": row["vault_name"],
                        "category": row["category"],
                        "updated_at": row["updated_at"],
                    })

            if len(suggestions) >= limit:
                return suggestions[:limit]

            # 3. Documents never linked to anything
            rows = conn.execute(
                f"""SELECT d.id, d.name, d.vault_id, v.name as vault_name,
                           d.category, d.updated_at
                    FROM documents d
                    JOIN vaults v ON d.vault_id = v.id
                    WHERE d.deleted = 0
                      AND d.id NOT IN (SELECT DISTINCT source_doc_id FROM doc_links)
                    {vault_filter}
                    ORDER BY d.created_at DESC
                    LIMIT ?""",
                params_base + [limit - len(suggestions)]
            ).fetchall()
            for row in rows:
                if not any(s["doc_id"] == row["id"] for s in suggestions):
                    suggestions.append({
                        "reason": "no_links",
                        "label": "Link this document to related documents",
                        "doc_id": row["id"],
                        "doc_name": row["name"],
                        "vault_id": row["vault_id"],
                        "vault_name": row["vault_name"],
                        "category": row["category"],
                        "updated_at": row["updated_at"],
                    })

        return suggestions[:limit]
