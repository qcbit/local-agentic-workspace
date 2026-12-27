---
title: Context Engineering
reviewed: true
tags: [architecture, context, compaction]
code_refs:
  - services/orchestrator/src/memory/context_manager.py::SlidingContextManager
  - services/orchestrator/src/agent/agent_loop.py::Agent.run
  - services/orchestrator/src/tools/registry.py::ToolRegistry
---

# Context Engineering

## Overview
`SlidingContextManager` keeps every request inside the model's token budget by pinning a stable prefix and fitting only what fits after it. See `services/orchestrator/src/memory/context_manager.py`.

## Key Design / Rules
- **Pinned prefix order:** enriched system prompt -> `state.user_goal` -> running summary -> retained history. The prefix stays byte-identical across iterations so provider KV caches survive.
- **Batch eviction:** overflow messages accumulate and only trigger summarization once `compaction_chunk_size` (default 7) is reached, rather than on every overflow.
- **Async compaction:** `_generate_summary` runs as a background `asyncio.Task`; while in flight, raw overflow is injected behind a non-blocking placeholder so the flagship model never stalls.
- **Differential reintegration:** resolved summaries prune history by object identity (`id(m)`), not equality, so newer messages survive.
- **Read-only stale trimming:** `retain_recent_observations` stubs old tool output into a breadcrumb without mutating `state.history` — see [[inline-stale-trimming]].
- **Truncation guards:** any single observation above `max(512, 60% of available)` is cut and marked `[Truncated N chars...]`.
- **Prefix caching:** the enriched system prompt is cached per `(run_id, user_goal, system_prompt)` — see [[prompt-caching]].

## Related
[[rag-and-indexing]] for the semantic/episodic memory injected into that prefix, [[dual-store-memory]], [[context-and-local-llm-pitfalls]].
