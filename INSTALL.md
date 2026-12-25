# LoreDocs Installation Guide

**LoreDocs** gives you a searchable, organized, version-tracked knowledge base for your AI projects. Works with Claude Code, Cowork, Cursor, OpenAI Codex, and Hermes Agent.

---

## Prerequisites

- **uv** (which provides `uvx`) -- this is the only thing you need to install
- One of: Claude Code, Cowork, Cursor, OpenAI Codex, or Hermes Agent installed

LoreDocs runs through `uvx`, which downloads a pinned copy of the server and
manages its own Python. You do not need to create a virtual environment, and you
do not need a particular system Python.

Install uv if you do not have it: https://docs.astral.sh/uv/getting-started/installation/

Check it is available:

```bash
uvx --version
```

If that prints a version, you are good to go.

---

## Option A: Install for Hermes Agent

### Method 1: Install via Hermes Catalog Plugin (Recommended)

Install LoreDocs directly from the Hermes catalog:

```bash
hermes plugins install loredocs
```

Verify the installation:

```bash
hermes mcp list | grep loredocs
```

If LoreDocs appears in the list, restart Hermes Agent and the tools will be available in your next session.

#### Pro License Key Setup

If you have a Pro license, place it in a local license file:

```bash
~/.loredocs/license.json
```

Then restart Hermes Agent to apply it.

### Method 2: Manual YAML Configuration

Alternatively, add LoreDocs as an MCP server in Hermes by editing `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  loredocs:
    command: uvx
    args:
      - loredocs==<version>
    enabled: true
    env:
      LOREDOCS_PRO: your-license-key
```

Replace `<version>` with the version you want to pin to and `your-license-key` with your Pro license key. Omit the `LOREDOCS_PRO` line if you are using the free tier. There is no install path to substitute -- uvx resolves the package itself.

Restart Hermes Agent after saving the file. LoreDocs MCP tools will be available in the next Hermes session.

#### Important: Do Not Enable Both Methods

Do **not** enable both the catalog plugin (Method 1) and the manual YAML configuration (Method 2) at the same time. This creates a duplicate MCP server and may cause connection issues. Use one method or the other.

**Long tool calls.** By default Hermes reaches MCP tools through its tool-search bridge. With some models, a call carrying long multi-line text, such as a document body for `vault_add_doc`, fails with `tool_call 'calls' is not valid JSON`. The model writes raw line breaks inside the call and Hermes rejects them (Hermes issues #119640 and #122711). The model may then retry with shorter, one-line content, so the document is saved with less detail. To avoid this, turn tool search off in `~/.hermes/config.yaml`:

```yaml
tools:
  tool_search:
    enabled: "off"
```

With tool search off, Hermes sends every tool definition to the model on each turn, which uses more of the context window.

---

## Option B: Install for Cowork or Claude Code

Add the Labyrinth Analytics plugin marketplace, then install LoreDocs from it:

```
/plugin marketplace add labyrinth-analytics/claude-plugins
/plugin install loredocs@labyrinth-analytics-claude-plugins
```

> **Installed from the claude-community marketplace before?** That marketplace is retired by Anthropic, so reinstall LoreDocs from the Labyrinth Analytics marketplace above.
>
> **Sessions that authenticate with an environment token or `apiKeyHelper`** do not load account-synced plugins (the `<name>@synced` form from claude.ai/plugins, Claude Code 2.1.273+ with a Claude account sign-in). In those sessions, install from the Labyrinth Analytics marketplace above, or run LoreDocs with uvx: see [Connecting to Claude Code](#connecting-to-claude-code-for-option-bc-installs).

Then restart Claude Code or Cowork. LoreDocs MCP tools will be available in your next session.

### Plugin settings: Pro license key and Notion token

The plugin has two optional settings. Leave both empty to use the Free tier without Notion import.

| Setting | What it is for |
|---------|----------------|
| **LoreDocs Pro license key** | Unlocks Pro features |
| **Notion integration token** | Turns on importing directly from Notion |

To fill them in from Claude Code:

1. Type `/plugin` and open the **Installed** tab.
2. Select **loredocs**, then **Configure options**.
3. Paste the values you need and save.
4. Restart Claude Code.

Both values are marked sensitive, so Claude Code keeps them in its credential store, not in
`settings.json`. To see which ones are set without showing their values, run:

```bash
claude plugin configure loredocs@labyrinth-analytics-claude-plugins
```

The plugin reads the Notion token only from this setting. It does not read a token from your
environment or your system keychain. The `LOREDOCS_PRO` steps later in this guide are for
installs that do not use the plugin.

---

## Option C: Developer Install

Clone the repo and run the one-command installer:

```bash
git clone https://github.com/labyrinth-analytics/loredocs.git
cd loredocs
bash install.sh
```

The installer will:
1. Check that `uv` is available (nothing is pip-installed)
2. Install the LoreDocs package and all dependencies
3. Verify the entry point binary was created
4. Create the database directory at `~/.loredocs/`

You should see output ending with `Installation complete!`.

### Manual install (if you prefer):

```bash
uv run --with . loredocs
```

---

## Connecting to Claude Code (for Option B/C installs)

After installation, register LoreDocs with Claude Code using the `claude mcp add` command:

```bash
claude mcp add --scope user \
  "--env=LOREDOCS_PRO=<your-license-key>" \
  loredocs -- \
  uvx loredocs==<version>
```

Replace `<version>` with the version you want to pin to (for example `0.1.15`). There is no path to substitute: uvx resolves the package itself.

The `--env=LOREDOCS_PRO=<your-license-key>` flag is optional -- omit it if you are using the free tier. The `--scope user` flag registers LoreDocs for all Claude Code sessions (not just the current project).

> **Why `claude mcp add` instead of editing settings.json?** Claude Code reads
> user-level MCP servers from `~/.claude.json`, managed by `claude mcp add --scope user`.
> Adding `mcpServers` entries to `~/.claude/settings.json` is silently ignored --
> the server will not load. (GitHub issue #4976.)

### Environment variables

| Variable | What it is for | How to set it |
|----------|---------------|--------------|
| `LOREDOCS_PRO` | Your Pro license key (optional) | `--env=LOREDOCS_PRO=<key>` in the `claude mcp add` command |

If `LOREDOCS_PRO` is not set, LoreDocs runs on the free tier (limited vaults and documents). To upgrade, use the Pro link in README.md; your license key is emailed automatically to your checkout address, usually within a few minutes.

### Verify the connection

After running `claude mcp add`, restart Claude Code. Run the `/mcp` command to verify
LoreDocs is connected. You should see `loredocs` listed with a green status.

---

## Connecting to Cursor IDE

Cursor uses the same MCP protocol as Claude Code. Configure it by creating a `.cursor/mcp.json` file in your project root:

```json
{
  "mcpServers": {
    "loredocs": {
      "command": "uvx",
      "args": ["loredocs==<version>"],
      "env": {
        "LOREDOCS_PRO": "your-license-key"
      }
    }
  }
}
```

Or copy `.mcp.json` as `.cursor/mcp.json` if you already have a working Claude Code setup.

Restart Cursor after adding the configuration. LoreDocs MCP tools will be available in the next Cursor session.

---

## Connecting to OpenAI Codex

Codex uses a TOML config file at `~/.codex/config.toml`. Add a `[mcp_servers.loredocs]` section:

```toml
[mcp_servers.loredocs]
command = "uvx"
args = ["loredocs==<version>"]

[mcp_servers.loredocs.env]
CODEX_HOME = "/Users/your-username/.codex"  # Required by Codex to locate its own config when running MCP servers as subprocesses
LOREDOCS_PRO = "your-license-key"
```

Replace `<version>` with the version you want to pin to, `your-username` with your macOS username, and `your-license-key` with your Pro license key. Omit the `LOREDOCS_PRO` line if you are using the free tier. There is no install path to substitute -- uvx resolves the package itself.

**macOS note:** `~/.Codex/config.toml` (capital C) resolves to the same location on a case-insensitive filesystem. The canonical path is lowercase `~/.codex/config.toml`.

Restart Codex after saving the file. LoreDocs MCP tools will be available in the next Codex session.

---

## Claude Desktop (Chat and Home): install the plugin so skills load

Claude Desktop is the standalone desktop app (Cmd+Space, search "Claude"). Chat and the
merged Home tab need two things: the LoreDocs **skills** (they tell Claude when to search
and save to your vaults) and the LoreDocs **MCP tools** (the server that reads and writes
your vaults). The steps below install the skills. Adding the MCP server alone does not
install the skills, so do both.

### Install the plugin

1. Open **Customize > Plugins > Add > Add marketplace**. Enter `labyrinth-analytics/claude-plugins` and click **Sync**.
2. If Desktop shows "A marketplace with the same name ... already exists", the marketplace was already added (for example from Claude Code). Do not add it again. Cancel and browse the existing marketplace instead.
3. Under **Plugins**, browse the marketplace list. Click **Add** on LoreDocs.
4. Quit Claude Desktop with **Cmd+Q** and reopen it. In Chat, ask Claude to list its LoreDocs skills. `loredocs` and `using-loredocs` should appear.

If Chat still does not list the skills after step 4, add them under **Settings > Plugins > Add** by uploading the skill folder as a zip.

### Before you install: remove duplicates

- **Older uploaded copy.** If you uploaded LoreDocs by hand earlier (it shows as "By you" under Plugins), remove that copy first.
- **Duplicate MCP server.** If you also have a Local dev MCP server named `loredocs`, disable it. Two servers with the same name give Chat duplicate tools.

### LoreDocs on a second device

The plugin install does not by itself give Chat on another device the LoreDocs tools. If Chat
on that device needs them, also add the MCP entry in the next section on that device.

### Large documents from Chat

Chat cannot pass large DDL or other long text inline to LoreDocs, because the vault server
runs on your Mac. Give Claude a file path instead, and use the file-based ingest described in
"Adding Documents to Your Vault" above.

## Adding the LoreDocs MCP tools to Claude Desktop

This section adds the MCP server, which gives Chat the LoreDocs tools. It does not install
the skills; do the plugin install above as well.

Claude Desktop lets your conversations there read and write your vaults -- the same
vaults that Claude Code uses.

### Find your config file

Open the config file in a text editor. The path contains a space, so use this command
to open it safely:

```bash
open -e ~/"Library/Application Support/Claude/claude_desktop_config.json"
```

If the file does not exist yet, Claude Desktop has not created it. Start Claude Desktop
at least once to generate it, then run the command above.

### Add LoreDocs under mcpServers

Find the `mcpServers` key (or add it if absent) and add an entry for LoreDocs:

```json
{
  "mcpServers": {
    "loredocs": {
      "command": "/Users/YOUR_USERNAME/.local/bin/uvx",
      "args": ["loredocs==<version>"],
      "env": {
        "LOREDOCS_PRO": "your-license-key"
      }
    }
  }
}
```

Replace `YOUR_USERNAME` with your Mac username, `<version>` with the version you want
to pin to (for example `0.1.34`), and `your-license-key` with your Pro license key.
Omit the `env` block entirely if you are on the free tier.

If `mcpServers` already has other entries (for example `loreconvo`), add `loredocs`
alongside them and separate the entries with a comma.

> **Why the full path to uvx?** Desktop apps launch without your shell's PATH. If you
> use just `uvx` as the command, Claude Desktop cannot find it. You need the full absolute
> path. Find yours by running `which uvx` in your terminal; on most macOS installs it is
> `/Users/YOUR_USERNAME/.local/bin/uvx`.

### Where your license key is stored

On its first start with `LOREDOCS_PRO` set, LoreDocs validates the key and saves it to
`~/.loredocs/license.json` (readable only by you), so Pro stays active even if the
environment variable is later removed. A `lore_suite` key covers both LoreDocs and
LoreConvo: once it is saved for either product, the other one recognizes it too.

### Restart Claude Desktop

Quit Claude Desktop fully -- use **Cmd+Q** (not just closing the window, which leaves
it in the menu bar). Then reopen it. The LoreDocs tools load at startup; the first start
can take a minute while uvx downloads the package.

### Verify it worked

In a conversation, ask Claude:

```
Call get_server_info for LoreDocs
```

You should see the LoreDocs version and status `ok`. If you set a license key, then ask:

```
Set my LoreDocs tier to pro
```

Claude calls `vault_set_tier`, which confirms the key is valid and Pro is active.

---

## Verifying the Installation

After connecting LoreDocs to Claude Code, verify it is working:

**In Claude Code**, run:

```
/mcp
```

You should see `loredocs` listed. Then ask Claude:

```
Call the vault_list tool
```

If LoreDocs is working, Claude will respond with a list of your vaults (or an empty
list if this is your first time). A successful empty response looks like:

```
Vaults (0):
(no vaults yet)
```

If you see an error, check the Troubleshooting section below.

---

## Adding Documents to Your Vault

LoreDocs provides two ways to add documents:

**Inline content:** Pass the text directly to Claude. Use this for short notes, summaries, or content you already have in your context.

**File-based ingest:** Use the `path` parameter to read documents directly from your disk. This is useful for large documents, PDFs, or files you want to import without loading them into your Claude context. Ask Claude:

```
Add the file ~/my-project/docs/architecture.md to my vault
```

Claude will use the file-based ingest feature to load the document directly from disk and store it in LoreDocs.

---

## Importing Existing Notes

### Obsidian vault import

1. Open Claude with LoreDocs connected. Create a vault for the notes:

   ```
   Create a vault called "my-notes"
   ```

2. Call `vault_import_dir` with the path to your Obsidian vault directory:

   ```
   Import my Obsidian vault at /Users/yourname/Documents/MyVault into the "my-notes" vault
   ```

   LoreDocs imports all nested folders recursively. Notes with tags in YAML frontmatter (`tags: [a, b, c]`) have those tags preserved in LoreDocs.

3. Verify the import succeeded:

   ```
   Search the "my-notes" vault for a term you know appears in your notes
   ```

**Limitations:** Obsidian aliases, created dates, and backlinks are not imported. The document title is taken from the filename if no `title` key exists in frontmatter.

---

### Direct import from Notion

LoreDocs can also fetch pages and databases from Notion itself, using a Notion integration token.
In the Claude Code plugin, fill in the token as described in
[Plugin settings](#plugin-settings-pro-license-key-and-notion-token). For other installs, see
`vault_import_notion` in the [MCP Tool Catalog](docs/mcp_tool_catalog.md#vault_import_notion).
Ask Claude "can I import from Notion?" to check whether it is ready. To import without a token, use
the export steps below.

---

### Notion export import

1. In Notion, open the page or database you want to export. Click the `...` menu, choose **Export**, and select **Markdown & CSV** format. Download and extract the ZIP file to a local directory.

2. Call `vault_import_dir` with the path to the extracted directory:

   ```
   Import the Notion export at /Users/yourname/Downloads/My-Notion-Export into my "my-notes" vault
   ```

   All Markdown content is imported and becomes full-text searchable.

3. After import, manually add tags to key documents to make them easier to find later:

   ```
   Tag the document "Project Overview" with ["project", "overview"]
   ```

**Limitations:** Notion properties (Status, Owner, etc.) are not mapped to LoreDocs tags. Only the text content is imported. For databases, each row exports as a separate Markdown file.

---

## Supported Storage Substrates

LoreDocs stores document content as plain files on disk with atomic write
ordering (temp + rename, never writing into a destination path).

| Vault root location | Support | Guarantee |
|---|---|---|
| Local disk (APFS, ext4, NTFS on a local volume) | Supported | A substrate that misreports writes can lose the most recent save, but can never destroy or corrupt a version already on disk. |
| Cloud-sync folder (Dropbox, iCloud Drive, OneDrive, Google Drive) | Best-effort | Newest save may be lost or resurrected by the sync client. |
| Network mount (SMB, NFS, sshfs) | Best-effort | Advisory locks may be no-ops, so concurrent clients can lose an update. |
| Container bind mount / WSL cross-OS path | Best-effort | Same guarantees as the underlying filesystem. |

A one-time warning is emitted when a vault root is detected under a known
cloud-sync directory. Suppress with `LOREDOCS_SUPPRESS_SUBSTRATE_WARNING=1`.

The `metadata.json` file in each document directory is strictly derived from
the SQLite database. The database is the source of truth. Do not edit
`metadata.json` directly.

## Pre-Upgrade Verification

Before upgrading LoreDocs, run a read-only integrity scan to check for
legacy vault anomalies:

```
vault_verify --pre-upgrade
```

This checks every document for version-number divergence, gaps in the version
sequence, and unrecognized files. It writes `.upgrade_scan.json` (a report,
not state) and does not modify any data. Anomalous documents are write-refused
after upgrade until you acknowledge them with `vault_verify --repair`.

## Mixed-Version Client Warning

Sharing a `~/.loredocs` directory between a pre-0.1.18 and a 0.1.21+ client
is **unsupported**. The older client does not take the per-document lock and
retains the pre-fix version-write bug, so concurrent mixed-version operation
can lose one archived version. Run `vault_verify` to detect any resulting
divergence.

---

## Troubleshooting

**"Module not found" or "command not found" error**

Usually the pinned environment is incomplete or stale. Refresh it -- uvx rebuilds
the environment from scratch:

```bash
uvx --refresh loredocs==<version>
```

Use the same version your client is configured with (see `.mcp.json`). There is
no `.venv/` to delete: since the unified-uvx release, nothing is pip-installed
into the source tree.

**`$HOME` or `~` not expanding in settings.json**

Claude Code does not expand shell variables in `settings.json`. Replace any `~` or
`$HOME` with the full absolute path to your home directory
(e.g., `/Users/yourname` instead of `~`).

**Free tier limit reached**

The free tier limits the number of vaults and documents. When you reach the limit,
tools return a message with the upgrade link. After checkout your Pro license key is
emailed automatically to your checkout address, usually within a few minutes. In the Claude Code
plugin, paste it into the [plugin settings](#plugin-settings-pro-license-key-and-notion-token).
Otherwise, re-run `claude mcp add --scope user` with `--env=LOREDOCS_PRO=<your-key>` included.

**"loredocs stopped running" banner in Claude Desktop (or "Server disconnected" in Claude Code)**

This banner appears when the LoreDocs MCP server exits unexpectedly. The server
stays alive indefinitely while your client keeps the connection open (even if idle for 24+ hours).
Idle connections release cached resources every 30 minutes but do not exit, so Claude Desktop
and Claude Code can park a connection without seeing false-failure banners.

If you see this banner, upgrade to the latest version:

```bash
# Update your Claude Code config to pin the latest version
claude mcp add --scope user \
  loredocs -- \
  uvx --from loredocs==0.1.37 loredocs
```

The pin above is the version current when this guide was generated; check `https://pypi.org/project/loredocs/` for newer releases.

Then restart Claude Code or Desktop. The server will no longer hard-exit on idle.

**Update check**

When the server starts, it makes one request to the PyPI JSON API to see whether a
newer LoreDocs release exists. If one does, it writes a single warning line to stderr
and `get_server_info` reports `update_check`. The request sends only a generic
User-Agent (`loredocs-update-check`) and no identifiers. If your MCP config pins
`loredocs==X`, change the pin to the newer version and restart the client.

To turn the check off, set `LOREDOCS_DISABLE_UPDATE_CHECK=1` (or `true`) in the
server environment. When it is off, no network call is made.

---

## Data Storage

All vault data is stored locally at `~/.loredocs/`. Nothing is sent to any cloud service.

---

## Backing up your data

**Back up the entire `~/.loredocs/` directory.** A backup of the database file alone
(`loredocs.db`) is not enough -- it restores an index that points at missing files.

### What lives where

```
~/.loredocs/
    loredocs.db          <- index, search metadata, and version counts only
    config.json          <- server configuration
    docs.lance/          <- semantic index (Pro tier only)
    vaults/
        {vault-id}/
            docs/
                {doc-id}/
                    current.md      <- live document content
                    metadata.json
                    extracted.txt   <- full-text search extraction
                    history/
                        v1.md       <- previous versions (filesystem only)
                        v2.md
```

- `loredocs.db` holds the index, tags, search metadata, and counts of how many
  versions a document has. It does NOT hold the document text itself.
- `vaults/{vault-id}/docs/{doc-id}/current.*` holds the actual content of each document.
- `vaults/{vault-id}/docs/{doc-id}/history/` holds every previous version. Version
  history is filesystem-only -- it is not stored in the database. If you restore the
  database without the filesystem, history is gone.

### How to back up

**Simplest: tar the directory**

```zsh
tar -czf loredocs-backup-$(date +%Y%m%d).tar.gz ~/.loredocs
```

**Incremental: rsync to another location**

```zsh
rsync -a --delete ~/.loredocs/ /Volumes/Backup/loredocs/
```

**Time Machine (macOS):** Time Machine backs up `~/.loredocs/` automatically if your
home directory is included in the backup. No extra configuration is needed.

**Important -- back up cold when possible.** LoreDocs uses SQLite WAL mode.
While the server is running, there may be `-shm` and `-wal` sidecar files next
to `loredocs.db`. Copying those files while they are in use can produce a
corrupt backup. To back up safely:

1. Stop your AI client (Claude Code, Cursor, etc.) to close the MCP connection.
2. Wait a few seconds for SQLite to checkpoint and remove the sidecar files.
3. Run your backup command.
4. Restart your client.

Alternatively, use the CLI export (see below) -- it produces a portable archive
that is always safe to copy.

### Supported migration path: CLI export and import

The safest way to move or restore your vault data is with the built-in export and
import tools. Ask Claude to run them, or use the `loredocs-cli` command:

**Export a vault to a directory:**

```
Export my "my-notes" vault to loredocs-export/my-notes
```

This calls `vault_export`, which writes each document to a file you can read
without LoreDocs installed. The directory must be a relative path: it is
created inside LoreDocs' exports folder (`~/.loredocs/exports/`, or
`$LOREDOCS_ROOT/exports/` when `LOREDOCS_ROOT` is set). Absolute paths, `~`
paths, and paths that would land outside that folder are refused, and the
success message reports the full resolved path.

**Export a manifest (all vaults, machine-readable):**

```
Export a manifest of all my vaults to ~/loredocs-export/manifest.json
```

This calls `vault_export_manifest`, which writes a JSON file listing every vault,
document, tag, and category. Use this to audit or migrate your data.

**Import from a directory:**

```
Import the directory ~/loredocs-export/my-notes into a vault called "my-notes"
```

This calls `vault_import_dir`, which reads every file in the directory and creates
documents in the target vault.

### Version history

Each time you update a document, LoreDocs saves the previous version to the
`history/` folder under that document's directory. You can view and restore
versions using:

- `vault_doc_history` -- lists all saved versions of a document
- `vault_doc_restore` -- restores a document to a specific previous version

Version history lives only on the filesystem. It is not replicated in the database
and is not included in a `vault_export`. To preserve history, back up the full
`~/.loredocs/` directory.

---

## Security note for Pro users

When you enable the Pro tier and build the semantic index, LoreDocs creates a
`docs.lance/` directory under your data root (default: `~/.loredocs/`). This
directory stores vector representations (embeddings) of your document content.
The directory is protected with mode 700 (owner-only access on POSIX systems).

If you back up your data root, include this directory in your backup -- and treat
the backup with the same sensitivity as the source data, since the vectors encode
the semantic content of your documents.

---

## How LoreDocs Accesses Your Data

LoreDocs provides two ways to read and write your vault data:

**MCP tools** are the primary method. Claude uses these automatically during sessions -- tools
like `vault_add_doc`, `vault_search`, and `vault_inject` connect through the MCP server.

**CLI commands** let you manage vault documents from your terminal independent of any Claude session.
After installation, run `loredocs-cli --help` to see available commands.

**Bundled scripts** are the automatic fallback. If the MCP server is unavailable (for example,
after a startup timeout or a rejected tool call), LoreDocs switches to these scripts silently.
The plugin skill handles this; no action is needed on your part.

All three methods read and write the same files at `~/.loredocs/`. Switching between them never
causes data loss.

---

## Upgrading

To upgrade LoreDocs to the latest version:

```bash
cd /path/to/loredocs
git pull
bash install.sh
```

The installer detects the existing venv and updates it in place.

### Rebuilding document relationships after upgrade (v0.1.31 -> v0.1.32+)

If you upgraded from a release before the autolink quality fix (SH-103637,
shipped in v0.1.30), your vaults may still contain stale auto-discovered
document relationships -- including links between documents in different
vaults that should never have been connected. These drag down the relevance
of "find related documents." A one-time backfill purges them and regenerates
them with the current logic.

The backfill ships inside the `loredocs` package as the console command
`loredocs-relink-autolinks`. Run it with the Python that has LoreDocs
installed (the plugin's `.venv/bin/` for a plugin install; wherever you ran
`pip install loredocs` otherwise). If the command is not on your PATH, the
equivalent module form is `python -m loredocs.commands.relink_autolinks`.

```bash
# Preview how many auto-links will be purged and how many docs will be processed.
loredocs-relink-autolinks --dry-run

# Rebuild keyword co-occurrence links (Free or Pro tier).
loredocs-relink-autolinks

# --include-embeddings is deprecated and ignored: similarity-based links are no longer generated.
loredocs-relink-autolinks --include-embeddings
```

What it does:

- Purges every `auto:cooccurrence` and `auto:embedding` row from `doc_links`.
  Embedding (`auto:embedding`) links from older versions are removed and not replaced.
- Regenerates co-occurrence links for all non-deleted documents using the current logic
  (same-vault only, threshold 5).
- Manual links you created yourself are never touched.
- Idempotent: running it twice produces the same result.
- After it runs, zero cross-vault auto-links remain; the script verifies this
  and warns if any remain.

You only need to run this once after upgrading. New documents added after the
upgrade get correct auto-links automatically. Point `--root` at a custom data
directory if your `LOREDOCS_ROOT` is not `~/.loredocs/`.

### Dangling cross-product link cleanup

If you run both LoreDocs and LoreConvo, auto-discovered session links can become
dangling when a LoreConvo session is deleted or expires but its entry remains in
LoreDocs' `cross_product_links` table. A maintenance command cleans these up:

```bash
# Dry run (default): report counts without deleting anything
python scripts/cleanup_dangling_cross_links.py

# Delete dangling auto links (takes a timestamped backup first)
python scripts/cleanup_dangling_cross_links.py --execute

# Also trim docs whose auto session links exceed 500 (dry-run)
python scripts/cleanup_dangling_cross_links.py --trim

# Execute both prune and trim
python scripts/cleanup_dangling_cross_links.py --trim --execute
```

The tool refuses to run if the LoreConvo database cannot be found or its
sessions table is empty (a safety guard against wiping all links). Manual links
are never deleted or counted against the 500-link cap. The prune is idempotent:
running it again after `--execute` reports zero dangling links.

---

## More Documentation

- [Quickstart Guide](docs/quickstart.md) -- get up and running in 5 minutes
- [MCP Tool Catalog](docs/mcp_tool_catalog.md) -- all <!-- mcp-tool-count:user_facing -->51<!-- /mcp-tool-count --> tools explained in plain English
- [Changelog](docs/CHANGELOG.md) -- what changed in each release
