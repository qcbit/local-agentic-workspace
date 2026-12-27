---
title: Workflows and Skills
reviewed: false
tags: [architecture, workflows, prompts]
code_refs:
  - warp/workflows/python_refactor.json::python_refactor
  - warp/workflows/security_audit.json::security_audit
  - warp/workflows/git_rebase_pr.json::git_rebase_pr
---

# Workflows and Skills

## Overview
Reusable JSON task definitions in `warp/workflows/` that constrain the orchestrator for a single job type.

## Key Design / Rules
- **`orchestrator_config`** (top level): `max_iterations`, `auto_approve_tools`, `sandbox.strict_mode`, `forbidden_tools`, and a `search.enabled` toggle. Narrowing this is how a workflow removes capability rather than merely requesting restraint.
- **`context_engineering`** (top level): `role`, `task`, `constraints[]`, `failure_behavior`, and `output_contract`.
- **Nesting caveat:** `output_contract` lives INSIDE `context_engineering`, not at the top level.
- **`pre_flight_actions`** (top level array): may be empty; runs before the agent loop.
- **Phased constraints:** constraints are written as explicit `PHASE 1 (READ)` / `PHASE 2 (DIFF)` steps, and a phase may forbid a tool outright (e.g. `file_system` write banned so `apply_inline_diff` must be used).
- **Anti-hallucination rules:** forbid claiming credit for pre-existing work and require the changelog to list only what actually changed — see `warp/workflows/python_refactor.json`.

## Related
[[prompt-caching]], [[runtime-and-ipc]], [[context-and-local-llm-pitfalls]].
