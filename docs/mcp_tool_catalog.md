# LoreDocs MCP Tool Catalog

LoreDocs provides <!-- mcp-tool-count:user_facing -->51<!-- /mcp-tool-count --> MCP tools that Claude calls during your sessions (<!-- mcp-tool-count:notion -->52<!-- /mcp-tool-count --> with the `notion` extra installed; <!-- mcp-tool-count:cap -->52<!-- /mcp-tool-count --> with LOREDOCS_ENABLE_CAP_TOOLS=1 and the notion extra). You do not need to call these directly -- Claude uses them when you ask it to manage your project knowledge base.

> **Version 0.1.8:** Added file-based document ingest to `vault_add_doc` (read documents from disk with the `path` parameter).

This catalog explains what each tool does and when Claude uses it. Tools are grouped by function.

---

## Vault Management (8 tools)

### `vault_create`

Create a new knowledge vault for organizing project documents. A vault is like a folder for a specific project or topic.

**When Claude uses it:** When you say "create a vault for my tax documents" or "start a new vault called X."

**Key parameters:** `name` (required), `description`, `tags`

---

### `vault_list`

List all your vaults with summary stats: document count, total size, and last modified date. Archived vaults are hidden by default.

**When Claude uses it:** When you say "show my vaults" or at the start of a session to see what knowledge bases exist.

**Key parameters:** `include_archived` (optional, default false)

---

### `vault_info`

Get detailed information about a specific vault, including its full document manifest.

**When Claude uses it:** When you ask "what is in my tax vault?" or when Claude needs details before adding documents.

**Key parameters:** `vault_id` (required)

---

### `vault_archive`

Archive a vault (soft delete). Archived vaults are hidden from `vault_list` by default but can be restored. No documents are deleted.

**When Claude uses it:** When you say "archive the old project vault" or "hide this vault."

**Key parameters:** `vault_id` (required)

---

### `vault_delete`

Permanently delete a vault and ALL its documents. This cannot be undone.

**When Claude uses it:** When you explicitly ask to permanently delete a vault. Claude will confirm before proceeding.

**Key parameters:** `vault_id` (required)

---

### `vault_link_project`

Associate a Claude Project name with a vault. This lets LoreDocs automatically suggest the right vault when you are working in a specific project.

**When Claude uses it:** When you say "link this vault to my side_hustle project."

**Key parameters:** `vault_id` (required), `project_name` (required)

---

### `vault_open_workspace`

Open (or create) the vault scoped to a specific directory path. If a vault is already linked to that path, it is returned immediately. Otherwise, a new vault is created and associated with the directory — so future calls return the same vault automatically.

**When Claude uses it:** When you say "open the vault for this project" or "use the vault for /Users/me/projects/myapp."

**Key parameters:** `workspace_path` (required), `description` (optional, used only when creating a new vault)

---

### `loredocs_onboard`

Set up your LoreDocs workspace with recommended vaults. Call once after installing LoreDocs. Creates a Config vault with a setup reference document, one vault per domain you specify, and one reports vault per agent you specify. Existing data is never modified.

**When Claude uses it:** When you first install LoreDocs and say "set up my workspace" or "configure LoreDocs for my projects."

**Key parameters:** `name` (workspace name), `domains` (optional list), `agents` (optional list)

---

## Document Operations (10 tools)

### `vault_add_doc`

Add a document to a vault. LoreDocs automatically extracts searchable text and stores the document with metadata (tags, category, priority, notes). You can provide document content inline or read it from a file path on disk.

**When Claude uses it:** When you say "add this document to my vault" or "save these notes" or "import this file into my vault."

**Key parameters:** `vault_id` (required), `name` (required), `content` (inline text) or `path` (file path on disk) — provide exactly one of these two, `tags`, `category`, `priority`, `notes`

**File-based ingest:** Use the `path` parameter to add documents from files on disk. This is useful for large documents or when you want to import a file without copying its contents into your Claude context. LoreDocs reads the file and stores it in the vault. Text files are stored as-is; rich formats (`.pdf`, `.docx`, `.xlsx`, `.pptx`) are stored as the original file with searchable text extracted. A file that is neither UTF-8 text nor a supported rich format returns an error rather than an empty document. A rich-format file that is stored but yields no searchable text (it could not be parsed, or parsed to nothing) comes back with an `extraction_warning` field naming the file and the reason; the document is kept so you can fix the source and refresh it with `vault_update_doc`.

---

### `vault_get_doc`

Retrieve a document's metadata and optionally its text content.

**When Claude uses it:** When you ask "show me the depreciation schedule document" or when Claude needs to read a specific document.

**Key parameters:** `doc_id` (required), `include_content` (optional, default true)

---

### `vault_list_docs`

List documents in a vault with sorting and filtering options.

**When Claude uses it:** When you say "what documents are in this vault?" or "show me all documents tagged 'schedule-e'."

**Key parameters:** `vault_id` (required), `sort_by`, `category`, `priority`

---

### `vault_update_doc`

Update a document's content or metadata. LoreDocs automatically saves the previous version to history (so you can restore it later).

**When Claude uses it:** When you say "update the depreciation schedule with these new numbers" or "refresh the checklist in my vault from the spreadsheet I just edited."

**Key parameters:** `doc_id` (required), `content` (inline text) or `path` (file path on disk) — at most one of these two, `tags`, `category`, `priority`, `notes`

**Refresh from a file:** Use the `path` parameter to replace a document's content from a file on disk without pushing its text through the conversation. The document keeps the same ID (so links and session references stay valid), the previous version goes to history, and rich formats (`.pdf`, `.docx`, `.xlsx`, `.pptx`) have their searchable text re-extracted from the new file. If that re-extraction fails or produces no text, the result carries an `extraction_warning` naming the file and the reason. Passing both `content` and `path` returns an error and changes nothing.

---

### `vault_remove_doc`

Soft-delete a document. The document is hidden but can be recovered.

**When Claude uses it:** When you say "remove that document" or "delete the old draft."

**Key parameters:** `doc_id` (required)

---

### `vault_copy_doc`

Copy a document from one vault to another, including all metadata.

**When Claude uses it:** When you say "copy this document to my other vault."

**Key parameters:** `doc_id` (required), `target_vault_id` (required)

---

### `vault_move_doc`

Move a document to a different vault. Removes it from the source vault.

**When Claude uses it:** When you say "move this document to the tax vault."

**Key parameters:** `doc_id` (required), `target_vault_id` (required)

---

### `vault_link_doc`

Create a link between two documents across any vault. Use this to connect related documents with a descriptive label (e.g., "references", "supersedes").

**When Claude uses it:** When you say "link these two documents" or "this document references that one."

**Key parameters:** `from_doc_id` (required), `to_doc_id` (required), `label`

---

### `vault_unlink_doc`

Remove a link between two documents (both directions).

**Key parameters:** `from_doc_id` (required), `to_doc_id` (required)

---

### `vault_find_related` *(Pro)*

Find all documents linked to a given document. Shows linked documents from any vault. Requires LoreDocs Pro.

**When Claude uses it:** When you ask "what documents are related to this one?"

**Key parameters:** `doc_id` (required)

**Ranking (SH-107314):** Results are ordered: explicit links first (never
capped), then auto-linked targets with keyword co-occurrence links.
Auto-linked targets are ranked by IDF-weighted shared-term strength. A name-family cap limits auto
results to 2 per name family (casefolded, alpha-only runs), preventing
templated siblings from dominating. To regenerate links under the new
selection rules after upgrade, run `vault_rebuild_index` or the
`loredocs-relink-autolinks` console script.

---

## Search and Context Injection (13 tools)

### `vault_search`

Search document contents across all vaults or one vault. The default is SQLite
FTS5 keyword search. Unquoted `AND`, `OR` and `NOT` are case-insensitive between
terms; quoted operator words and phrases remain literal. Stray operators
(leading, trailing or adjacent) are treated as literal words.

`semantic=true` (Pro) combines keyword and semantic matches in
one ranking. It does not replace the keyword arm, and no index rebuild is needed
for this ranking change.

**When Claude uses it:** When you say "search my vaults for depreciation" or "find documents about rental income."

**Key parameters:** `query` (required), `vault` (optional ID or name),
`semantic` (default `false`), `limit` (default `20`), `offset` (default `0`).

**Note:** when the semantic index covers fewer documents than the vault holds, results carry a coverage warning naming the counts. Run `vault_rebuild_index` to re-sync.

---

### `vault_search_by_tag`

Find all documents with a specific tag, across one vault or all vaults.

**When Claude uses it:** When you say "find all documents tagged 'schedule-e'."

**Key parameters:** `tag` (required), `vault_id` (optional)

---

### `vault_rebuild_index`

Rebuild the LanceDB semantic search index from all stored documents. Pro only. Run this once after activating Pro, or after restoring from backup. New documents added after install are indexed automatically; existing documents need this one-time rebuild to become semantically searchable. The rebuild also regenerates keyword co-occurrence document links and removes old similarity links from earlier versions; links you created yourself with `vault_link_doc` are kept.

**When Claude uses it:** When you say "rebuild the search index" or after upgrading to Pro and existing documents are not returning semantic results.

**Key parameters:** none required

---

### `vault_rebuild_index_status`

Return the current status of a background semantic-index rebuild. Pro only. Call after `vault_rebuild_index` to monitor progress. Returns 'idle' when no rebuild has been started or the last rebuild has finished.

**When Claude uses it:** When you say "what is the status of the index rebuild?" or to check progress after running `vault_rebuild_index`.

**Key parameters:** none required

---

### `vault_inject`

Load specific documents into the current conversation context. Use this when you want Claude to have the full text of certain documents available.

**When Claude uses it:** When you say "load the depreciation schedule into this conversation."

**Key parameters:** `doc_ids` (required, list of IDs)

---

### `vault_inject_by_tag`

Load all documents matching a tag into the current conversation context.

**When Claude uses it:** When you say "load all my tax documents."

**Key parameters:** `tag` (required), `vault_id` (optional)

---

### `vault_inject_summary`

Generate a summary overview of a vault's contents for conversation orientation. This gives Claude a birds-eye view of what knowledge is available without loading every document.

**When Claude uses it:** At session start, or when you say "give me an overview of this vault."

**Key parameters:** `vault_id` (required)

---

### `vault_prime`

Pre-load vault context into the current session. Returns a full summary of the vault's contents including document categories, tags, priorities, and notes. Use at session start to orient Claude on what knowledge is available. Equivalent to `vault_inject_summary` with a simpler name.

**When Claude uses it:** At session start, or when you say "prime the context with this vault."

**Key parameters:** `vault_id` (required)

---

### `vault_suggest`

Get suggestions for documents that may need attention: outdated documents, documents missing tags, recently updated items.

**When Claude uses it:** When you ask "what needs attention in my vault?" or "any documents I should review?"

**Key parameters:** `vault_id` (optional)

---

### `vault_estimate_tokens`

Previews the token count of a vault injection without actually injecting the documents. Use it to check the cost of a large injection before spending context on it.

**When Claude uses it:** Before a broad injection, when you ask "how much context would that use?"

**Key parameters:** `vault_name`, `query` (optional), `max_single_doc_tokens` (optional)

---

### `vault_get_injection_cap`

Returns the stored per-vault injection token cap, or reports that no cap is set.

**When Claude uses it:** When you ask what the injection limit is for a vault, or before adjusting how much context a vault may consume.

**Key parameters:** `vault_name`

---

### `vault_get_session_token`

Generates a fresh session token (UUID4) for use with `vault_inject` and `vault_prime`, which use it to track per-session injection budgets.

**When Claude uses it:** Automatically, at the start of a session that will inject vault context.

**Key parameters:** none

---

### `vault_get_server_capabilities`

Returns a summary of this server's injection capabilities and token-estimation settings, including whether the admin cap tools are enabled.

**When Claude uses it:** For diagnostics, when injection behaves unexpectedly or you ask what this server supports.

**Key parameters:** none

---

## Tagging and Organization (6 tools)

### `vault_tag_doc`

Add or remove tags on a document.

**When Claude uses it:** When you say "tag this with 'schedule-e'" or "remove the 'draft' tag."

**Key parameters:** `doc_id` (required), `add_tags` (list), `remove_tags` (list)

---

### `vault_bulk_tag`

Apply tag changes to multiple documents at once.

**When Claude uses it:** When you say "tag all these documents with 'Q1-2026'."

**Key parameters:** `doc_ids` (required, list), `add_tags` (list), `remove_tags` (list)

---

### `vault_categorize`

Set a document's category. Categories are: `general`, `reference`, `config`, `report`, `template`, `archive`, `imported`.

**When Claude uses it:** When you say "mark this as a reference document."

**Key parameters:** `doc_id` (required), `category` (required)

---

### `vault_set_priority`

Mark a document's priority/status: `authoritative`, `normal`, `draft`, or `outdated`.

**When Claude uses it:** When you say "this is the authoritative version" or "mark that as outdated."

**Key parameters:** `doc_id` (required), `priority` (required)

---

### `vault_add_note`

Attach a contextual note to a document. Notes are timestamped and can be used to annotate changes or add commentary.

**When Claude uses it:** When you say "add a note to this document."

**Key parameters:** `doc_id` (required), `note` (required)

---

### `vault_doc_history`

View the version history for a document. Shows when each version was created and what changed.

**When Claude uses it:** When you ask "show me the history of this document" or "what changed?"

**Key parameters:** `doc_id` (required)

---

## Versioning and Bulk Operations (7 tools)

### `vault_doc_restore`

Restore a document to a previous version. The current version is saved to history first.

**When Claude uses it:** When you say "restore the previous version of this document."

**Key parameters:** `doc_id` (required), `version` (required)

---

### `vault_import_dir`

Bulk import all supported files from a directory into a vault. Supported file types include text files, markdown, PDF, DOCX, XLSX, and PPTX (with automatic text extraction).

Re-importing the same directory is safe. Files already in the vault are compared with the stored copy: unchanged files are skipped (count reported), and files that changed on disk since the last import are listed with their `doc_id` but left untouched. Pass `update_changed=true` to refresh those files in place through the normal update path -- same `doc_id`, previous version kept in history, no new document.

A rich-format file (PDF, DOCX, XLSX, PPTX) that is stored but yields no searchable text -- it could not be parsed, or parsed to nothing -- is listed under "Text extraction warnings" in the result rather than silently indexed as empty. The same signal appears as an `extraction_warning` field on the `vault_add_doc` and `vault_update_doc` results. Excel formula cells extract as their cached result; a formula cell with no cached value (workbook saved without recalculation) extracts as its formula text.

**When Claude uses it:** When you say "import all files from this folder into my vault" or "I edited files in that folder, bring the vault up to date."

**Key parameters:** `vault` (required), `directory` (required), `update_changed` (default false)

---

### `vault_import_notion_setup`

Report whether this machine is ready to import from Notion: whether a Notion
integration token is available and whether the optional import dependencies are
installed. Run it before `vault_import_notion` to get an actionable message
instead of a failure mid-import.

**When Claude uses it:** When you say "can I import from Notion?" or before
starting an import.

**Key parameters:** none

---

### `vault_import_notion`

Import Notion pages and databases into a vault. This is an import-once-and-own
model: pages are fetched and stored as LoreDocs documents at import time. There
is no live sync -- later edits in Notion do not propagate. Large imports are
resumable from a checkpoint file if interrupted.

Requires a Notion integration token and the optional `notion` extra
(`loredocs[notion]`). The marketplace plugin does not include that extra, so this
tool does not appear there; use the export import described in
[INSTALL.md](../INSTALL.md#notion-export-import) instead. In a Python environment
where you installed `loredocs[notion]`, store the token in your OS keychain with
`python -m loredocs.cli set-notion-token` (remove it with `clear-notion-token`);
`python -m loredocs.cli check-notion` reports readiness.

**When Claude uses it:** When you say "import my Notion workspace into this
vault."

**Key parameters:** `vault_id` (required), plus the page/database scope to
import

---

### `vault_export`

Export all documents from a vault to a local directory.

**When Claude uses it:** When you say "export this vault to a folder."

**Key parameters:** `vault` (required), `directory` (required, relative to `~/.loredocs/exports/`)

---

### `vault_export_manifest`

Export a complete manifest of a vault's contents. Useful for sharing, versioning, or pasting into Claude Chat (which does not support plugins).

**When Claude uses it:** When you need a portable snapshot of your vault.

**Key parameters:** `vault_id` (required)

---

### `vault_verify`

Check the integrity of document version history and report any problems found. Can optionally perform additive-only repairs, meaning it restores missing records but never deletes or overwrites a version already on disk. Run it with `pre_upgrade` before a version upgrade to confirm your data is sound first.

**When Claude uses it:** When you ask "is my vault healthy?", before an upgrade, or when `vault_info` reports that documents need attention.

**Key parameters:** `vault` (optional), `doc_id` (optional), `repair` (optional), `confirm` (optional), `pre_upgrade` (optional)

This tool is annotated as a non-read-only (additive, non-destructive) tool, so MCP clients may ask for your approval before running it.

---

## Tier Management (3 tools)

### `vault_tier_status`

Show your current tier (Free or Pro) and usage vs. limits, including how many versions per document and how much version history per vault LoreDocs keeps. Free tier allows up to 3 vaults. On Pro it also reports semantic index coverage -- how many documents are indexed, how many are indexable, and whether the two are in sync -- so you can spot a stale index without running a search.

**When Claude uses it:** When you ask "what tier am I on?", "how many vaults can I create?", or "is my search index up to date?"

**Key parameters:** none required

---

### `vault_set_tier`

Activate a tier (free or pro) for LoreDocs. Pro tier requires a valid license key.

**When Claude uses it:** When you say "upgrade to Pro" or "activate my license key."

**Key parameters:** `tier` (required)

---

### `get_license_tier`

Return the current license tier name and the raw license key status (present/absent/invalid). Use this to confirm which tier is active and whether a license key has been accepted.

**When Claude uses it:** When you ask "what license tier am I on?" or "is my license key working?"

**Key parameters:** none required

---

## Cross-Product Session Linking (5 tools)

### `vault_link_session`

Create a manual link between a LoreConvo session and a LoreDocs document. Both products must be installed. Manual links work on all tiers; auto-links require Pro.

**When Claude uses it:** When you say "link this session to that document" or "connect this conversation to my architecture spec."

**Key parameters:** `session_id` (required), `doc_id` (required), `vault_id` (required)

---

### `vault_get_session_links`

Return LoreConvo sessions linked to a given LoreDocs document. Manual links are returned on all tiers; auto-links require Pro.

**When Claude uses it:** When you ask "which sessions reference this document?" or "show me conversations related to this spec."

**Key parameters:** `doc_id` (required), `limit` (default 5)

---

### `vault_get_linked_sessions`

Return LoreDocs documents linked to a given LoreConvo session. Searches both directions (source and target). Manual links on all tiers; auto-links require Pro.

**When Claude uses it:** When you ask "what documents are linked to this session?" or "show me docs connected to that conversation."

**Key parameters:** `session_id` (required), `limit` (default 5)

---

### `vault_prune_dangling_links`

Remove cross-product links to LoreConvo sessions that no longer exist. By default runs in dry-run mode (reports counts without deleting). Pass `execute=True` to delete dangling auto links. Manual links are never deleted. A timestamped backup of `loredocs.db` is taken before any deletion. Refuses to run if the LoreConvo database cannot be found or its sessions table is empty.

**When Claude uses it:** When you say "clean up broken session links" or "remove links to deleted conversations."

**Key parameters:** `execute` (default `False`)

---

### `vault_trim_overcap_links`

Trim each document's auto session links to the top 500 by similarity score, counting links in both directions (session-to-document and document-to-session). By default runs in dry-run mode. Pass `execute=True` to trim. Manual links are never counted or removed (this is enforced under the writer lock -- a link you promote to manual while trimming is running is preserved). The count returned reflects actual deletions, not an inflated estimate from concurrent changes. A timestamped backup is taken before any deletion. Run `vault_prune_dangling_links` first so the kept 500 are not spent on links to deleted sessions.

**When Claude uses it:** When you say "trim my document links" or "enforce the session link limit."

**Key parameters:** `execute` (default `False`)

---

## Tool Group Configuration (1 tool)

### `configure_tools`

List which groups of LoreDocs tools the server exposes, or choose a different set. With no arguments it lists each group, how many tools it holds, and whether it is enabled. With a list of group names it saves your choice. The change takes effect when the server restarts; a client that is already connected can keep showing removed tools until it reconnects. The core group is always on. If the `LOREDOCS_TOOL_GROUPS` environment variable is set it overrides the saved choice, and this tool returns an error instead of writing.

**When Claude uses it:** When you say "which LoreDocs tool groups are enabled?" or "turn off the import tools."

**Key parameters:** `groups` (optional, list of group names)

---

## Quick Reference

| # | Tool | One-line summary |
|---|------|-----------------|
| 1 | `vault_create` | Create a new vault |
| 2 | `vault_list` | List all vaults with stats |
| 3 | `vault_info` | Get vault details and manifest |
| 4 | `vault_archive` | Soft-delete a vault |
| 5 | `vault_delete` | Permanently delete a vault |
| 6 | `vault_link_project` | Link a vault to a Claude Project |
| 7 | `vault_open_workspace` | Open or create vault scoped to a directory |
| 8 | `loredocs_onboard` | Set up workspace with recommended vaults |
| 9 | `vault_add_doc` | Add a document to a vault |
| 10 | `vault_get_doc` | Retrieve a document |
| 11 | `vault_list_docs` | List documents in a vault |
| 12 | `vault_update_doc` | Update document content or metadata |
| 13 | `vault_remove_doc` | Soft-delete a document |
| 14 | `vault_copy_doc` | Copy a document to another vault |
| 15 | `vault_move_doc` | Move a document to another vault |
| 16 | `vault_link_doc` | Link two documents |
| 17 | `vault_unlink_doc` | Remove a link between documents |
| 18 | `vault_find_related` | Find linked documents (Pro) |
| 19 | `vault_search` | Full-text search across vaults |
| 20 | `vault_search_by_tag` | Search by tag |
| 21 | `vault_rebuild_index` | Rebuild semantic search index (Pro) |
| 22 | `vault_inject` | Load documents into conversation |
| 23 | `vault_inject_by_tag` | Load tagged documents into conversation |
| 24 | `vault_inject_summary` | Generate vault summary for context |
| 25 | `vault_prime` | Pre-load vault context into session |
| 26 | `vault_suggest` | Suggestions for documents needing attention |
| 27 | `vault_estimate_tokens` | Preview injection token cost without injecting |
| 28 | `vault_get_injection_cap` | Show the per-vault injection token cap |
| 29 | `vault_get_session_token` | Generate a session token for injection budgeting |
| 30 | `vault_get_server_capabilities` | Report injection and token-estimation capabilities |
| 31 | `vault_tag_doc` | Add or remove tags |
| 32 | `vault_bulk_tag` | Bulk tag multiple documents |
| 33 | `vault_categorize` | Set document category |
| 34 | `vault_set_priority` | Set document priority |
| 35 | `vault_add_note` | Add a note to a document |
| 36 | `vault_doc_history` | View version history |
| 37 | `vault_doc_restore` | Restore a previous version |
| 38 | `vault_import_dir` | Import files from a directory |
| 39 | `vault_export` | Export vault to a directory |
| 40 | `vault_export_manifest` | Export vault manifest |
| 41 | `vault_tier_status` | Check tier and usage |
| 42 | `vault_set_tier` | Activate a tier |
| 43 | `get_license_tier` | Check current tier and license key status |
| 44 | `vault_link_session` | Create a manual link from a LoreConvo session to a LoreDocs document (Pro) |
| 45 | `vault_get_session_links` | Return LoreConvo sessions linked to a LoreDocs document (Pro) |
| 46 | `vault_get_linked_sessions` | Return LoreDocs documents linked to a given LoreConvo session (Pro) |
| 47 | `vault_import_notion_setup` | Check Notion import readiness (token, dependencies) |
| 48 | `vault_import_notion` | Import Notion pages and databases into a vault |
| 49 | `configure_tools` | List or choose which groups of tools the server exposes |
| 50 | `vault_prune_dangling_links` | Remove cross-product links to LoreConvo sessions that no longer exist (Pro) |
| 51 | `vault_trim_overcap_links` | Trim each doc's auto session links to the top 500 by similarity (Pro) |
