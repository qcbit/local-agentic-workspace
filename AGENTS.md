# Local Agentic Workspace — Agent Guidelines

## Pre-Approval Plan Review Gate

Before marking any multi-step implementation plan as `PROPOSED` or requesting user approval, verify every item below. If any check fails, revise the plan before presenting it.

### 1. Root-Cause Traceability
- Every identified root cause (`RC-1`…`RC-N`) must map to a specific `FIX-X` **or** be explicitly listed under **Out of Scope** with a reason.
- Every newly introduced config key, metric, or variable (e.g. `hard_limit`) must have a concrete consumer in the plan—do not add unused plumbing.

### 2. Verified Variable Semantics (No Guessed Math)
- Before writing any formula or budget calculation, **quote the exact line(s)** in the codebase that define each input variable (e.g., what `available_tokens` already subtracts).
- Verify no term is subtracted or added twice, and check whether floors/clamps (e.g., reserved minimums) can push a sum past a hard ceiling.

### 3. Data-Flow & State Ownership
- Whenever a fix drops, evicts, truncates, or skips items, state explicitly **where those items go** (e.g., appended to `overflow`, logged as a breadcrumb, or intentionally discarded) and confirm downstream consumers still work.
- Check single-item edge cases (e.g., empty input, a single item larger than the target budget, or an async task already in flight).

### 4. Cross-Fix Numeric Dry Run
- Trace **3 consecutive turns/iterations** with concrete numbers across *all* proposed fixes active together.
- Verify thresholds, watermarks, retries, and escalation counters do not collide or fire in the wrong order (e.g., a warning/escalation triggering before compaction or recovery has a chance to run).

### 5. Interaction & Invariant Tests
- In addition to unit tests per fix, include at least:
  - **One multi-turn scenario test** exercising the interaction between fixes.
  - **One hard invariant assertion** matching each Acceptance Criterion across boundary conditions.

## Plan Review Gate (A2A)
- Write multi-step implementation plans to disk with `Status: DRAFT` first.
- Before marking a plan `PROPOSED` or requesting user approval, call `review_plan(plan_path, referenced_files)`.
- Fix every concrete defect returned and re-run `review_plan` once if needed.
- If `REVIEW_CAP_REACHED` is returned, stop revising and present the plan alongside the unresolved defects to the user.

## Knowledge Base (Obsidian LLM Wiki)
This repository maintains an in-repo Obsidian LLM Wiki at `docs/wiki/`.
- **Entry point:** Read `docs/wiki/index.md` first when you need architectural context, design decisions, or known pitfalls.
- **Exemption:** Reading Markdown files inside `docs/wiki/` is explicitly permitted even when full-file source reads are restricted.
- **Canonical protection:** NEVER overwrite or silently rewrite a wiki page whose YAML frontmatter contains `reviewed: true` without explicit user approval.
- **Code references:** Reference source code using repo-relative paths and symbol names (e.g., `services/orchestrator/src/memory/context_manager.py::SlidingContextManager`) in YAML `code_refs`—never hardcoded line numbers.
- **Linking:** Use `[[wikilinks]]` for wiki-to-wiki links and standard relative Markdown links for source files.

## Wiki Maintenance
Do not update `docs/wiki/` during normal coding tasks unless explicitly asked or running `@workflow:wiki_sync`.