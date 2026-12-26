# LoreDocs Changelog

What changed in each release, written for users (not developers).

---

## v0.1.38 (2026-12-25)

### Changed

- `vault_verify` is no longer marked read-only, because its repair option can write. Your client may
  now ask before running it.

### Fixed

- Importing a folder with more files than the Free tier allows (50 documents per vault) no longer
  ends in an error. You now get the full report: what was imported, how many files were not, and why.
- Install commands shown in error messages now name the right command and version.
- LoreDocs now states its version history limits correctly. Free keeps 5 versions per document and Pro
  keeps 100, with up to 1 GB of history per vault on Free and 5 GB on Pro. Some messages and docs
  called Pro history unlimited. The limits themselves have not changed.

### Documented

- The Hermes guide now lists the two network requests LoreDocs makes at startup.
- The Quickstart now installs LoreDocs from the Labyrinth Analytics marketplace. The old steps were out
  of date.

## v0.1.37 (2026-12-18)

### Added

- LoreDocs now checks PyPI once at startup and tells you when a newer release
  is out. If your config pins an older version, the message shows the pin to
  change. To turn the check off, set `LOREDOCS_DISABLE_UPDATE_CHECK=1`.
- The fallback script can now link and unlink documents, record a Claude
  Project on a vault, and link LoreConvo sessions to documents, matching the
  MCP tools.

### Changed

- `vault_find_related` now uses keyword co-occurrence and your own links only.
  Automatic similarity-based links are no longer created. To clear old
  similarity links, run `vault_rebuild_index` or the `loredocs-relink-autolinks`
  command.
- Related-document results now show one entry per report family: dated or
  numbered copies of the same report collapse to the newest, so the top
  results cover different subjects. Links you created yourself are unchanged.
- The daily license-revocation check can no longer be turned off. The check
  still sends nothing about you, your license, or your vaults.

### Fixed

- Secret redaction now also catches temporary AWS access key IDs.

## v0.1.36 (2026-11-27)

### Documented

- When the server starts, LoreDocs checks for license revocations by
  downloading a small public list from labyrinthanalyticsconsulting.com (at
  most once a day, in the background). Nothing about you, your license, or
  your vaults is sent. To turn this off, set `LORE_REVOCATION_REFRESH=0`.
  The README now describes this; earlier text said LoreDocs made no other
  network calls.

### Fixed

- `vault_find_related` now returns more relevant results. Documents linked
  by semantic similarity rank above those linked by shared keywords alone,
  and results are capped at 2 per name family so templated siblings no
  longer crowd out genuinely related documents. The tool signature and
  response format are unchanged; only the ordering and selection of
  results improve. To regenerate links under the new rules after upgrade,
  run `vault_rebuild_index` or the `loredocs-relink-autolinks` console
  script.
- `vault_rebuild_index` now also regenerates the automatic document links, so
  links no longer go stale after a rebuild. Links you created yourself are
  kept.
- `vault_update_doc` now stores your content exactly as you send it. A
  trailing newline or leading blank lines are no longer trimmed, so an updated
  document matches what `vault_add_doc` would have stored.
- Refreshing a document from a file with `vault_update_doc(path=...)` now
  refuses a file over the size limit before reading it, instead of loading it
  first. Scanning a spreadsheet for formulas no longer risks using excessive
  memory on a very large or malformed file. The per-document link limit now
  counts links in both directions.
- A directory import now reports a new file that failed to import instead of
  skipping it silently, and database backups are readable only by you.
- Secret redaction now recognises Lore license keys, so a key that appears in
  an error message is hidden along with other credentials.
- Corrected the setting for the optional idle-exit backstop: it is enabled
  only by `LOREDOCS_ENABLE_IDLE_BACKSTOP=1` or `true` in lowercase.

### Improved

- Hybrid search (Pro) gives exact keyword matches more weight than
  meaning-only matches, so results that contain your search terms rank higher.
- Improved license validation.

---

## v0.1.35 (2026-11-20)

### Fixed

- Refresh an imported file with `vault_update_doc(path=...)` while keeping its
  document ID, links and version history. Rich files retain their original
  format and have their searchable text extracted again.
- Directory imports report files that changed on disk. Use
  `vault_import_dir(update_changed=True)` to refresh those documents in place;
  the default reports changes without applying them.
- Rich-format imports keep the file and report extraction failures or empty
  text. XLSX extraction handles multiple worksheets, large cells and sparse
  rows; formula text remains searchable when no cached result is available.
- `AND`, `OR` and `NOT` work in any letter case between search terms.
  Quoted words and phrases stay literal; stray operators are handled as
  literal words.
- Automatic link cleanup now preserves links you mark as manual while cleanup
  is running. It also avoids removing extra automatic links after a concurrent
  change and reports the number actually removed.
- The automatic-link cap counts links created from either product. Relinking
  an existing candidate preserves unrelated links. Pruning validates the
  confirmation path and creates no backup when execution is refused.

- LoreDocs no longer shuts itself down after a day without activity, which
  showed a "stopped running" notice in Claude Desktop. The 24-hour idle exit is
  now off by default; set `LOREDOCS_ENABLE_IDLE_BACKSTOP=1` (or `true`) to turn
  it back on. Any other value, including `0`, leaves it off.
- Marking a LoreConvo session and a LoreDocs document as manually linked now
  upgrades their existing automatic link, whichever product created it, instead
  of leaving a second link alongside it.

### Changed

- **Semantic search now keeps keyword matches (Pro).** `vault_search` with
  `semantic=true` combines keyword matches and meaning-based matches in one
  ranking. Before, turning the option on could drop a document that the
  default keyword search found. Result order for semantic searches will
  change. No rebuild of the semantic index is needed.

## v0.1.34 (2026-11-10)

### Added

- Tools that accept a `session_id` parameter (`vault_update_doc`,
  `vault_link_session`, `vault_get_linked_sessions`) now also accept
  `lore_session_id` as an alias. This works around the remote-devices
  bridge (used by Claude Cowork) which strips arguments named
  `session_id` in transit. If you pass both, they must match. No
  existing call needs to change.

### Fixed

- The LoreDocs plugin for Hermes Agent now starts its MCP server. In
  0.1.33 the catalog plugin installed and showed as enabled, but no
  LoreDocs tools appeared. After updating, `hermes plugins update
  loredocs` gives you all LoreDocs tools in Hermes.
- Pro features in Hermes read your licence from `~/.loredocs/license.json`.
  Hermes does not pass plugin environment variables to MCP servers, so the
  `LOREDOCS_PRO` variable has no effect there. INSTALL.md now says so.
- Vault names are now compared case-insensitively for all languages, not
  just English letters. For example, "Ärzte" and "ärzte" count as the same
  vault name.
- `vault_prune_dangling_links` now stops and explains why if more than half
  of your automatic session links look dangling. That usually means
  LoreDocs is pointed at the wrong LoreConvo database, and pruning would
  delete good links.

## v0.1.33 (2026-11-06)

### Added

- Two new MCP tools for session-link maintenance:
  - `vault_prune_dangling_links` removes cross-product links to LoreConvo
    sessions that no longer exist. Runs in dry-run mode by default; pass
    `execute=True` to delete. A timestamped backup of `loredocs.db` is taken
    before any deletion. Refuses to run if LoreConvo is not installed or its
    sessions table is empty.
  - `vault_trim_overcap_links` trims each document's auto session links to the
    top 500 by similarity score. Run `vault_prune_dangling_links` first so the
    kept 500 are not wasted on links to deleted sessions. Manual links are never
    removed.

### Changed

- `vault_export` now writes to LoreDocs' exports folder (`~/.loredocs/exports/`
  by default, or `$LOREDOCS_ROOT/exports/` when set) instead of the program's
  working directory, and its success message reports the full path. A `~` path
  is refused with a clear error.
- Vault names are now unique regardless of letter case: creating a vault named
  "app" when "App" already exists is refused, and opening a workspace whose
  folder name matches an existing vault (archived or not) creates a
  "name (2)"-style vault instead of failing.
- The fallback script's `--create-vault` now refuses duplicate vault names,
  matching the MCP tools.

### Fixed

- Onboarding no longer fails when an archived vault already holds a name it
  wants to use (for example a "Config" vault); it creates a fresh, uniquely
  named vault instead.

## v0.1.32 (2026-10-28)

### Changed

- LoreDocs now requires Python 3.11 or newer. Python 3.10 is no longer
  supported: the image library LoreDocs depends on dropped it in the release
  that fixes 37 published security advisories.
- Creating a vault with the same name as an existing vault is now refused
  with a clear message, instead of silently creating a second vault with
  that name. Archived vaults keep their names reserved. Opening a workspace
  whose folder name is already a vault creates "name (2)" instead.
- `vault_export` now refuses absolute paths and any path that would land
  outside the server's working directory. Give it a relative directory; see
  INSTALL.md.
- Opening a workspace is refused for system locations: `/etc`, `/usr`
  (including `/usr/local`), `/opt`, `/srv`, `/mnt`, `/media`, `/Volumes`,
  `/root`, `/System`, `/Library`, `/Applications` and everything under
  them. On WSL this includes Windows drives under `/mnt`. Keep workspaces
  under your home directory.
- The fallback script's `--add-doc` now needs the LoreDocs package
  importable by the Python that runs it (`pip install loredocs`). If you
  only use LoreDocs as a Claude plugin, the plugin's own Python is not on
  your PATH, so install the package or use the MCP tools to add documents.

### Added

- Choose which groups of LoreDocs tools your assistant sees. Turn optional
  groups off with the new `configure_tools` tool, the `LOREDOCS_TOOL_GROUPS`
  environment variable, or `tool_groups` in `config.json`. Core tools always
  stay on. Changes take effect after the server restarts.
- `vault_rebuild_index_status` reports how far a semantic index rebuild has
  got, with an accurate document total and time remaining.
- Folder imports keep each file's folder path, and skip configuration files
  by default (set `skip_config_files` to false in `vault_import_dir` to
  import them).
- A one-time maintenance command, `loredocs-relink-autolinks`, rebuilds
  auto-discovered document relationships for vaults created before v0.1.30,
  which may still hold stale links, including links between documents in
  different vaults:

      loredocs-relink-autolinks --dry-run             # preview
      loredocs-relink-autolinks                       # rebuild
      loredocs-relink-autolinks --include-embeddings  # Pro, semantic links too

  It is installed with the `loredocs` package (or run
  `python -m loredocs.commands.relink_autolinks`). Links you created yourself
  are never touched, and running it twice gives the same result. See
  INSTALL.md for the full upgrade note.

### Fixed

- Search: quoted phrases such as `"rental income"` match the phrase again,
  instead of matching the words anywhere in the document. A malformed query
  (an unbalanced quote or parenthesis) now returns a message naming the
  problem.
- Related documents: "find related" puts links you made first, then the
  strongest shared-term matches, then semantic matches, and returns at most
  15. Documents saved through the fallback script are now linked like any
  other document.
- Links you make by hand and auto-discovered links to the same document now
  coexist; adding or removing one no longer affects the other.
- Deleting a document or vault now removes its links and search-index
  entries, so `vault_verify` no longer reports them as dangling.
  `vault_verify` also detects existing dangling links, and no longer reports
  "Missing version numbers" by mistake.
- Moving a document to another vault no longer fails when the target vault
  already links the same documents.
- Semantic index rebuilds repair a document whose extracted text is missing,
  instead of leaving it out of semantic search.
- Session links: a document's linked sessions and a session's linked
  documents now show the same links from both sides. Linking to a LoreConvo
  session that no longer exists is refused, and a single document is capped
  at 500 session links.
- Notion import: toggle (collapsible) content appears inside its section;
  tables no longer leave blank lines; an inline database is shown as a
  placeholder with its name and the command to import it, instead of being
  dropped; uploaded and linked images are labeled differently.
- Running onboarding on a LoreDocs install that already has vaults no longer
  adds a setup vault.
- Importing the same folder twice no longer creates duplicate documents.
- Trailing newlines in added documents are preserved.
- The `loredocs import` command works again with Click 8.3.
- The Hermes plugin manifests now live in `integrations/hermes/`.

## v0.1.31 (2026-10-16)

### Security

- Updated the MCP library (`mcp[cli]`) from 1.28.1 to 1.30.0 to fix
  CVE-2026-59951. The startup compatibility check now expects 1.30.0.

### Improved

- Semantic search loads its embedding model once per process and shares it,
  which cuts memory use and repeat load time.

## v0.1.30 (2026-10-15)

### Added

- LoreDocs now works with Hermes Agent. Add it as an MCP server in
  `~/.hermes/config.yaml` (see INSTALL.md for the entry) and all LoreDocs
  tools are available in your Hermes sessions. The README lists what
  LoreDocs stores and where, and confirms it sends no telemetry.

### Changed

- Related documents are better matched. When LoreDocs links related
  documents automatically, it now compares what the documents actually say
  rather than their titles. Links based on shared terms now stay within a
  single vault and need more terms in common, so you will see fewer, more
  relevant suggestions.
- The install guide for Claude Code and Cowork now uses the public
  Labyrinth Analytics plugin marketplace.

### Fixed

- Automatic related-document links were not created if you keep your
  LoreDocs data somewhere other than the default `~/.loredocs` folder.
- The fallback script now gives a clear error if you ask it to restore
  document version 0 (versions start at 1).

## v0.1.29 (2026-10-07)

### Added

- More of LoreDocs now works without the MCP server. If the MCP server is
  unreachable, the fallback script can find documents related to a given
  document (Pro), build a priority-ranked context load for a vault within a
  token budget, open or create the vault for a workspace folder, import a
  whole folder of files into a vault, and report whether Notion import is
  ready. Each uses the same code the MCP tools use, so results match.

### Changed

- The description shown in the MCP Server Registry is shorter, to fit the
  registry's length limit.

## v0.1.28 (2026-09-24)

### Added

- Document version history and restore now work without the MCP server. If
  the LoreDocs MCP server is unreachable, the fallback script can list a
  document's saved versions and restore any earlier one, and the terminal CLI
  has matching `doc history` and `doc restore` commands. Both use the same
  code the MCP tools use, so results match.
- The package now carries the metadata the official MCP Server Registry
  requires, so LoreDocs can be listed there and installed by MCP clients that
  browse the registry.

### Changed

- License keys for Pro are now delivered automatically within a few minutes of
  checkout. Documentation previously said one business day.

## v0.1.27 (2026-09-15)

### Documentation: correcting the v0.1.26 note on automatic document relationships

The v0.1.26 notes said that rebuilding the semantic index would regenerate
existing automatic relationships at the corrected similarity threshold. That
is not accurate, and the correction matters if you read the original note and
expected a rebuild to clean things up.

Rebuilding the index rebuilds the search index only -- it does not revisit
relationships that have already been recorded. Automatic links created before
v0.1.26 stay exactly as they are.

In practice this is a smaller problem than the original note implied. The
earlier threshold was too permissive rather than too strict, so no
relationship is missing: every link that qualifies under the documented 0.75
minimum is already there. What can remain is a small number of extra links
between documents that are less closely related than the documented minimum.
If one of those shows up in a "related documents" list and you want it gone,
remove it with `vault_unlink_doc`. New links have used the documented
threshold since v0.1.26.

## v0.1.26 (2026-09-08)

### Fixed: a rejected update no longer costs you your document history

When an update to a document was turned away -- because it would have
exceeded the history storage budget, because another process held the
document lock, or because the stored copy had diverged from what was
expected -- the earlier versions of that document had already been deleted
by the time the rejection happened. The update failed and the history went
with it.

Rotation now happens only after the new content has been validated and
written, so a rejected update leaves your previous versions exactly where
they were. The history budget also counts the right thing: it charges the
bytes actually being archived rather than the size of the incoming
replacement, and it credits space that the rotation itself is about to free,
so updates that comfortably fit are no longer refused. If a rotation is
interrupted partway through, it now completes cleanly the next time instead
of leaving the document in a half-rotated state.

### Fixed: viewing a document's history works again

Asking for a document's version history through the MCP tool raised an error
instead of returning anything. It now renders the full result -- the list of
versions, any divergence between them, and how much history is being
retained.

### Fixed: clearing a document's content is saved as a version

Updating a document to empty text is now treated as a real edit: the content
clears and the previous version is kept in history, so you can get it back.
Leaving the content field out of an update still means "don't touch the
content", as before.

### Fixed: loading context twice in a row respects settings you changed in between

Repeated context-loading calls were served from a cache that ignored the
selection settings and token limits you passed, so changing them had no
effect on the second call, and the report of which documents had been left
out could disagree with what was actually loaded. The cache now accounts for
those settings, and reconsiders every eligible document each time, so what
you asked for is what you get and the omission report matches it.

### Fixed: Notion imports no longer stop partway through

Importing from Notion silently dropped content past the first page of
results -- both for a page's own blocks and for blocks nested inside them --
so large pages arrived incomplete with nothing to indicate anything was
missing. Pagination is now followed to the end.

Importing with a page limit also lost track of which pages remained, so
there was no way to continue where you left off. The remaining page IDs are
now retained in order, including when the import stops because it reached
the end of the workspace and when databases are still pending. A malformed
or looping cursor from Notion now fails with an explicit error rather than
importing partial content quietly.

### Fixed: semantic search stops returning documents you have cleared

Clearing a document's content left its old text in the semantic index, so
searches kept matching and returning it. Blank content now removes the stale
entries, and rebuilding an index that has nothing to index clears it rather
than leaving the previous contents in place.

### Fixed: automatically discovered relationships now meet the documented similarity bar

Auto-discovered related documents were being linked at a weaker similarity
than the documented 0.75 minimum, so the "related documents" list included
pairs that were not meaningfully related. New links now apply the documented
threshold.

This governs links created from now on. Relationship records already stored
do not retain the scores needed to identify which of them fell below the
corrected bar, so existing weak links are not removed automatically -- a
rebuild will regenerate them at the correct threshold.

### Documentation: what "portable data" actually means

The description of LoreDocs storage promised more portability than it
delivered, implying a single file could be moved on its own. It now
distinguishes the SQLite metadata and keyword index from your vault's
content and version history, and states that moving your data means moving
the complete data directory.

## v0.1.25 (2026-09-05)

### Added: the fallback script can now do semantic search and fetch a single document, and follows a documented contract

If the LoreDocs MCP server is unreachable, the fallback command-line script
(`query_loredocs.py`) can now run a semantic search (Pro) and fetch one
document's full content by ID, matching what the MCP tools already do. If
you set `LOREDOCS_ROOT` to point the fallback at a specific vault location
and that location doesn't actually contain your data, the fallback now
stops with a clear error instead of silently searching somewhere else. See
`FALLBACK_CONTRACT.md` in the LoreDocs install for exactly what the
fallback guarantees and how it's kept in sync with the MCP server.

### Documentation: Pro license key issuance

The README and install docs now set expectations for how you receive your
Pro license key after checkout.

## v0.1.24 (2026-09-01)

### Fixed: Notion imports keep their structure

Imported Notion pages were losing all of their structure -- headings,
bullet and numbered lists, to-do checkboxes, and code blocks all arrived as
one flat wall of text, and quotes, callouts, and collapsible sections were
dropped entirely. Imports now preserve headings at the right level, list
markers, checked/unchecked to-do state, fenced code blocks with their
language, quotes, callouts, and toggles.

### Added: search tells you when its index is incomplete

Semantic search draws on an index that is built separately from your
documents. If that index falls behind -- most commonly because documents
were added while you were on the Free tier, where the index is not
maintained -- searches kept returning confident results drawn from only the
part of your library that had been indexed. Nothing indicated that anything
was missing.

Searches now report their own coverage. When the index holds fewer documents
than your vault does, results carry a warning naming the counts (for
example, "covers 3 of 5 indexable documents in this scope") and telling you
to run a rebuild. Documents with no extractable text are not counted against
coverage, so an image-only file will not produce a warning that never goes
away.

You can also check the index without running a search: on Pro,
`vault_tier_status` now reports how many documents are indexed, how many are
indexable, and whether the two are in sync.

### Fixed: semantic index rebuilds are safer and show progress

Rebuilding the semantic search index used to delete the existing index
first, so an interrupted rebuild could leave search empty. The rebuild now
builds the new index in the background and swaps it in only when complete --
an interruption leaves your previous index untouched. Rebuilds also report
progress as they go instead of sitting silent for a long time, and
auto-discovered related documents now search within the right vault.

## v0.1.23 (2026-08-30)

### Fixed: Updating a document with nothing to change no longer marks it as edited

Calling an update with only a document ID -- no new content, name, tags,
category, priority, or notes -- still stamped the document with a fresh
"last modified" time even though nothing about it had changed. Documents
that had only ever been read looked freshly edited, and that showed up as
phantom conflicts when syncing a vault between machines. An update with
nothing to change now leaves the document exactly as it was and returns it
unchanged.

### Fixed: A misspelled parameter is now reported instead of silently ignored

Passing an unrecognized parameter name to a document update -- a typo, or a
field that does not exist -- used to be accepted and quietly discarded. The
call reported success while doing nothing at all, which is the hardest kind
of failure to notice. Unrecognized parameters are now rejected with an error
that names the offending parameter, so a typo surfaces immediately.

## v0.1.22 (2026-08-16)

### Fixed: Server info now reports the right version and install type on a development install

`get_server_info` (the diagnostic tool for checking what's actually running)
now tells you whether you're on a normal install or a development one, and
reports the live version number correctly in both cases -- it previously only
knew how to find that information in one specific development layout and
returned nothing usable in the more common one. Also fixed a bug where the
tool's internal version check could read from LoreConvo's code instead of
LoreDocs' own when both products were installed together.

## v0.1.21 (2026-08-10)

### New: Version-storage integrity

LoreDocs now guarantees that a crash, disk-full, or power loss can never
destroy or corrupt a version already on disk. Every mutation uses atomic
write ordering (temp + rename), and an intent journal enables hash-guarded
crash recovery.

**Five-source version allocator.** Version numbers are monotonically
increasing across content files, per-version metadata sidecars, the DB
counter, a reset marker, and a highwater mark. A backup/restore that rolls
back multiple sources together is caught and reported.

**Per-version metadata.** Each version now has a `history/v{N}.meta.json`
sidecar recording the save time, author, session ID, change note, and
operation type. These are display-only -- no code branches on them.

**Divergence detection.** History loss, jump, rollback, and holes are
detected. Writes refuse on divergence; reads proceed with a `divergence`
field flagging the issue. Use `vault_verify` to diagnose and repair.

**Retention rotation fixed.** Free-tier version cap (5) now rotates
correctly: the oldest version is removed and its sidecar kept as a
tombstone. Version numbers are never renumbered or reissued. Pro tier
retains 100 versions by default.

**New tool: `vault_verify`.** Reports integrity issues per document:
stale journals, recovery orphans, missing/invalid sidecars, version count
drift, divergence, unrecognized files, and permissions advisories. With
`repair=True`, performs additive-only repairs (never deletes content).
Use `vault_verify --pre-upgrade` before upgrading to check for legacy
vault anomalies.

**Restore works across extension changes.** `vault_doc_restore` now
resolves version files by globbing instead of assuming the current
extension, so you can restore a version written before an extension change.

**`metadata.json` is now live.** Previously written once and never updated,
it is now regenerated on every document update. It is strictly derived
from the SQLite database -- do not edit it directly.

**Provenance tracking.** `vault_update_doc` now accepts optional `author`,
`session_id`, and `note` parameters, stored in the version's metadata
sidecar.

### New: Supported substrate table

README.md and INSTALL.md now document which filesystem substrates are
supported (local disk) vs best-effort (cloud-sync, network mounts, WSL).
A one-time warning is emitted when a vault root is under a known
cloud-sync directory.

### Mixed-version client warning

Sharing `~/.loredocs` between pre-0.1.18 and 0.1.21+ clients is
unsupported. The older client does not take the per-document lock and
retains the pre-fix version-write bug.

---

## v0.1.20 (2026-08-09)

### New: Clear your Pro license from the bundled fallback CLI

```
python -m loredocs.cli license clear
```

Removes the stored Pro license key from this machine. If you have suite-wide
Pro shared with LoreConvo, add `--suite` to clear it from both. The command
reports anything it could not clear rather than failing quietly.

This is part of the bundled fallback CLI, which is there for when the MCP
server is not available. Invoke it with `python -m loredocs.cli` -- the
`loredocs` command itself starts the MCP server, not the CLI. (The separate
`loredocs-cli` package is a different product and does not include this
command.) LoreConvo v0.10.0 gained the matching
`python -m loreconvo.cli license clear`.

### Fixed: Diagnostic messages pointed at commands that do not run

Several messages told you to run `loredocs check-notion`, `loredocs ui`, or
`python3 -m loredocs set-notion-token`. None of those work: `loredocs` is the
MCP server entry point, and the package has no `__main__`, so the second form
errors with "cannot be directly executed". All now give the working form,
`python -m loredocs.cli <command>`.

### Fixed: Security update

Updated the `cryptography` dependency from 49.0.0 to 50.0.0 to pick up a fix
for CVE-2026-69247.

## v0.1.19 (2026-08-04)

### Added: Import from Notion

A new `vault_import_notion` MCP tool (and matching `loredocs import notion` CLI
command) imports Notion pages and databases into a vault. This is an
import-once-and-own model: pages are fetched and stored as LoreDocs documents
at import time, and there is no live sync -- changes made in Notion afterward
do not propagate automatically. Large imports are resumable from a checkpoint
file if interrupted partway through. Requires a Notion integration token,
which can be stored securely in your OS keychain with `loredocs
set-notion-token` (and removed with `clear-notion-token`); `loredocs
check-notion` reports whether your setup is ready to import.

### Changed: Safer startup and logging for the optional admin cap tools

If you run LoreDocs with `LOREDOCS_ENABLE_CAP_TOOLS=1` (the optional admin
tooling, off by default), the server now refuses to start if the required
admin token is missing or weak, instead of running with that protection
silently absent. The admin token is also now redacted from any logging path.
Separately, the schema migration that added per-vault injection caps is more
defensive: it detects and hard-fails on a half-migrated database (documented
in the new `TROUBLESHOOTING.md`) rather than risking silent data corruption.
None of this changes default `vault_inject`/`vault_prime`/`vault_inject_by_tag`
behavior for the normal (non-admin-tooling) usage path.

### Fixed: Free-tier upgrade messages now link to a working checkout page

Hitting a Free-tier limit, or calling `get_tier`/`get_license_tier`, used to
point you at a bare domain or an email address instead of a working upgrade
link. Both now link directly to the Stripe checkout page, and a bug that
silently dropped the upgrade link from three tier-limit error messages is
fixed.

## v0.1.18 (2026-07-31)

### Changed: Tool output format change -- recalled-content trust boundary

`vault_inject`, `vault_prime`, and `vault_inject_by_tag` now wrap the
returned document text in an explicit untrusted-data delimiter (HTML
comment, with a per-call nonce) before returning it, with a provenance
line per document ("vault doc -- unverified authorship", identical
regardless of the document's `priority`).

This is a framing/boundary-integrity fix (SH-13436), not a claim to solve
prompt injection. The injected text format has never been a documented,
stable contract for these tools; any external tooling parsing it
structurally should expect this and future format changes.

## v0.1.17 (2026-07-28)

### Fixed: Idle-watchdog now releases resources cleanly instead of killing the server

The idle-watchdog timeout (30 minutes with no MCP messages) would force-exit the
stdio server process when the timeout fired. Some clients (Claude Desktop, early
Claude Code versions) park stdio servers open while they're idle instead of
closing the pipe when they're done, causing the process to stay open, lock the
database, and leak system resources.

Starting in v0.1.17, the watchdog closes its database connection and drops its
cached Lance semantic-search index, then returns cleanly instead of exiting the
process. The server stays parked, but releases the resources it was holding.
Clients that do close the pipe promptly are not affected. Clients that park the
connection will now stay stable and will not block other Claude instances from
accessing the database.

If you were using the workaround environment variable `LOREDOCS_IDLE_TIMEOUT=86400`
(1 day) to avoid the server exit, you can remove it — the fix handles the timeout
without needing a workaround.

## v0.1.16 (2026-07-26)

### Installs and updates now work the way you would expect

LoreDocs used to run from a Python virtual environment created in the source
tree, or from `uvx loredocs@latest`. Neither pinned what actually ran: `@latest`
resolves against a cache that can be stale, so a server could keep running an
old version indefinitely, and the venv's interpreter is a symlink to a system
Python that breaks if that Python is upgraded or removed.

The plugin now ships a configuration pinned to an exact version, and the server
runs through `uvx` with its own managed Python. Installing or updating the
plugin is what changes your version, and nothing else does. There is no virtual
environment to create, break, or repair.

Leftover packages from an older pip install are harmless and can be ignored.

### Fixed: semantic search and index rebuild were broken for Pro users

`vault_search` with `semantic=true` and `vault_rebuild_index` both failed
outright for anyone on Pro, returning an internal error instead of results.
This affected every Pro user of those two tools and had been present since
v0.1.4. Both work now.

If you are on Pro and semantic search has never returned anything useful, this
is why. Run `vault_rebuild_index` once after upgrading (see below) and it will
start working.

### Fixed: diagnostics no longer hide the reason for a failure

`get_server_info` and the `loredocs-compat-check` command reported that
something was wrong without saying what: the underlying error text was being
discarded. It is now included in the output. A missing `packaging` dependency
was also causing the compatibility check to disable itself silently; that
dependency is now declared, so the check runs and reports a real version.

### One install, every tier: semantic search now works out of the box

Semantic search used to be a separate install step. It needed the `[pro]`
extra, which pulled in PyTorch: a large download, a second environment to keep
up to date, and a common source of "why isn't semantic search working?"

Semantic search now ships in the standard install. The same embedding model as
before (BAAI/bge-small-en-v1.5) runs on ONNX Runtime instead of PyTorch, which
is roughly a third of the download size. There is one install path and one
environment for everyone. Pro is now purely a license flag: nothing extra to
install to unlock it.

`pip install loredocs[pro]` still works and is now equivalent to a plain
install, so existing scripts do not break.

**Recommended one-time step:** run `vault_rebuild_index` after upgrading. The
new runtime produces very slightly different vectors than the old one, so an
index built before this release will gradually drift out of step with documents
added afterwards. Rebuilding brings everything back onto the same footing.
Keyword search is unaffected and needs nothing.

The first semantic search after upgrading downloads the model (about 90MB) and
may take a minute. After that it is cached.

### Updated: MCP SDK

The bundled MCP SDK moves to 1.28.1, which carries fixes for three advisories in
the versions LoreDocs previously pinned (CVE-2026-52870, CVE-2026-52869,
CVE-2026-59950). None of them could affect LoreDocs: all three concern network
transports and a multi-client task feature that LoreDocs does not use, since it
runs over stdio as a single-client local server. The update means a security
scan of your install comes back clean.

## v0.1.15

### Improved: free-tier saves no longer fail at the version-history cap

On the free tier, saving a document that had already reached its version-history
limit used to fail. Now the save always succeeds: LoreDocs removes the oldest
stored version to make room, keeps your latest change, and returns a note that a
version was rotated out. Your current document is never lost. Upgrade to Pro for
unlimited version history.

### Docs: accurate MCP tool listing

The documentation now lists the correct number of MCP tools LoreDocs provides
(46, previously shown as 42), including several that were already available but
missing from the reference, such as previewing the token cost of a vault
injection before spending context on it and reporting the server's injection
capabilities. This part of the release updates documentation only; nothing
changes in how LoreDocs runs.

---

## v0.1.14

### Added: Durable Pro license persistence

Your Pro license is now stored durably in a per-user file
(`~/.loredocs/license.json`, owner-only permissions) instead of depending on an
environment variable being present in every shell. Once activated, Pro persists
across restarts and new sessions. The license is resolved in a stable order: an
environment variable takes precedence, then the file store, and a key supplied
via the environment is written through to the file store automatically so it
survives after the variable goes away. A short grace-period cache keeps Pro
working through brief license-validation outages.

Legacy installs that were granting Pro from an unverified local tier flag now
get a bounded 30-day grace window instead of indefinite access; after that a
verified key is required. (SH-13079)

### Bug Fixes

- **Fixed a false MCP compatibility warning.** The startup compatibility guard
  compared against the wrong pinned version (1.27.0 vs the 1.27.2 constant),
  which could surface a spurious version-mismatch warning on load. The pin and
  the constant now agree. (SH-12969)

---

## v0.1.13

### Security

- **Updated click to 8.3.3 (CVE-2026-7246).** Bumped the `click` dependency
  from 8.3.1 to 8.3.3 to pick up the fix for CVE-2026-7246. No functional or
  API changes; this is a security-only patch release.

---

## v0.1.12

### Bug Fixes

- **Cross-product linking to LoreConvo now works.** Database discovery used a
  single default filename convention (`~/.{product}/{product}.db`) for every
  product, which is correct for LoreDocs (`loredocs.db`) but wrong for LoreConvo
  (which uses `sessions.db`). As a result, every cross-product linking tool
  silently reported "Cross-product linking unavailable" on real installs. Fixed.
  (SH-12757)

- **Stale auto-discovered links are cleaned up automatically.** If a document's
  embedding model changes between saves, cross-product links (LoreDocs <->
  LoreConvo) auto-discovered under the old model are now removed before fresh
  links are written, instead of accumulating alongside them. Manually created
  links are unaffected. (SH-10784)

---

## v0.1.11

### New Features

- **Token-budget injection tools.** `vault_inject`, `vault_prime`, and `vault_inject_by_tag`
  now accept `max_tokens`, `safety_factor`, `cap_behavior`, `session_token`, and
  `max_single_doc_tokens` parameters. Documents are ranked by FTS5 relevance and priority,
  then packed greedily within an effective token cap (`max_tokens * safety_factor`). The
  default cap is 100,000 tokens (configurable via `LOREDOCS_INJECTION_DEFAULT_CAP_TOKENS`).
  Use `cap_behavior="strict"` to error rather than truncate; default is `"best_effort"`.
  (SH-12014 / SH-11800)

- **Per-session injection cache.** Each call to an injection tool with a `session_token`
  uses an in-process LRU cache so repeated calls with the same parameters return
  instantly. Cache entries are invalidated whenever a document in the vault is updated.
  Disabled automatically in multi-worker deployments.

- **Token estimation preview.** New `vault_estimate_tokens` tool shows the estimated
  token count for each document in a vault before you inject, helping you choose a
  suitable `max_tokens` budget. Uses tiktoken (if installed via `loredocs[token-count]`)
  or a char-based fallback.

- **Vault-level injection cap.** New `vault_get_injection_cap` and (admin-gated)
  `vault_set_injection_cap` tools let operators store a per-vault default token cap
  that applies to all injection calls for that vault. Admin operations require
  `LOREDOCS_ENABLE_CAP_TOOLS=1` and a strong `LOREDOCS_ADMIN_TOKEN`.

- **Session token helper.** New `vault_get_session_token` tool returns a UUID to use
  as the `session_token` parameter across injection calls, enabling cache scoping.

- **Server capabilities report.** New `vault_get_server_capabilities` tool reports
  the active token estimator, session cache state, cap settings, and admin token
  configuration.

### Optional dependency

- `loredocs[token-count]` installs `tiktoken==0.7.0` for improved token estimation
  accuracy (+-15% vs +-50% for the char-based fallback).

---

## v0.1.10

### Security

- **Dependency security updates.** `cryptography` is upgraded from 46.0.7 to 49.0.0,
  clearing an OpenSSL advisory (GHSA-537c-gmf6-5ccf). `starlette` is now pinned to
  1.3.1, which clears five advisories. All runtime dependencies are exact-pinned.

### Bug Fixes

- **MCP tools accept flat arguments correctly.** Several LoreDocs MCP tools required a
  nested `{"params": {...}}` wrapper and rejected the flat arguments some clients send.
  Tool signatures are now explicit, so flat arguments work as expected. (SH-11722)

### Reliability

- **WAL journal-mode guardrail.** LoreDocs now detects and refuses to mix SQLite
  journal modes on the same database, avoiding a class of "database is locked" and
  integrity errors. In-memory databases (which cannot use WAL) are exempt.

### Packaging

- License metadata migrated to SPDX form (`BUSL-1.1`).

---

## v0.1.9

Internal packaging release: prepared plugin metadata for the MCP plugin registry
submission (supersedes the brief 0.1.8 packaging build). No user-facing functional
changes.

---

## 2026-05-28 -- v0.1.7

### New Features

- **Cross-product session linking with LoreConvo (Pro).** LoreDocs Pro can now discover and display the LoreConvo sessions most relevant to any vault document, and vice versa. When you save a session in LoreConvo or add a document in LoreDocs, the two products automatically compare content and link the most similar items. Three new MCP tools support this workflow: `vault_link_session` (manually link a session to a document), `vault_get_session_links` (see which sessions relate to a document), and `vault_get_linked_sessions` (see which documents relate to a session). Requires both LoreConvo Pro and LoreDocs Pro to be installed. Cross-product linking can be disabled per-vault via opt-out.

---

## 2026-05-25 -- v0.1.6

### Bug Fixes

- **Upgrading to v0.1.5 could prevent the server from starting if your vault had auto-discovered related-document links.** The v0.1.5 schema migration introduced a UNIQUE constraint on `doc_links` but applied it before deduplicating the pre-existing rows, so vaults that already had keyword co-occurrence links (added in v0.1.2) crashed with a SQLite integrity error on startup. The migration now runs the dedupe pass first and covers all auto-generated link types, not just embedding links. If you hit the v0.1.5 crash, upgrading to v0.1.6 resolves it automatically -- no manual cleanup needed.

---

## 2026-05-22 -- v0.1.5

### New Features

- **Auto-discovered embedding-based document relationships for Pro users.** LoreDocs Pro now builds `auto:embedding` links between documents whose semantic embeddings are similar above a configurable threshold, in addition to the keyword co-occurrence links from v0.1.2. Surfaced through `vault_find_related`. (SH-10529 Phase 2a)

---

## 2026-05-16 -- v0.1.4

### New Features

- **Open any project folder as a vault with `vault_open_workspace`.** You can now point LoreDocs at a directory on your filesystem and it will automatically create or locate the vault associated with that workspace. This makes it easier to work across multiple projects: instead of managing vault names manually, tell LoreDocs where your project lives and it handles the mapping. The workspace path is stored so future sessions in the same directory pick up the right vault automatically.

---

## 2026-05-15 -- v0.1.3

### New Features

- **Semantic search for Pro users.** LoreDocs Pro now supports hybrid semantic search: documents are indexed using BGE-small embeddings in a chunk-aware LanceDB index, and searched using a combination of vector similarity and BM25 full-text with RRF fusion. Documents are split at paragraph boundaries (up to 256 tokens per chunk) before indexing, so a query for a specific concept finds the right document even if that concept only appears in one section. If the semantic index is not available, search falls back to FTS5 automatically. Install with `pip install loredocs[pro]` to enable.

- **`vault_rebuild_index` tool.** Build or rebuild the semantic search index on demand. Run this after installing the Pro dependencies for the first time, or after importing a large batch of documents that were added before Pro was enabled. Progress is logged so you can see which documents are being indexed.

---

## 2026-05-14 -- v0.1.2

### New Features

- **LoreDocs now automatically discovers related documents.** When you save or update a document, LoreDocs analyzes keyword co-occurrence across your vault to identify documents that are topically related. The `vault_find_related` tool surfaces these connections without any manual linking required -- useful for discovering relevant context you might have forgotten was there.

- **`vault_import_dir` now imports entire directory trees recursively.** Previously, `vault_import_dir` only imported files directly inside the specified folder. It now traverses subdirectories, so you can point it at the root of a project and import your entire documentation tree in one operation. Files with YAML frontmatter (such as Obsidian notes or Jekyll posts) have their `tags` field extracted automatically and applied to the imported document.

---

## 2026-04-18

### Bug Fixes

- **Vault and document info no longer crashes when tags contain commas.** If a vault or document was saved with tags in the older comma-separated format (for example, `"python,sqlite"` instead of a proper list), running `query_loredocs.py --info` would crash with a parse error. This is now fixed. Both the new JSON list format and the legacy comma-separated format are handled automatically.

### New Features

- **One-time tag migration utility for legacy data.** If you have vaults or documents with comma-separated tags from an older version of LoreDocs, you can now convert them to the current format in one step. Run the admin script with the `--migrate-tags` flag:

  ```
  python ron_skills/loredocs/scripts/query_loredocs.py --migrate-tags
  ```

  The script reports how many tags it converted. You only need to run this once if you used LoreDocs before the tag format was standardized. New installs are not affected.

### Improvements

- **Search index stays in sync when you update or delete documents.** Previously, if a document was updated or deleted outside of normal LoreDocs usage (for example, by a direct database write or a future sync tool), the internal search index could silently fall out of date -- meaning searches might return stale results or results for documents that no longer exist. LoreDocs now uses database-level triggers to keep the search index consistent whenever a document changes, matching the approach already used by LoreConvo. This is an internal reliability improvement and is transparent to all users.

---

## 2026-04-13

### Improvements

- **Bulk tagging is now faster and more reliable.** When you tag multiple documents at once using `vault_bulk_tag`, LoreDocs now applies all changes in a single database transaction instead of opening and committing one transaction per document. This makes bulk operations noticeably faster when tagging large sets of documents and ensures that all changes succeed or fail together -- no partial updates if something goes wrong mid-operation.

- **Faster document link lookups.** A new database index speeds up queries that follow document-to-document links. If your vault has many linked documents, operations like `vault_find_related` now return faster.

---

## 2026-04-08

### Bug Fixes

- **Vault queries now work reliably in Cowork.** Previously, when running inside a Cowork VM, the fallback query script (`query_loredocs.py`) could look for your vault database in a temporary directory that disappears when the VM ends -- meaning queries returned no results even though your vaults existed on your Mac. The script now checks your persistent mounted data path first and only falls back to the local VM directory if no persistent path is found. If you have been running agents in Cowork and queries seemed to return nothing, update to this version to resolve it.

---

## 2026-04-06

### Bug Fixes

- **`cryptography` package is now a listed dependency.** Pro license key validation requires the `cryptography` package. Previously it was accidentally missing from the dependency list, which meant a fresh `pip install` could fail to validate your license key with a "module not found" error. This is now fixed -- the package installs automatically. The workaround noted in the 2026-04-03 known issues section is no longer needed.

- **License validation hardened against edge case.** An edge case was fixed where the developer bypass could theoretically be triggered when the `LOREDOCS_PRO` environment variable was set but empty. Free-tier users were not affected. Pro users are not affected. This only closed a gap in internal test environments.

- **Hook scripts now work after a fresh install.** Same fix as LoreConvo: the install script now sets correct execute permissions on the SessionStart and SessionEnd hook scripts. Auto-save and auto-load now work correctly after cloning and running `install.sh`.

---

## 2026-04-03

### New Features

- **License key validation for Pro tier.** Pro access now uses Ed25519-signed license keys instead of a simple environment variable. Free users are unaffected. If you have a license key, set it as your `LOREDOCS_PRO` environment variable and LoreDocs validates it locally (no internet needed).

### Improvements

- **Plugin defaults fixed.** The public plugin `.mcp.json` now ships with an empty `LOREDOCS_PRO` value (not "1"), so new users start on the free tier as intended.

### Known Issues

- **SEC-014 (resolved in 2026-04-06):** The `cryptography` package was missing from pyproject.toml dependencies, which could cause Pro license validation to fail on fresh installs. Fixed. No workaround needed -- reinstall with `bash install.sh` to get the corrected dependencies.

---

## 2026-04-01

### Improvements

- **README and documentation updates.** Cleaned up references to the old "ProjectVault" name. All user-facing docs now consistently use "LoreDocs."

- **Plugin onboarding UX.** Improved first-run experience for new plugin installs.

---

## 2026-03-31

### New Features

- **BSL 1.1 license.** LoreDocs is now licensed under the Business Source License 1.1. Free for personal and non-commercial use (up to 3 vaults). Converts to Apache 2.0 on 2030-03-31.

- **3-vault free tier enforcement.** Free accounts can create up to 3 vaults. After that, `vault_create` returns a friendly message explaining how to upgrade. Existing vaults are never deleted.

- **Tier management tools.** Two new MCP tools: `vault_tier_status` (check your tier and usage) and `vault_set_tier` (activate Pro with a license key).

---

## 2026-03-29

### Improvements

- **Dependency pinning.** All dependencies are now pinned to exact versions in `requirements-lock.txt` for reproducible installs.

- **Security hardening.** Improved path traversal protections, database discovery restrictions, log PII masking, file size limits, and FTS5 input validation.

---

## 2026-03-25

### New Features

- **Renamed from ProjectVault to LoreDocs.** The product has a new name. All tool names, database paths, and documentation have been updated. If you were using ProjectVault, your existing data at `~/.loredocs/` is preserved.

---

## Earlier Releases

LoreDocs v0.1.0 established the core architecture: SQLite+FTS5 storage, 36 MCP tools for vault and document management, file import/export, full-text search, version history, tagging, and context injection.
