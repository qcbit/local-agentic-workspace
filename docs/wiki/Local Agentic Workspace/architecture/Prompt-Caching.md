---
title: Prompt Caching
reviewed: true
tags: [architecture, llm, performance]
code_refs:
  - services/orchestrator/src/llm/provider.py::UniversalLLMProvider
  - services/orchestrator/src/prompts/agent_system_v1.txt
---

# Prompt Caching

## Overview
Every request is assembled immutable-first so provider-side KV caches stay warm across iterations.

## Key Design / Rules
- **Layer 1 (static):** the system prompt from `services/orchestrator/src/prompts/agent_system_v1.txt` — never changes mid-run.
- **Layer 2 (semi-static):** running summary, then sliding history.
- **Layer 3 (dynamic):** tool observations and live context appended last.
- **Never edit the prefix.** Inserting or rewriting earlier content invalidates the cache for everything downstream; that is why stale trimming emits a fixed-length breadcrumb instead of deleting messages — see [[context-engineering]].
- **Batch-aligned trimming:** `compaction_chunk_size` keeps the retained prefix byte-identical between compaction events.
- **Telemetry:** OpenInference spans (`llm.token_count.prompt/completion/total`) feed Arize Phoenix, so cached vs. re-derived prompt cost is measurable rather than assumed.
- **Long outputs:** write substantial deliverables to a `.md` file and reference the path, rather than inlining them into `finish_task` JSON — large blobs bloat the next turn's prompt permanently.

## Related
[[context-engineering]], [[runtime-and-ipc]], [[rag-and-indexing]].
