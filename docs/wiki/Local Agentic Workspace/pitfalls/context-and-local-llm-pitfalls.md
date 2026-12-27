---
title: Context and Local LLM Pitfalls
reviewed: false
tags: [pitfalls, llm, ollama, context]
code_refs:
  - services/orchestrator/src/agent/agent_loop.py::Agent
  - services/orchestrator/src/llm/provider.py::UniversalLLMProvider
  - services/orchestrator/src/memory/context_manager.py::SlidingContextManager
---

# Context and Local LLM Pitfalls

## Overview
Failure modes observed in the agent loop, the provider, and the context manager. Each maps to a specific guard in code.

## Key Design / Rules
- **Local models emit malformed JSON.** Tool calls are parsed with a `raw_decode` fallback for trailing prose. When errors repeat consecutively the run aborts rather than looping on bad output.
- **`ORCH_PERSIST=1` without a `run_id`.** Persistence enables but `rehydrate()` has no key, so history silently starts empty; the mismatch logs a warning. Set both or neither.
- **Thinking levels are silently ignored.** A non-local endpoint, or a level the model does not advertise, returns a normal-looking completion that did nothing. `reasoning_effort` is injected only behind `_is_local_ollama`, and unsupported levels log a WARNING naming the advertised ones — see [[runtime-and-ipc]].
- **Compaction model thrashing.** Summarization issues a second model call; on a single-model server that competes with the live run. Compaction is batched (`compaction_chunk_size`) and backgrounded, and can be disabled outright when no separate model is available.
- **Trimmed output is gone.** The stale breadcrumb is a stub; anything still needed must be written to a file before the window passes over it — see [[inline-stale-trimming]].

## Related
[[context-engineering]], [[prompt-caching]], [[runtime-and-ipc]], [[dual-store-memory]].
