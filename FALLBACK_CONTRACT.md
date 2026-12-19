# LoreDocs Fallback Contract

`scripts/query_loredocs.py` is a direct-SQLite fallback for when the LoreDocs
MCP server is unreachable (e.g. scheduled tasks, batch scripts, an MCP client
outage). This document is the canonical, per-product statement of what the
fallback guarantees relative to the MCP server -- read it before relying on
the fallback in place of the MCP tools.

## Tier-(a) operations (the "emergency read path")

These fallback flags cover the read path an agent needs to keep working
while the MCP server is down:

| MCP tool | Fallback | Notes |
|---|---|---|
| `vault_list` | `--list` | |
| `vault_inject_summary` | `--info VAULT` | Vault-level metadata, not a document's content. |
| `vault_search` (keyword) | `--search QUERY` | FTS5, same as MCP. |
| `vault_search` (semantic) | `--search QUERY --semantic` | Pro tier only. |
| `vault_get_doc` | `--get-doc DOC_ID` | One document's full metadata + content. |
| `vault_doc_history` | `--doc-history DOC_ID` | Version history list (SH-102198; extends the read path). |
| `vault_find_related` | `--related DOC_ID` | Linked-document list (SH-102201; extends the read path). Pro-only: free tier exits 1 with the upgrade message, same as the MCP tool. |
| `vault_link_doc` | `--link-doc --source-doc ID --target-doc ID [--label L]` | Manual doc link, label default `related` (SH-108896). Same messages as the MCP tool; missing doc exits 1. |
| `vault_unlink_doc` | `--unlink-doc --source-doc ID --target-doc ID [--label L]` | Removes manual links only unless `--label` is given (SH-108896). |
| `vault_link_project` | `--link-project PROJECT_NAME --vault VAULT` | Records a Claude Project name on the vault (SH-108896). Unknown vault exits 1. |
| `vault_link_session` | `--link-session SESSION_ID --doc-id ID --vault VAULT_ID` | Manual LoreConvo session -> doc link via `loredocs.cross_links` (SH-108896). Prints the tool's dict as JSON; exits 1 when `ok` is false (unknown session, LoreConvo absent). |
| `vault_get_session_links` | `--session-links DOC_ID [--limit N]` | Sessions linked to a doc via `loredocs.cross_links`; same JSON dict as the MCP tool (SH-108896). LoreConvo absent -> `cross_product_available` false. |
| `vault_get_linked_sessions` | `--linked-sessions SESSION_ID [--limit N]` | Docs linked to a session via `loredocs.cross_links`; same JSON dict as the MCP tool (SH-108896). |
| `vault_prime` | `--prime VAULT [--max-tokens N] [--cap-behavior B] [--session-token T] [--max-single-doc-tokens N] [--safety-factor F]` | All-docs priority-ranked injection with a token cap (SH-102595, escalation of SH-102199; extends the read path). |

The delegating ops (`--get-doc`, `--search --semantic`, `--doc-history`,
`--related`)
call the same `VaultStorage` methods the MCP server calls
(`get_document()` / `get_document_content()` / `search_semantic()` /
`get_doc_history()` / `find_related_docs()`) -- the
fallback is a second caller of that logic, never a second implementation of
it. If the on-disk layout or search ranking ever changes, both surfaces pick
up the change identically because they share the call, not just a convention.

`--prime` is a second caller of `VaultStorage.get_docs_for_injection()` (the
ranked read) and `loredocs.server._do_injection()` (cap enforcement,
truncation, and `trust_framing` wrapping) -- the exact two calls
`vault_prime` makes, never a re-derivation of either. It skips the MCP
server's per-process injection cache (a one-shot CLI invocation gets no
benefit from a cache scoped to a long-lived server process); this changes
only whether `get_docs_for_injection()` re-runs, never the formatted output.

## Guaranteed invariants

1. **A set-but-unresolvable `LOREDOCS_ROOT` is a hard error, never a silent
   fall-through.** If `LOREDOCS_ROOT` is set but contains no `loredocs.db`,
   every operation exits `1` with an error on stderr and **no rows on
   stdout** -- it will not silently answer from another corpus (auto-discovery
   of a Cowork mount or `~/.loredocs/`). Fix the path, unset the variable, or
   pass `--db-path` explicitly.
2. **`--semantic` degrades, it never crashes.** Without Pro extras (or off
   the Pro tier), `--semantic` prints an upgrade tip to stderr and falls
   through to an ordinary keyword search on stdout. Tip and results are
   never interleaved on the same stream.
3. **DB discovery precedence:** `--db-path` (explicit) > `LOREDOCS_ROOT` (env
   override) > Cowork VM mount (`/sessions/*/mnt/.loredocs/loredocs.db`) >
   `~/.loredocs/loredocs.db`. This matches the MCP server's own resolution.

## Drift guard

`tests/test_fallback_mcp_parity.py` asserts the fallback and the MCP server
agree on every tier-(a) operation against the same corpus, plus both
invariants above. Run per-product:

```
.venv/bin/python -m pytest ron_skills/loredocs/tests/test_fallback_mcp_parity.py
```

## Out of scope

Write operations (`--add-doc`, `--create-vault`, `--update-doc`,
`--delete-doc`, `--archive`, `--restore`, `--migrate-tags`) are not part of
this contract -- they predate it and are not covered by the parity guard.
`--update-doc --doc-id ID --file PATH` (SH-106649) is a second caller of
`VaultStorage.update_document()` (the exact call the MCP tool
`vault_update_doc` makes with `path=`): the file's extension sets the
stored extension and `extract_text` re-runs, so a `.xlsx`/`.docx`/`.pdf`
refresh is searchable on both surfaces. It remains write-side, outside the
parity guard. `--doc-restore DOC_ID --version N` (SH-102198) joins that write-side group:
it is a second caller of `VaultStorage.restore_document_version()` (the
extracted shared core the MCP tool `vault_doc_restore` delegates to), not
part of the emergency read path. `--workspace PATH` (SH-102202) joins the
same group: resolve-or-create is a write, a second caller of
`VaultStorage.get_vault_by_workspace_path()` / `create_vault()` (the exact
path the MCP tool `vault_open_workspace` takes), not part of the emergency
read path.

## Import operations (SH-102596: T3 import/export parity)

These join the write-side group as second callers of the MCP server's own
shared import path -- never a second implementation of the import logic.

| MCP tool | Fallback | Notes |
|---|---|---|
| `vault_import_dir` | `--import-dir --vault VAULT --directory PATH` | Calls `VaultStorage.import_directory_detailed()` -- the same shared method the MCP tool calls. Supports `--tags`, `--category`, `--no-recursive`, `--update-changed`. Output reports imported, skipped-unchanged (count) and changed-on-disk (name + doc_id); `--update-changed` refreshes changed files in place through `update_document` (SH-106650). Files stored with no searchable text (rich-format extraction failed or empty) are listed under "Text extraction warnings" (SH-106651). |
| `vault_import_notion_setup` | `--import-notion-report` | Calls `_notion_extra_available()` -- read-only readiness diagnostic. Not an actual Notion import (that requires a Notion API token and the `[notion]` extra). |
