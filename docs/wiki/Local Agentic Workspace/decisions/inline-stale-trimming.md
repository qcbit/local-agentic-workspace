---
title: Inline Stale Observation Trimming
reviewed: true
tags: [adr, context, memory]
code_refs:
  - services/orchestrator/src/memory/context_manager.py::SlidingContextManager
---

# ADR: Trim Stale Observations Read-Only, Inline

## Status
Accepted.

## Context
Long runs accumulate tool output that is no longer useful but is still in `state.history`. The naive fix is a mutating trimmer that deletes or rewrites those entries in place.

## Decision
Perform the trim as a read-only pass inside the context-building step: compute `trimmed_tool_ids`, then render each stale entry as the fixed breadcrumb `[Stale Observation Trimmed: {name}] status=ok|error length=N`.

## Rationale
- **Persisted history stays intact.** `state.history` is never mutated, so persistence, `rehydrate()`, and any post-run consolidation still see the original run. A dedicated test asserts the history is not mutated; a mutating trimmer would have broken it.
- **No second writer.** Only `SlidingContextManager` shapes context. Adding a trimmer would create two owners of conversation state — the same failure mode cited in [[kuzudb-over-langgraph]].
- **Prefix stability.** A fixed-width breadcrumb costs the same tokens every turn, so the retained prefix stays byte-identical and provider KV caches survive — see [[prompt-caching]].
- **Cheap, reversible, batch-aligned.** Trim decisions derive from a computed id set; changing `retain_recent_observations` re-tunes the behaviour without a migration.

## Consequences
The breadcrumb is a stub, so a trimmed observation is genuinely unrecoverable from context — anything still needed must be written to a file or summarized first.

## Related
[[context-engineering]], [[prompt-caching]], [[kuzudb-over-langgraph]].
