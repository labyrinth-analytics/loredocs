# LoreDocs Always-On Guidance

- Before answering a question about a project, search the LoreDocs vaults (`vault_search`) and check the project's vault summary (`vault_inject_summary`). Cite the document you relied on.
- When the user produces a durable reference document (spec, architecture decision, guide, runbook), store it in the matching vault with `vault_add_doc`, using a category and tags.
- Do not store secrets, API keys, or credentials in vault documents.
