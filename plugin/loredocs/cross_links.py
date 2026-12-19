"""Shared LoreConvo <-> LoreDocs session cross-link operations (SH-108896).

The MCP tools (vault_link_session, vault_get_session_links,
vault_get_linked_sessions) call these functions, so the discovery guard and
the tier check live in one place. Each takes an already-built VaultStorage.

Discovery seam: discover_product_db is bound at import into THIS module
(exactly as server.py bound it before the extraction) and looked up as a
module global at call time. Tests control the guard by monkeypatching
'loredocs.cross_links.discover_product_db'. Patching
'loredocs.storage.discover_product_db' affects only storage's own internal
session check, not this guard.
"""

from .storage import (
    CROSS_LINK_SCHEMA_VERSION,
    DiscoveryError,
    discover_product_db,
    _CROSS_LINK_EMBEDDING_MODEL,
)
from .tiers import TIER_PRO, get_tier

_UNAVAILABLE_REASON = "Cross-product linking unavailable"


def _loreconvo_available() -> bool:
    try:
        return discover_product_db("loreconvo") is not None
    except DiscoveryError:
        return False


def _unavailable_links() -> dict:
    return {
        "schema_version": CROSS_LINK_SCHEMA_VERSION,
        "cross_product_available": False,
        "reason": _UNAVAILABLE_REASON,
        "links": [],
    }


def link_session(storage, session_id: str, doc_id: str, vault_id: str) -> dict:
    """Create a manual session -> doc link (body of vault_link_session)."""
    if not _loreconvo_available():
        return {"ok": False, "reason": _UNAVAILABLE_REASON}
    is_pro = get_tier(storage.root) == TIER_PRO
    return storage.link_session_to_doc(
        session_id=session_id,
        doc_id=doc_id,
        vault_id=vault_id,
        link_type="manual",
        is_pro=is_pro,
    )


def get_session_links(storage, doc_id: str, limit: int = 5) -> dict:
    """Sessions linked to a doc (body of vault_get_session_links)."""
    if not _loreconvo_available():
        return _unavailable_links()
    is_pro = get_tier(storage.root) == TIER_PRO
    return storage.get_cross_product_links(
        source_product="loredocs",
        source_id=doc_id,
        current_embedding_model=_CROSS_LINK_EMBEDDING_MODEL,
        limit=limit,
        is_pro=is_pro,
    )


def get_linked_sessions(storage, session_id: str, limit: int = 5) -> dict:
    """Docs linked to a session (body of vault_get_linked_sessions)."""
    if not _loreconvo_available():
        return _unavailable_links()
    is_pro = get_tier(storage.root) == TIER_PRO
    return storage.get_cross_product_links(
        source_product="loreconvo",
        source_id=session_id,
        current_embedding_model=_CROSS_LINK_EMBEDDING_MODEL,
        limit=limit,
        is_pro=is_pro,
    )
