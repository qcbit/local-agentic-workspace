---
title: Dual-Store Memory
reviewed: true
tags: [architecture, memory, graph, rag]
code_refs:
  - services/orchestrator/src/memory/semantic_graph.py::SemanticGraphStore
  - services/orchestrator/src/rag/vector_store.py::LocalVectorStore.search_episodes
  - services/orchestrator/src/ipc/uds_server.py::JsonRpcUdsServer
---

# Dual-Store Memory

## Overview
Two independent stores feed the same context window: an embedded KùzuDB semantic graph for durable facts and LanceDB for episodic recall. See [[rag-and-indexing]].

## Key Design / Rules
- **Semantic graph (Kùzu):** `User`/`Project`/`Tool` nodes with `PREFERS`/`ENFORCES`/`AVOIDS` relationships, extracted via `semantic_extraction_v1.txt`. Facts carry `valid_until` and `weight`; reads filter expired rows and take the top-N by weight.
- **Episodic store (LanceDB):** the `episodes` table, queried by `search_episodes(goal, root, limit=3)`.
- **Two outcomes, not one:** results split into `[VERIFIED PATTERNS]` (success) and `[KNOWN PITFALLS]` (failure, marked "do not repeat"). Tool chains are rendered as `a -> b -> c` strings.
- **Failures degrade softly:** both reads are wrapped and only log a warning, so a memory miss never breaks a run.
- **Consolidation is async and post-run**, off the critical path; the UDS server owns the run lifecycle that schedules it.

## Related
[[context-engineering]], [[prompt-caching]], [[kuzudb-over-langgraph]], [[rag-and-indexing]].
