# LoreDocs Quickstart

Get LoreDocs running in under 5 minutes. By the end, you will have a searchable knowledge base for your AI projects.

---

## Prerequisites

- [uv](https://docs.astral.sh/uv/getting-started/installation/), which provides `uvx`
- Claude Code

LoreDocs runs through `uvx`, which downloads a pinned copy of the server from
[PyPI](https://pypi.org/project/loredocs/) and manages its own Python. Check that it is
available:

```bash
uvx --version
```

Using Cowork, Claude Desktop, Cursor, OpenAI Codex, or Hermes Agent? Follow the
[INSTALL Guide](../INSTALL.md) for that client, then come back to Step 3.

---

## Step 1: Install the Plugin

In Claude Code, add the Labyrinth Analytics marketplace and install LoreDocs:

```
/plugin marketplace add labyrinth-analytics/claude-plugins
/plugin install loredocs@labyrinth-analytics-claude-plugins
```

---

## Step 2: Restart Claude Code

Quit Claude Code and start it again. The first start can take a minute while `uvx`
downloads the package.

---

## Step 3: Verify It Works

Ask Claude:

> "Run vault_list and show me the results."

You should see either a list of vaults (if you have used LoreDocs before) or an empty list. Either result means LoreDocs is connected.

---

## Step 4: Create Your First Vault

Ask Claude:

> "Create a new vault called 'Tax Reference 2025' with tags tax and 2025"

You should see a confirmation with the new vault ID.

---

## Step 5: Add a Document

Ask Claude:

> "Add a document to the Tax Reference 2025 vault called 'Filing Deadlines' with this content: April 15 is the federal filing deadline. October 15 is the extension deadline."

---

## Step 6: Search Your Vault

Ask Claude:

> "Search my vaults for 'deadline'"

You should see the document you just created in the results.

---

## Where Are My Files?

LoreDocs stores everything locally on your computer:

```
~/.loredocs/
    loredocs.db         (search index and metadata)
    vaults/
        {vault-id}/
            docs/
                {doc-id}/
                    current.md          (your document)
                    extracted.txt       (searchable text)
                    metadata.json       (tags, category, notes)
                    history/            (previous versions)
```

Your documents are plain files on disk. You can back them up, version them with git, or copy them to another computer.

---

## Access Methods and Reliability

LoreDocs works through MCP tools when they are available and falls back to bundled scripts
automatically when they are not. Your vault documents are safe regardless of MCP status;
you do not need to configure anything.

---

## Troubleshooting

**LoreDocs tools not showing up?** -- Run `/mcp` in Claude Code and look for `loredocs`. If it is missing or failed, check that `uvx --version` works in your terminal, then restart Claude Code.

**Added LoreDocs to `~/.claude/settings.json` by hand?** -- Claude Code does not load MCP servers from that file. Install the plugin as in Step 1, or use `claude mcp add` as described in the [INSTALL Guide](../INSTALL.md#connecting-to-claude-code-for-option-bc-installs).

For anything else, see [Troubleshooting](../INSTALL.md#troubleshooting) in the INSTALL Guide.

---

## Free Tier Limits

The Free tier includes 3 vaults, 50 documents per vault, and 500 MB of storage. Pro removes those limits. Check your status anytime by asking Claude:

> "What tier am I on in LoreDocs?"

---

## Next Steps

- Read the [MCP Tool Catalog](mcp_tool_catalog.md) for a full list of all <!-- mcp-tool-count:user_facing -->51<!-- /mcp-tool-count --> tools
- Read the [INSTALL Guide](../INSTALL.md) for detailed installation options
- Read the [Changelog](CHANGELOG.md) for recent updates
