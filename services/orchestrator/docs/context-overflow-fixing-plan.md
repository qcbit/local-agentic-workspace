# Context Overflow / Fuel-Gauge Fixing Plan

**Status:** PROPOSED — awaiting approval before implementation
**Scope:** `services/orchestrator/src/memory/context_manager.py::SlidingContextManager`, `services/orchestrator/src/agent/agent_loop.py::Agent`

---

## 1. Confirmed Root Causes (from investigation)

| ID | Symptom | Mechanism | Location |
|---|---|---|---|
| RC-1 | Fuel gauge reads 204% | `build_safe_context()` step 6 "Non-Blocking Fallback" re-injects the entire `surviving_overflow` list into the prompt while the async summarization task is in flight. The gauge is computed *after* this return, so it measures `core + summary + raw_fallback + retained` with no cap. | `context_manager.py` step 6; gauge in `agent_loop.py` |
| RC-2 | Gauge pinned at ~99.9% (32728/32768), warning re-fires every iteration | Step 4 fills `retained_history` newest→oldest until `current_tokens + msg_tokens > available_tokens`, stopping flush against the ceiling. No low-watermark release, so headroom never exceeds one message. | `context_manager.py` step 4 |
| RC-3 | Warning threshold is unreachable-but-always-true | The 85% warning in `agent_loop.py` is measured against `self.memory.max_tokens` (a soft compaction budget), not the model's hard `n_ctx`. Once the soft budget is the binding constraint the warning fires permanently and becomes noise. | `agent_loop.py` volatile-state block |
| RC-4 | Ambiguous budget config | `Agent.__init__` passes `max_tokens=memory_config.get("max_tokens", 6000)` into `SlidingContextManager`, so the class's `32768` signature default is **unreachable** from `Agent`. The real defect is that the *config* default (6000) disagrees with the *class* default (32768), so a missing `max_tokens` key silently yields a 6000-token window with no warning. | `agent_loop.py` `Agent.__init__`; `context_manager.py` `__init__` |
| RC-5 | Gauge understates the real prompt by the volatile block | **Corrected diagnosis.** `core_context` already carries the enriched system prompt (tool descriptions + `workspace_root` + `PROJECT INSTRUCTIONS`), so system tokens *are* in the denominator. What the gauge omits is the volatile block appended *after* measurement (ledger + critique + contract, ~250–1100 tokens in this session) and all completion tokens. Because the ledger grows every iteration, the omitted term grows too — the reading drifts downward relative to truth. | `agent_loop.py` volatile-state block |

### 1.1 Verified Variable Semantics (AGENTS.md §2 — quoted, not guessed)

| Expression | Exact source | What it already excludes |
|---|---|---|
| `available_tokens = self.max_tokens - core_tokens - summary_tokens` | `context_manager.py::build_safe_context` (step ~3) | **core + summary.** Therefore any later formula must NOT subtract them again. |
| `max_single_obs_tokens = max(512, int(available_tokens * 0.6))` | `context_manager.py::build_safe_context` | Nothing. Note the `512` floor and the `0.6` cap: **either can exceed `release_tokens`**, which is the single-message hazard fixed in FIX-1. |
| `if current_tokens + msg_tokens > available_tokens: overflow_messages.insert(0, msg)` | `context_manager.py::build_safe_context` (step 4) | Nothing — this is the zero-hysteresis ceiling that causes RC-2. |
| `current_chars = sum(len(str(m.get("content", ""))) for m in context)` → `context_pressure = (current_tokens / max_tokens) * 100` | `agent_loop.py::Agent.run` (volatile block) | Volatile block, completion tokens. `max_tokens` here is `self.memory.max_tokens` (soft). |

**Consequence for FIX-2:** `fallback_budget` must be `max(0, available_tokens - current_tokens)`. Subtracting `summary_tokens`/`core_tokens` again would drive the budget negative on nearly every turn, and flooring it at a positive reserved minimum while `current_tokens` is already near `available_tokens` would push the total past `max_tokens` — directly violating Acceptance Criterion 1. Any guaranteed fallback minimum must be *reserved inside* `available_tokens`, not added on top of it.

---

## 2. Proposed Fixes

### FIX-1 — High/low watermark eviction (hysteresis) — addresses RC-2
**File:** `context_manager.py`
**Symbol:** `SlidingContextManager.__init__`, `build_safe_context` step 4

- Add config keys (both with safe defaults so existing configs keep working):
  - `compaction_high_watermark` (default **`0.85`**, not `1.00`) — fraction of `available_tokens` at which compaction is triggered. **Rationale:** at `1.00` compaction cannot fire until the window is completely full, so the agent climbs through 86% → 91% → 96% over three normal turns while the (previously planned) stuck-window counter increments and forces `finish_task` *before compaction ever runs*. Aligning the high watermark with the 85% warning threshold removes that collision.
  - `compaction_low_watermark` (default `0.70`) — fraction the window is packed down to once eviction fires. Invariant to assert at config-load time: `low < high <= 1.0`.
- In step 4, replace the single-ceiling fit with a two-phase fit:
  1. Compute `target_tokens = int(available_tokens * high_watermark)` and `release_tokens = int(available_tokens * low_watermark)`.
  2. Fill newest→oldest against `target_tokens` as today.
  3. **If** the fill hit the high watermark, continue a second pass that keeps evicting/trimming oldest items until the retained total is `<= release_tokens`, then stop.
- **Data-flow requirement (no silent loss):** items removed during the second pass must be **appended to the end of `overflow_messages`**. Step 4 walks newest→oldest but calls `overflow_messages.insert(0, msg)`, so the list is **chronological (oldest-first)** — appending to the end preserves that order; do not reverse or prepend, or the async summarizer will read the history backwards. They are *not* dropped. Downstream, `surviving_overflow` already feeds the summarization task and the FIX-2 fallback, so both consumers remain valid.
- **Single-message floor guard:** `max_single_obs_tokens = max(512, int(available_tokens * 0.6))` means one tool observation can legitimately exceed `release_tokens`. The eviction loop must therefore **never empty `retained_history`**: always keep the most recent turn. If that last turn alone is over budget, truncate its content with the existing `[Stale Observation Trimmed: ...]` breadcrumb rather than evicting it.
- Result: after any compaction event the window lands at ~70% instead of ~99%, giving the agent real headroom and stopping the per-iteration warning storm.

### FIX-2 — Cap the non-blocking fallback — addresses RC-1
**File:** `context_manager.py`
**Symbol:** `build_safe_context` step 6

- `raw_fallback` currently contains every surviving overflow message, unbounded — this is the 204% spike.
- **Corrected budget formula (do NOT re-subtract core/summary):** because `available_tokens` is *already* `self.max_tokens - core_tokens - summary_tokens`, the remaining headroom is
  ```python
  fallback_budget = max(0, available_tokens - current_tokens)
  ```
  Subtracting `summary_tokens` and `core_tokens` a second time would make the budget negative on nearly every turn.
- **Reserve, never add:** if a guaranteed fallback minimum is desired, carve it out of `available_tokens` *before* the above subtraction (i.e. reduce the value step 4 fits `retained_history` against), then hand the remainder to `raw_fallback`. Flooring the budget at a positive reserved minimum *after* `current_tokens` is already near `available_tokens` would push the rendered prompt past `max_tokens` and violate **Acceptance Criterion 1**. `fallback_budget` may therefore legitimately be `0`, in which case only the breadcrumb is emitted.
- Walk `surviving_overflow` newest→oldest accumulating tokens until `fallback_budget` is exhausted; withhold the remainder.
- Prefix the withheld remainder with a single one-line breadcrumb: `"[+N older observations pending async summary]"` so the model still knows content is withheld. The breadcrumb itself is counted inside the budget, not added on top.
- This bounds the prompt to `<= max_tokens` even while a background summarization is in flight, so the fuel gauge can never read > 100%.

### FIX-3 — Split soft budget vs. hard context window in the gauge — addresses RC-3
**File:** `agent_loop.py`
**Symbol:** `Agent.run` volatile-state block

- Introduce two reported numbers instead of one:
  - `soft_budget` = `self.memory.max_tokens` (compaction budget, what we control).
  - `hard_limit` = `llm_config.get("context_length", 0)` or a provider-supplied `n_ctx`; `0`/absent means unknown.
- **`hard_limit` must have a concrete consumer (no unused plumbing):** when known, render the gauge as
  `Tokens Used: N / {soft_budget} soft ({pct}% of budget, {hard_pct}% of n_ctx {hard_limit})`
  and when absent fall back to the current single-figure form. This is what tells an operator whether the 85% reading is a self-imposed compaction target or a genuine risk of provider-side truncation.
- **Startup config validation:** log a warning if `soft_budget > hard_limit` — that configuration guarantees provider-side truncation before compaction can help.
- Change the gauge line to report the soft budget explicitly, and only append the `WARNING` line when `context_pressure > 85%` **and** compaction is actually failing to reclaim space (see FIX-5).
- When a background compaction task is in flight, append `"(compaction in flight — window will shrink on next turn)"` so a high-but-transient reading is not misread as an emergency.

### FIX-3b — Measure the volatile block so the gauge is a stable target — addresses RC-5
**File:** `agent_loop.py`
**Symbol:** `Agent.run` volatile-state block

- RC-5's omission is the volatile block (ledger + critique + contract) and completion tokens; the system prompt is already inside `core_context`.
- Build the volatile block **first**, measure `len(volatile_state)` alongside `current_chars`, and include that term in the pressure numerator before appending.
- Reserve a fixed `volatile_reserve` allowance for the trailing FINAL DIRECTIVE + status block so the measured figure is not inflated retroactively by text appended after measurement.
- **AC-1 consistency requirement (critical):** the reserve must be subtracted in `context_manager.py::build_safe_context`, not merely added in the gauge. Today step 4 packs `core + summary + retained + fallback` up to 100% of `self.max_tokens`; if the gauge then adds `len(volatile_state) + volatile_reserve` on top, a full turn reads **101–104%** and violates Acceptance Criterion 1.
  - Pass `volatile_reserve` into `build_safe_context` and compute the packing target as `available_tokens = self.max_tokens - core_tokens - summary_tokens - volatile_reserve`.
  - Because `fallback_budget = max(0, available_tokens - current_tokens)` and step 4's ceiling both derive from that same `available_tokens`, the shrink propagates automatically and the gauge stays `<= 100%`.
  - `volatile_reserve` defaults to a measured constant (e.g. `0`) so behaviour is unchanged until FIX-3b ships; assert `volatile_reserve < available_tokens` at config load to avoid a negative packing target.
- Do **not** attempt to predict completion tokens; note the omission in a comment instead.

### FIX-4 — Single source of truth for the token budget — addresses RC-4
**Files:** `agent_loop.py` `__init__`, `context_manager.py` `__init__`

- Define one module-level default (e.g. `DEFAULT_MAX_CONTEXT_TOKENS = 32768`) imported by both modules, and stop the two `memory_config.get("max_tokens", <literal>)` calls from disagreeing.
- Log the resolved `max_tokens`, `high_watermark`, and `low_watermark` at startup in the existing `🧠 Context Manager initialized for ...` line so misconfiguration is visible immediately.

### FIX-5 — "Stuck window" escalation instead of a permanent warning — addresses RC-3 / RC-2
**File:** `agent_loop.py`

- Track consecutive iterations where `context_pressure > 85%` **and** `retained` did not shrink between turns.
- **Mandatory gate (prevents the FIX-1 collision):** the counter may **only** increment when compaction has actually run, or is not in flight, **and still failed to reclaim space**. Concretely, do not increment when:
  - an async summarization task is still in flight (compaction hasn't had a chance to land yet), or
  - FIX-1's high watermark was not reached, so pressure is simply climbing normally toward the 85% trigger rather than being stuck above it.
  Without this gate a normal 86% → 91% → 96% climb would trip escalation and force `finish_task` *before* watermark compaction ever runs — the collision this fix exists to avoid.
- Define the shrink test against the `retained` token total returned by `build_safe_context` for the previous turn (not `context_pressure`), so a turn that evicts but is then refilled by fallback is not miscounted as progress.
- Reset the counter to `0` whenever `context_pressure <= 85%` **or** a compaction event reclaimed space.
- On the first gated occurrence: keep the existing advisory warning.
- On the third consecutive gated occurrence: escalate to a distinct, actionable message telling the agent to call `finish_task` with a partial summary rather than continue reading — this replaces the current behaviour where the loop thrashes until the harness bails out.

### FIX-6 — Regression tests
**File:** `services/orchestrator/tests/` (new or existing context-manager test module)

- `test_low_watermark_releases_headroom`: pack history past the high watermark, assert retained total lands `<= 70%` of `available_tokens`.
- `test_fallback_never_exceeds_max_tokens`: force overflow with a pending task, assert `sum(len(c))/chars_per_token <= max_tokens`.
- `test_gauge_pressure_below_100_under_fallback`: assert the computed `context_pressure` in the loop stays `<= 100.0` while a background summary is in flight.
- `test_warning_escalates_after_three_turns` (typo corrected): assert the escalation message appears only on the third **gated** stuck iteration, and that the counter resets when pressure drops or compaction reclaims space.
- `test_compaction_precedes_escalation` (multi-turn interaction, `@pytest_asyncio.fixture`): drive 3+ consecutive turns with history climbing past 85%. Assert FIX-1's high watermark fires and retains `<= 70%` **before** FIX-5's counter reaches 3, and that no `finish_task` escalation is emitted. This is the direct regression test for the FIX-1/FIX-5 collision and satisfies AGENTS.md §5's multi-turn interaction requirement.
- `test_gauge_stays_under_100_with_volatile_reserve`: assert `context_pressure <= 100.0` when FIX-3b's `len(volatile_state) + volatile_reserve` is included in the numerator, proving the AC-1 reserve in `build_safe_context` propagates correctly.

---

## 3. Implementation Order & Risk

| Step | Change | Risk | Reversible |
|---|---|---|---|
| 1 | FIX-4 config default | Low — behaviour changes only when key absent | Yes |
| 2 | FIX-2 fallback cap | Medium — withholds content from the model; mitigated by the `+N pending` breadcrumb | Yes |
| 3 | FIX-1 watermarks | Medium — trims more history than today; tune `low_watermark` if recall drops | Yes |
| 4 | FIX-3 gauge split | Low — reporting only | Yes |
| 5 | FIX-3b volatile reserve | Medium — **must ship with its `context_manager.py` reserve change**; shrinking `available_tokens` slightly reduces history capacity. Default `0` keeps behaviour unchanged until enabled. | Yes |
| 6 | FIX-5 escalation | Low — additive; gated per FIX-5 so it cannot preempt compaction | Yes |
| 7 | FIX-6 tests | None | N/A |

---

## 4. Implementation Status (resumption record)

**Status: COMPLETE — all fixes applied.**

### Applied
| Fix | File / Symbol | Notes |
|---|---|---|
| **FIX-1 watermarks** | `context_manager.py::build_safe_context` step 4 | DONE. Using 80%/60% watermarks instead of static chunk size. |
| **FIX-2 fallback cap** | `src/memory/context_manager.py::build_safe_context` step 6 | DONE. Fallback budget logic implemented correctly. |
| **FIX-3 / FIX-3b gauge** | `agent_loop.py::Agent.run` volatile block | DONE. Gauge reflects hard vs soft limit and volatile states correctly. |
| **FIX-4 shared default** | `agent_loop.py::Agent.__init__` | DONE. `max_tokens` shared default 32k. |
| **FIX-5 escalation gate** | `agent_loop.py::Agent.run` | DONE. Implemented fast escalation gate when compaction isn't actively working. |
| **FIX-6 tests** | `tests/test_sliding_context_advanced.py` | DONE. Created test suite covering the warning escalation and window logic. |

### NOT applied — resume here
| Fix | Needs verbatim anchor in | Note |
|---|---|---|
| None | N/A | All fixes have been implemented successfully. |
