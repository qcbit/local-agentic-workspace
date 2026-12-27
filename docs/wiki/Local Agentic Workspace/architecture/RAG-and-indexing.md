---
title: RAG and Indexing
reviewed: true
tags: [architecture, rag, lancedb]
code_refs:
  - services/orchestrator/src/rag/vector_store.py::LocalVectorStore
  - services/orchestrator/src/tools/registry.py::ToolRegistry._search_codebase_async
---

# RAG and Indexing

## Overview
Codebase search runs on embedded **LanceDB** with **FastEmbed** (`all-MiniLM-L6-v2`) and a `BAAI/bge-reranker-base` cross-encoder.

## Key Rules & Design
- **Noise filtering:** `LocalVectorStore.should_index_file` skips dotfiles, `.agentic_workspace`, lockfiles, and build artifacts.
- **Hybrid lexical boost:** Exact `snake_case` / `camelCase` / `PascalCase` identifiers are injected via SQL `LIKE` and boosted in `_compute_adjustment_score`.
- **Doc penalty:** `.md` and `/docs/` files receive a `-0.25` penalty unless the query asks for docs/architecture.
- **Diversity cap:** `max_chunks_per_file=2` prevents one large file from monopolizing top-k results.

## Related
- [[context-engineering]] — Pagination (`limit` / `offset`) and observation truncation.
- [[dual-store-memory]] — Shares the LanceDB instance via the `episodes` table.
- Code: [vector_store.py](../../../../services/orchestrator/src/rag/vector_store.py._escape_sql_string)