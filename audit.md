# Error Handling Audit — `provider.py`

**File:** `services/orchestrator/src/llm/provider.py`  
**Classes:** `UniversalLLMProvider`, `MockLLMProvider`  
**Date:** 2025-07-14

---

## 1. Strengths

| Area | Detail |
|---|---|
| **API call isolation** | `generate()` wraps the entire SDK call in `try/except Exception`, catching network, auth, and model errors in one guard. |
| **Non-critical op isolation** | `_ensure_phoenix_tracing()` and `_log_token_usage()` each have their own `try/except` so observability failures never crash the agent loop. |
| **Defensive getattr** | `_log_token_usage` uses `getattr(..., default)` throughout, tolerating missing fields in varying API response shapes. |
| **Specific exception catch (Azure path)** | The Azure `/responses` branch catches `KeyError, IndexError, AttributeError` separately from the outer blanket catch, giving a more precise fallback. |
| **Error logging before re-raise** | In `generate()`, the exception is logged (`logger.error`) before being wrapped and re-raised, aiding post-mortem. |

---

## 2. Weaknesses & Risk Areas

### 2.1 — No error handling in `__init__`
- Import of `azure.identity`, construction of `DefaultAzureCredential`, and `get_bearer_token_provider` can raise. There is **zero** `try/except` around Azure auth setup. A missing Azure workload identity or network hiccup will crash at construction time with an opaque traceback.
- `OpenAI(...)` client construction itself could raise (bad base_url, malformed proxy). No validation or catch.
- **Impact:** High — the application may fail on import/instantiation with no contextual log.

### 2.2 — Exception chaining lost in `generate()`
```python
raise RuntimeError(f"LLM Provider unreachable: {e}")
```
The original exception `e` is **not chained** (missing `from e`). The caller loses the root-cause traceback (e.g. `httpx.ConnectTimeout`, `openai.AuthenticationError`).
- **Recommendation:** `raise RuntimeError(...) from e`

### 2.3 — No distinction of error categories
All failures (DNS, timeout, auth, rate-limit, 4xx, 5xx) collapse into a single `RuntimeError`. Downstream retry logic cannot differentiate between a transient 429 and a permanent 401.
- **Recommendation:** Catch `httpx.TimeoutException`, `httpx.ConnectError`, `openai.AuthenticationError`, `openai.RateLimitError` separately and either re-raise typed exceptions or attach error codes.

### 2.4 — No retry / back-off logic
Transient network blips or provider 5xx errors will fail immediately. Many production LLM integrations include 1–3 retries with exponential back-off.

### 2.5 — Broad `except Exception` in `generate()`
The blanket catch also swallows programming errors (`TypeError`, `AttributeError` from a bad `messages` shape). These should surface as bugs, not as "LLM Provider unreachable."

### 2.6 — `MockLLMProvider.generate()` — no input validation
- Accepts any `context` list without verifying it is non-empty or well-formed. In a test that accidentally passes `[]`, the mock will silently return a canned response rather than failing loudly.

### 2.7 — `_log_token_usage` — silent OTel failure
If OpenTelemetry is not configured, `trace.get_current_span()` returns a No-op span, so the guard `current_span.is_recording()` handles it. However, if the `opentelemetry` package is **not installed at all**, the top-level `from opentelemetry import trace` at module level will raise `ImportError` and prevent the entire module from loading. This is a packaging concern rather than a runtime error-handling gap, but worth noting.

### 2.8 — No input validation of constructor parameters
- `endpoint_url` is not validated (empty string, missing scheme).
- `model` is not checked for emptiness.
- `chars_per_token` is cast to `float` but a `ValueError` (e.g. `chars_per_token="abc"`) will propagate unhandled.

---

## 3. Summary Scorecard

| Criterion | Status |
|---|---|
| Critical path (`generate`) protected | ✅ Yes (broad) |
| Non-critical paths isolated (tracing, logging) | ✅ Yes |
| Exception chaining preserved | ❌ No (`from e` missing) |
| Typed / granular error handling | ❌ No (single catch-all) |
| Retry / idempotency strategy | ❌ None |
| Constructor error safety | ❌ No guards |
| Defensive attribute access | ✅ Yes (`getattr` with defaults) |
| Error context in log messages | ⚠️ Partial (message included, type/trace lost) |

**Overall:** The module has *basic* error handling around the happy-path API call, but lacks the structured, typed, and recoverable error strategy expected in a production LLM gateway. The most actionable improvements are: **(1)** add `from e` exception chaining, **(2)** add guards in `__init__`, and **(3)** introduce typed exception handling or a small error-enum for downstream retry decisions.
