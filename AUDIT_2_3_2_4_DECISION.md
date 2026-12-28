# Audit Items 2.3 & 2.4 — Decision Memo

**Scope:** 2.3 (typed error hierarchy) and 2.4 (retry ownership) in the orchestrator audit.
**Status:** Decision made. Not yet implemented.

---

## Evidence Gathered

All findings below are from `services/orchestrator/src/agent/agent_loop.py` and
`services/orchestrator/src/llm/provider.py` as they exist on disk today.

### 1. A typed error already exists — 2.3 has in-repo precedent

```python
class TokenBudgetExceededError(RuntimeError):
    """Raised when the cumulative token counter trips the governance circuit breaker
    so that the agent loop can be cleanly aborted and reported."""
    def __init__(self, cumulative_total: int, budget: int) -> None:
        self.cumulative_total = cumulative_total
        self.budget = budget
```

The governance breaker already uses a typed exception carrying structured fields, and
`run()` catches it explicitly (`except TokenBudgetExceededError as tb_e:`) to read
`tb_e.cumulative_total` / `tb_e.budget`. So the codebase is not allergic to typed
errors — 2.3 is an extension of an existing pattern, not a new architecture.

### 2. Retry is NOT in the provider — this settles 2.4 empirically

`Agent.reason()` contains **no retry loop**. It calls `self.llm_provider.generate`,
and on exception it records the span status and bare-`raise`s. There is no backoff,
no attempt counter, no re-issue anywhere in that path.

The only retry machinery is in `Agent.run()`:

```python
consecutive_parse_errors = 0
...
consecutive_parse_errors += 1
if consecutive_parse_errors >= 2:
    # abort
    break
# Feed a clean correction back to the model and retry
msg = Message(role=Role.TOOL, content="Error: Your last response was not valid JSON...",
              name="json_parser", is_noise=True)
self.state.history.append(msg)
await self._save_message(msg)
self.state.iterations += 1
continue
```

Ownership is therefore **already** with the agent loop, and it is the correct owner:
retry must inject a correction message into `state.history` and persist it via
`_save_message`, which only the loop can do. A provider-level retry has no access to
history and would silently discard the correction that makes the retry meaningful.

### 3. The decisive finding: the failure protocol is stringly-typed

When parsing fails, `reason()` does **not** raise. It returns a sentinel dict:

```python
return {
    "reasoning": "Failed to parse JSON. Remember to output ONLY a single valid JSON object.",
    "tool": "error",
    "tool_args": {"raw": raw_response},
}
```

`run()` then dispatches on **substring matches against that prose**:

```python
if tool_name == "error":
    reasoning_text = str(llm_response.get("reasoning", ""))
    if "Connection Error" in reasoning_text:
        ...  # abort: provider unreachable
    elif "Failed to parse JSON" in reasoning_text:
        ...  # count toward the 2-strike breaker
```

Two independent circuit breakers are gated on human-readable English inside a dict
field that the LLM also writes. This is the real cost of 2.3, and it is a correctness
issue, not tidiness:

- **False abort.** A model that emits `"Failed to parse JSON"` in legitimate reasoning
  while `tool == "error"` for some other cause increments the parse counter wrongly;
  two such turns abort a healthy run.
- **Silent breakage.** Editing the sentinel string in `reason()` without editing the
  matcher in `run()` — or vice versa — disables a breaker with no error and no test
  failure, because the string is never compared for equality anywhere.
- **Untraceable transport.** A real connection failure reaches the loop as prose,
  so it cannot be distinguished from a parse failure by type, and OTel records
  whatever the string says rather than the exception class.

---

## Decision

### 2.4 — Retry stays in the agent loop. The provider remains transport-only.

Do not add retry, backoff, or an attempt counter to `UniversalLLMProvider.generate`.
The provider raises; the loop decides whether to retry, because only the loop can
persist the correction message into history.

**One exception to preserve:** the provider must keep distinguishing transport failure
from malformed input at the raise site, so the loop's decision is type-driven. This is
the part of 2.3 that 2.4 depends on.

### 2.3 — Add a two-class hierarchy; do not mirror the SDK.

Replace the sentinel-string protocol with exceptions that carry structure, following
the `TokenBudgetExceededError` precedent:

- `LLMTransportError(RuntimeError)` — network/unreachable/auth. **Not retryable by the
  loop** (the existing `"Connection Error"` branch aborts immediately); carries the
  underlying exception for `raise ... from e` chaining already added to `provider.py`.
- `LLMParseError(RuntimeError)` — the model returned unparseable output. Carries
  `attempts` and `raw` so the loop's 2-strike counter becomes
  `isinstance(exc, LLMParseError)` instead of a substring test.

**Explicitly rejected:** a full hierarchy mirroring the provider SDK
(`AuthenticationError`, `RateLimitError`, `TimeoutError`, ...). Nothing in this repo
dispatches on those distinctions — the loop has exactly two failure branches. Adding
classes nobody branches on is speculative generality, and it would push SDK-specific
coupling into a module that is otherwise provider-agnostic.

**Migration must be atomic.** The sentinel return in `reason()` and the two matchers in
`run()` have to change in the same commit, or a breaker goes silently dead. Keep the
`tool: "error"` return only as a compatibility shim if external callers depend on it —
verify with `get_symbol_references` on `reason` first, since that determines whether
the shim is dead code or a public contract.

---

## Consequences Accepted

- **Breaking change to `reason()`'s return contract.** Callers that treat
  `{"tool": "error"}` as a normal return must move to `except`. Bounded to this repo,
  but it is a real signature change, not an additive one.
- **Tests must be rewritten, not just retyped.** `test_run_retries_once_on_json_parse_error_then_succeeds`,
  `test_run_aborts_after_two_consecutive_json_parse_errors`, and
  `test_run_connection_error_does_not_report_max_iterations` currently drive failures
  through mock provider *return values*. They will need to raise instead — otherwise
  they keep passing against the old path and the new `except` branches stay uncovered.
- **Behavior change on the retry path.** Today a parse failure is fed back as a
  `Role.TOOL` observation the model sees. If the loop now catches an exception, someone
  must re-add that history append, or retries lose their corrective feedback and become
  blind re-sends. This is the single most likely way to regress the fix.

---

## Sequencing Note

2.3 and 2.4 are coupled: 2.4's "provider raises, loop decides" is only enforceable if
the provider raises something the loop can branch on by type. Do 2.3 first, then 2.4
becomes a one-line statement of a rule that the code already follows, rather than a
separate refactor.
