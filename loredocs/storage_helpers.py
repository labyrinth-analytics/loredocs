"""Pure helpers split out of loredocs.storage (SH-108960); re-exported there."""

import hashlib
import json
import math
import os
import re
import time
import unicodedata
from typing import Any, Dict, List, Optional, Tuple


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


# Max auto-link results per name family (SH-107281, R4 diversity rule).
_RELATED_MAX_PER_FAMILY = 2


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


def _collapse_snapshot_families(ranked: list, name_of, newest_key) -> list:
    """Keep exactly one item per non-empty name family: the newest member.

    Families come from ``_name_family``.  The newest member is the one with
    the max ``newest_key(item)`` (tie-break: larger name).  It takes the list
    position of the family's best-ranked (first) member, so ranking order
    between different subjects is preserved.  Letterless names (family
    ``""``) are never collapsed.
    """
    best: Dict[str, Any] = {}
    for item in ranked:
        family = _name_family(name_of(item))
        if not family:
            continue
        cur = best.get(family)
        if cur is None or (newest_key(item), name_of(item)) > (
            newest_key(cur), name_of(cur)
        ):
            best[family] = item
    out: list = []
    placed: set = set()
    for item in ranked:
        family = _name_family(name_of(item))
        if not family:
            out.append(item)
        elif family not in placed:
            placed.add(family)
            out.append(best[family])
    return out


def _normalize_chunk_text(text: Optional[str]) -> str:
    """Lowercase, digit runs -> '#', whitespace collapsed (template hashing)."""
    return " ".join(re.sub(r"\d+", "#", (text or "").lower()).split())


def _chunk_hash(text: Optional[str]) -> str:
    return hashlib.blake2b(
        _normalize_chunk_text(text).encode("utf-8"), digest_size=8
    ).hexdigest()


def _lance_vector_dim(table: Any) -> int:
    """Embedding dimension from the LIVE Lance schema, never a code constant."""
    return int(table.schema.field("vector").type.list_size)


def _cosine(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)
