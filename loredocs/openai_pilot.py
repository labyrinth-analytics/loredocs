"""LoreDocs OpenAI-directory readiness pilot entry point (SH-108469).

Console script: ``loredocs-openai-pilot``. Local validation only -- this is NOT
a submission and nothing here is vendor approval.

``main()`` order (no reordering allowed):
  1. disable upgrade/purchase text and the revocation-list refresh GET
     (license.UPGRADE_HINTS_ENABLED / OUTBOUND_REFRESH_ENABLED = False)
  2. list the live tools
  3. abort non-zero if any PILOT_TOOLS name is not live or lacks a safety hint
  4. replace vault_add_doc with a path-free wrapper; remove every other tool
     not in PILOT_TOOLS (allowlist, never a denylist)
  5. mcp.run()
Steps 1-4 complete or the process exits before serving, so no client ever sees
a partial tool set. The PyPI update check and tool-group gating are not called.
The default ``loredocs`` entry point never imports or reads this module.
"""
import asyncio
import sys
from typing import List, Optional

HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")

# Allowlist. A tool added later is not exposed until a person adds it here.
PILOT_TOOLS = (
    "vault_create", "vault_add_doc", "vault_search", "vault_get_doc",
    "vault_list", "vault_list_docs", "vault_info", "get_server_info",
)

# Tool parameters that read a caller-supplied filesystem path. The pilot set
# must expose none (vault_add_doc's `path` is removed by the wrapper below).
FREE_PATH_PARAMS = ("path", "paths", "directory", "dir_path", "file_path",
                    "output_dir", "export_dir", "confirm_path")


class PilotError(Exception):
    """The pilot surface cannot be built safely; do not serve."""


def _live_tools(mcp):
    return {t.name: t for t in asyncio.run(mcp.list_tools())}


def _install_pathfree_add_doc(server, mcp):
    """Replace vault_add_doc with a wrapper that has no `path` parameter."""
    from mcp.server.fastmcp import Context

    original = server.vault_add_doc
    ann = mcp._tool_manager.get_tool("vault_add_doc").annotations
    ann = ann.model_dump(exclude_none=True) if ann else None
    mcp.remove_tool("vault_add_doc")

    @mcp.tool(title="Add Document", name="vault_add_doc", annotations=ann)
    async def vault_add_doc(
        ctx: Context,
        vault: str,
        name: str,
        content: str,
        filename: Optional[str] = None,
        tags: Optional[List[str]] = None,
        notes: str = "",
    ) -> str:
        """Add a document with inline text content to a vault.

        Args:
            vault -- vault name or ID
            name -- document name
            content -- the document text
            filename -- optional original filename
            tags -- optional list of tags
            notes -- optional free-text notes
        """
        return await original(
            ctx, vault=vault, name=name, content=content, path=None,
            filename=filename, tags=tags, notes=notes,
        )


def build_pilot_surface():
    """Steps 1-4. Returns (mcp, removed_names). Raises PilotError, never serves."""
    from . import license as lic
    from . import server

    lic.UPGRADE_HINTS_ENABLED = False                       # step 1
    lic.OUTBOUND_REFRESH_ENABLED = False                    # no startup GET (P-06)
    mcp = server.mcp
    live = _live_tools(mcp)                                 # step 2
    for name in PILOT_TOOLS:                                # step 3
        tool = live.get(name)
        if tool is None:
            raise PilotError("pilot tool not registered: %s" % name)
        ann = tool.annotations.model_dump(exclude_none=True) if tool.annotations else {}
        missing = [h for h in HINTS if h not in ann]
        if missing:
            raise PilotError("pilot tool %s lacks hints: %s" % (name, missing))
    _install_pathfree_add_doc(server, mcp)                  # step 4
    removed = []
    for name in sorted(live):
        if name not in PILOT_TOOLS:
            mcp.remove_tool(name)
            removed.append(name)
    final = _live_tools(mcp)
    if set(final) != set(PILOT_TOOLS):
        raise PilotError("pilot surface mismatch: %s" % sorted(final))
    for name, tool in final.items():
        props = set((tool.inputSchema or {}).get("properties", {}))
        bad = props.intersection(FREE_PATH_PARAMS)
        if bad:
            raise PilotError("pilot tool %s exposes path params: %s" % (name, sorted(bad)))
    return mcp, removed


def main():
    try:
        mcp, _ = build_pilot_surface()
    except PilotError as exc:
        sys.stderr.write("loredocs-openai-pilot: refusing to start: %s\n" % exc)
        sys.exit(1)
    mcp.run()                                               # step 5


if __name__ == "__main__":
    main()
