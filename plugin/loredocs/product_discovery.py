"""Cross-product path discovery split out of loredocs.storage (SH-108960); re-exported there."""

import os
from pathlib import Path
from typing import Optional

DEFAULT_DB_FILENAMES = {
    "loreconvo": "sessions.db",
    "loredocs": "loredocs.db",
}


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
