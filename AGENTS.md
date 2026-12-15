# Local Agentic Workspace — Agent Guidelines

## Knowledge Base (Obsidian LLM Wiki)
This repository maintains an in-repo Obsidian LLM Wiki at `docs/wiki/`.
- **Entry point:** Read `docs/wiki/index.md` first when you need architectural context, design decisions, or known pitfalls.
- **Exemption:** Reading Markdown files inside `docs/wiki/` is explicitly permitted even when full-file source reads are restricted.
- **Canonical protection:** NEVER overwrite or silently rewrite a wiki page whose YAML frontmatter contains `reviewed: true` without explicit user approval.
- **Code references:** Reference source code using repo-relative paths and symbol names (e.g., `services/orchestrator/src/memory/context_manager.py::SlidingContextManager`) in YAML `code_refs`—never hardcoded line numbers.
- **Linking:** Use `[[wikilinks]]` for wiki-to-wiki links and standard relative Markdown links for source files.

## Wiki Maintenance
Do not update `docs/wiki/` during normal coding tasks unless explicitly asked or running `@workflow:wiki_sync`.