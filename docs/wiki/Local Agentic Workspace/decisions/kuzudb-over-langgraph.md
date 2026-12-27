---
title: KuzuDB over LangGraph
reviewed: true
tags: [adr, memory, graph, dependencies]
code_refs:
  - services/orchestrator/src/memory/semantic_graph.py::SemanticGraphStore
  - services/orchestrator/src/agent/agent_loop.py::Agent
---

# ADR: Keep Manual asyncio + Embedded KùzuDB

## Status
Accepted.

## Context
The orchestrator hand-rolls its agent loop and stores semantic memory in an embedded graph database. Adopting LangGraph, or a daemon-hosted graph DB, would replace both.

## Decision
Keep the manual loop and the embedded store.

## Rationale
- **Agent-loop coupling.** `services/orchestrator/src/agent/agent_loop.py` is the single place that owns iteration, tool dispatch, and approval. Adopting LangGraph means re-expressing that state machine as a graph, which risks a partial rewrite of the most load-bearing file in the repo for no user-visible gain.
- **Checkpointer collision.** LangGraph checkpointing persists its own state per thread. That would collide with `SlidingContextManager`, which already owns history shaping, batch eviction, and summary reintegration — two writers to one conversation state is a correctness bug, not a redundancy.
- **Observability.** The hand-rolled loop emits OpenInference spans directly, keeping OTel tracing and Phoenix token telemetry intact (see [[prompt-caching]]). An external graph runtime adds a layer between the call site and the span.
- **Packaging.** `SemanticGraphStore` opens Kùzu in-process, so the whole stack ships with no background daemon. A server graph DB reintroduces the install step this project exists to avoid.

## Consequences
We maintain the loop and the graph schema ourselves. In exchange: no daemon, no duplicate state owner, and unchanged tracing.

## Related
[[dual-store-memory]], [[context-engineering]], [[inline-stale-trimming]].
