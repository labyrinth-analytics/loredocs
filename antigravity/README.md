# LoreDocs for Antigravity

LoreDocs gives your AI sessions a searchable, organized, version-tracked knowledge base.
Store specs, guides, architecture decisions, and reference docs in vaults, then search
them or inject them into any future conversation.

## Prerequisites

- **uv** must be installed. The plugin starts the server with `uvx`, which comes with uv.
  Install uv from https://docs.astral.sh/uv/getting-started/installation/
- Check it is available: `uvx --version`

The server is launched as `uvx loredocs` and downloads the latest published release from PyPI and manages its own Python environment.
You do not create a virtual environment.

## Install

From the root of the LoreDocs repository, install the bundle as a local plugin:

```bash
agy plugin install ./antigravity
```

Then restart Antigravity so the LoreDocs MCP server starts in your next session.

## Local check

1. Open a new Antigravity session.
2. Ask the agent to call `vault_list`. A new install returns an empty list.
3. Ask the agent to call `get_server_info`. You should see the LoreDocs version and status `ok`.

## Free vs Pro

- **Free** runs with no setup. The free tier has 3 vaults, 50 docs per vault, 500 MB of
  storage, and 5 versions per doc.
- **Pro** has unlimited vaults, docs, and storage, keeps 100 versions per doc, and adds
  semantic search. Activate Pro with the existing LoreDocs
  license flow, which is described in `INSTALL.md` in the LoreDocs repository:
  set `LOREDOCS_PRO` in the environment that launches the server, restart it, then ask the
  agent to call `vault_set_tier("pro")`. Your license key is emailed after checkout.
  After activating Pro, run `vault_rebuild_index` once.

**Design decision:** the Pro license key is not declared as a plugin variable. Antigravity
installs a plugin with its variables disabled until they are configured, so a required
variable would block Free-tier users from installing. Pro activation stays in the existing
LoreDocs flow above.

## Permissions

Antigravity asks for tool permissions. Set them once, globally, in:

**Settings -> General -> Advanced -> Tool permissions (global)**

- **MCP Tools:** allow `loredocs/*` (bare, lowercase, with no `mcp(...)` wrapper).
- **File reads:** allow `/Users/<user>/.loredocs` (absolute path, no trailing glob).
  Replace `<user>` with your macOS username.

**Warning:** grant file reads only for the LoreDocs data directory (`~/.loredocs`). Allowing
reads of other tools' configuration directories, such as `.claude` or `.cursor`, lets the
agent discover API keys stored there.

## Privacy

All vault data stays on your machine in `~/.loredocs`. Nothing is sent to a cloud service
by LoreDocs. The Pro semantic index is stored in the same directory.

## License

Business Source License 1.1 (BUSL-1.1), Labyrinth Analytics Consulting. Converts to Apache 2.0
on the change date stated in the LICENSE file of the LoreDocs repository.

Website: https://labyrinthanalyticsconsulting.com
