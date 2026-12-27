---
title: Retry Ownership Stays in the Agent Loop
tags:
  - decision
  - architecture
  - error-handling
  - retry
reviewed: false
code_refs:
  - services/orchestrator/src/agent/agent_loop.py::Agent.run
  - services/orchestrator/src/agent/agent_loop.py::Agent.reason
  - services/orchestrator/src/agent/agent_loop.py::TokenBudgetExceededError
---

# Retry Ownership Stays in the Agent Loop

## Status

Accepted. Implemented in current code.

## Context

The orchestrator has three distinct failure paths around a single LLM turn:
transport failures (provider unreachable, auth), malformed model output (unparseable
JSON), and governance trips (token budget exhaustion). A recurring question in review
is whether retry/backoff belongs in `UniversalLLMProvider.generate`, where it would
apply uniformly, or in `Agent.run`.

The tempting argument for the provider is locality: retries next to the transport call
look self-contained, and the provider already owns exception chaining.

## Decision

**The provider is transport-only. It raises; it never retries.** All retry, attempt
counting, and backoff live in `Agent.run`.

`Agent.reason` contains no retry loop — it records the span status, records the
exception, and bare-`raise`s. The only retry machinery in the codebase is the
`consecutive_parse_errors` counter inside `Agent.run`.

## Rationale

A retry is only meaningful if it changes what the model sees. On a parse failure the
loop appends a correction observation to `state.history` and persists it via
`_save_message`, so the next attempt carries explicit feedback about the previous
malformed response.

The provider has no access to `state.history` and cannot call `_save_message`. A
retry inside `generate` would silently re-send byte-identical context, discarding the
correction that is the entire point of the retry. Moving retry upward would either
lose that feedback or force the provider to depend on agent state — inverting the
dependency and coupling a transport layer to orchestration concerns.

Retry also has to interact with decisions the provider cannot see: the 2-strike parse
abort, the `max_iterations` ceiling, cancellation checks, and the orphaned-ghost-loop
guard. Ownership in one place keeps those rules co-located.

This mirrors the governance breaker, which already lives in the loop and raises
`TokenBudgetExceededError` carrying structured fields rather than signalling failure
through a return value.

## Consequences

- **Positive:** the provider stays provider-agnostic and testable in isolation. Retry
  policy is auditable in one place alongside the other breakers.
- **Positive:** correction feedback is guaranteed present on every retry, because the
  loop controls the history append.
- **Cost:** any future retry feature must be written against loop state. There is no
  shorter path for a caller that wants retries without orchestration.
- **Known weakness (not resolved by this decision):** the failure protocol between
  `reason` and `run` is still stringly-typed — both circuit breakers dispatch on
  substring matches against human-readable text. This is tracked separately and
  documented under known pitfalls. It does not change retry ownership, but it is the
  main obstacle to making failure classification type-driven.

## Related

- [[kuzudb-over-langgraph]] — the broader decision to keep manual orchestration
  instead of delegating control flow to a framework.
- [[inline-stale-trimming]] — a related case of keeping mutating behavior out of
  read-only context paths.
- [[context-and-local-llm-pitfalls]] — local-model failure modes and abort behavior.
