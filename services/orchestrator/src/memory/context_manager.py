"""Sliding window context manager with model-routed compaction.

The context manager no longer accepts a ``llm_config`` dict for token-estimation
parameters.  Instead it interrogates the assigned ``llm_provider`` for
``chars_per_token`` and ``model``, keeping the memory layer decoupled from the
config parser entirely.

Batch Eviction (Chunking) & Async Background Routing
----------------------------------------------------
To maximize LLM prefix-cache retention and eliminate latency, the manager
accumulates dropped messages and triggers a background summarization task
only when the buffer reaches ``compaction_chunk_size``. 

During this async execution, the flagship model continues working without 
blocking. When the background task resolves, the new summary is merged and 
the exact object IDs of the summarized messages are pruned from history.
"""
import asyncio
from dataclasses import dataclass
import os
import json
from typing import List, Dict, Any, Optional, Tuple, cast

import logging
from opentelemetry import trace
from opentelemetry.trace import get_current_span
from services.orchestrator.src.agent.state import AgentState, Role, Message
from services.orchestrator.src.memory.persistence import (
    MessageStore, 
    serialize_message, 
    deserialize_message
)
from services.orchestrator.src.memory.semantic_graph import SemanticGraphStore
from services.orchestrator.src.rag.vector_store import LocalVectorStore

logger = logging.getLogger(__name__)

tracer = trace.get_tracer(__name__)

_MODEL_MISSING_MARKERS = (
    "model not found",
    "not found",
    "no such model",
    "does not exist",
    "model not pulled",
    "manifest for",
    "unknown model",
    "unknown: model",
    "404",
)

@dataclass(frozen=True)
class PruneCandidate:
    message_id: int          # id(msg)
    reason: str              # e.g., "superseded_retry"
    chars_saved: int

@dataclass(frozen=True)
class CompactionSnapshot:
    snapshot_ids: frozenset[int]
    summary_at_time: str
    dropped_text: str
    created_at: float


class SlidingContextManager:
    """Manages the token window with batch-eviction compaction for cache retention.

    Key design change (Batch Eviction / Chunking):
        Instead of calling the compaction model on *every* overflow event, the
        manager accumulates dropped messages in ``_pending_compaction`` and only
        triggers an LLM summarization call once the buffer length reaches
        ``compaction_chunk_size`` (default **7**, configurable via
        ``memory_config["compaction_chunk_size"]``).

        Between compaction events the running summary prefix remains byte-
        identical, which keeps provider-side prompt caches (vLLM, Ollama,
        OpenAI, etc.) warm for that many iterations.
    """

    def __init__(
        self,
        memory_config: Dict[str, Any],
        model_name: str,
        llm_provider: Any,
        state: AgentState,
        llm_config: Optional[Dict[str, Any]] = None,
        max_tokens: int = 32768, 
        summary_budget: int = 4096,
        message_store: Optional[MessageStore] = None,
        semantic_graph: Optional[SemanticGraphStore] = None,
        vector_store: Optional[LocalVectorStore] = None,
        workspace_root: Optional[str] = None,
    ) -> None:
        self.max_tokens = int(memory_config.get("max_tokens", max_tokens))
        self.llm_provider = llm_provider

        self.chars_per_token: float = float(getattr(llm_provider, "chars_per_token", 3.5))
        self.model_name: str = getattr(llm_provider, "model", model_name or "")

        self.state = state
        self.summary_budget = summary_budget

        # Feature gate: Only attach store if ORCH_PERSIST=1
        self._store = message_store if os.environ.get("ORCH_PERSIST") == "1" else None
        self._semantic_graph = semantic_graph
        self._vector_store = vector_store
        self.workspace_root = workspace_root
        # Ensure we have a session key if persistence is active
        if self._store and not self.state.run_id:
            logger.warning("ORCH_PERSIST=1 but no run_id found in AgentState. Persistence disabled.")
            self._store = None

        # --- Batch Eviction configuration ---
        self.compaction_chunk_size: int = int(
            memory_config.get("compaction_chunk_size", 7)
        )
        self.retain_recent_observations: int = int(
            memory_config.get("retain_recent_observations", 2)
        )

        # --- FIX-1: high/low watermark eviction (hysteresis) ---
        # High watermark defaults to 0.85 (NOT 1.00) so compaction fires before
        # the loop is pinned at the ceiling and before FIX-5's stuck-window
        # counter can escalate. Invariant: low < high <= 1.0.
        self.compaction_high_watermark: float = float(
            memory_config.get("compaction_high_watermark", 0.85)
        )
        self.compaction_low_watermark: float = float(
            memory_config.get("compaction_low_watermark", 0.70)
        )
        if not (0 < self.compaction_low_watermark < self.compaction_high_watermark <= 1.0):
            logger.warning(
                "[Config] Invalid watermarks (low=%s, high=%s); requiring "
                "0 < low < high <= 1.0. Falling back to 0.70/0.85.",
                self.compaction_low_watermark,
                self.compaction_high_watermark,
            )
            self.compaction_high_watermark = 0.85
            self.compaction_low_watermark = 0.70

        # --- FIX-3b: volatile block reserve (AC-1 consistency) ---
        # Subtracted from `available_tokens` in build_safe_context so the gauge's
        # `len(volatile_state) + volatile_reserve` cannot push a full turn past
        # 100%. Default 0 keeps current behaviour until FIX-3b ships.
        self.volatile_reserve: int = max(
            0, int(memory_config.get("volatile_reserve", 0))
        )

        # Async State
        self._pending_task: Optional[asyncio.Task] = None
        self._pending_snapshot: Optional[CompactionSnapshot] = None

        self.last_compaction_token_overhead: int = 0

        self.compaction_disabled: bool = False
        self.compaction_disabled_reason: str = ""
        self._compaction_missing_warned: bool = False

        self._cached_system_key: Optional[Tuple[str, str, str]] = None
        self._cached_enriched_system_prompt: Optional[str] = None

        logger.info(
            f"🧠 Context Manager initialized for '{self.model_name}' "
            f"(Ratio: {self.chars_per_token} chars/token, Max: {self.max_tokens}, "
            f"Chunk: {self.compaction_chunk_size})"
        )

    def _normalize_model_name(self, model_name: str) -> str:
        name = model_name.lower()
        if "llama3" in name:
            return "llama3:8b"
        if "qwen" in name:
            return "qwen2.5-coder"
        return name

    @staticmethod
    def _is_error(content: str) -> bool:
        """Heuristic check for tool errors based on content prefix markers."""
        head = content[:200]
        return ("Error:" in head or "Security violation:" in head or content.strip().startswith("Error:"))

    def _estimate_tokens(self, text: str) -> int:
        return max(1, int(len(text) / self.chars_per_token))

    @staticmethod
    def _is_model_missing_error(exc: BaseException) -> bool:
        haystack = " ".join(
            str(part) for part in (getattr(exc, "args", ()) or ()) + (str(exc),) if part
        ).lower()
        return any(marker in haystack for marker in _MODEL_MISSING_MARKERS)

    def _raise_model_missing_alert(self, exc: BaseException) -> None:
        self.compaction_disabled = True
        model = self.model_name or "<unknown>"
        if self._is_model_missing_error(exc):
            self.compaction_disabled_reason = (
                f"Compaction is DISABLED: the configured compaction model "
                f"'{model}' is not available on the local server. "
                f"Context overflows will NOT be summarized and the working "
                f"context will keep growing. Download it to re-enable "
                f"compaction:  ollama pull {model}"
            )
        else:
            self.compaction_disabled_reason = (
                f"Compaction is DISABLED: the compaction provider could not "
                f"be used (model '{model}'). Context overflows will NOT be "
                f"summarized. Details: {exc}"
            )

        if not self._compaction_missing_warned:
            self._compaction_missing_warned = True
            logger.warning(
                "[Compaction-Disabled] %s",
                self.compaction_disabled_reason,
            )
        else:
            logger.debug(
                "[Compaction-Disabled] Recurring compaction failure suppressed: %s", exc
            )

    async def rehydrate(self, max_rows: int = 1000) -> None:
        """Called by the orchestrator daemon on startup before the agent loop begins."""
        if not self._store:
            return

        run_id = self.state.run_id
        
        try:
            # 1. Rehydrate message history
            # MessageStore.latest() already returns rows in CHRONOLOGICAL order
            # (it reverses after its `ORDER BY seq DESC` LIMIT window), so do not
            # reverse again here.
            rows = await self._store.latest(run_id, limit=max_rows)
            if rows:
                rehydrated_history: List[Message] = []
                for idx, r in enumerate(rows):
                    deserialized = deserialize_message(r.content)
                    if isinstance(deserialized, dict):
                        content = str(deserialized.get("content", ""))
                        name = deserialized.get("name")
                    else:
                        content = str(deserialized)
                        name = None
                    role = Role(r.role)

                    # Turn-0 user_goal is stored at seq=0 for UI history,
                    # but pinned in core_context by build_safe_context().
                    # Keyed on the authoritative seq value, not positional idx:
                    # a session with a single row is also a valid turn-0 case.
                    if getattr(r, "seq", None) == 0 and role == Role.USER:
                        if not self.state.user_goal:
                            self.state.user_goal = content
                        continue

                    rehydrated_history.append(
                        Message(role=role, content=content, name=name)
                    )
                self.state.history = rehydrated_history

            # 2. Rehydrate metadata (summary, user_goal)
            summary_meta = await self._store.get_meta(run_id, "summary")
            if summary_meta:
                self.state.summary = json.loads(summary_meta)

            goal_meta = await self._store.get_meta(run_id, "user_goal")
            if goal_meta:
                self.state.user_goal = goal_meta

            # 3. Rehydrate token budget
            self.state.total_tokens = await self._store.total_tokens(run_id)

        except Exception as e:
            logger.error("Failed to rehydrate session %s: %s", run_id, str(e), exc_info=True)
            # Fallback to ephemeral state if DB is corrupted
            self.state.history = []
            self.state.total_tokens = 0

    def _scrub_secrets(self, msg: dict) -> dict:
        """
        Stub for SecretsScrubber integration (Phase 1).
        Will recursively replace known API keys/connection strings with [REDACTED].
        """
        # TODO: Inject real SecretsScrubber dependency here
        return msg

    async def _persist_message(self, msg: dict, token_count: int) -> None:
        """Appends a single message to the durable journal with OTel correlation."""
        if not self._store:
            return

        try:
            # 1. Scrub secrets before serialization
            scrubbed_msg = self._scrub_secrets(msg)
            
            # 2. OTel Trace Correlation
            span = get_current_span()
            ctx = span.get_span_context()
            t_id = format(ctx.trace_id, '032x') if ctx.trace_id else None
            s_id = format(ctx.span_id, '016x') if ctx.span_id else None

            # 3. Determine next monotonic sequence ID
            seq = (await self._store.max_seq(self.state.run_id) or -1) + 1

            # 4. Write to SQLite
            await self._store.append(
                session_id=self.state.run_id,
                seq=seq,
                role=scrubbed_msg.get("role", "user"),
                content_json=serialize_message(scrubbed_msg),
                token_count=token_count,
                trace_id=t_id,
                span_id=s_id,
            )
        except Exception as e:
            # Log heavily but do not crash the agent loop if persistence fails
            logger.error("Failed to persist message seq to SQLite: %s", str(e), exc_info=True)

    async def append_message(self, msg: Message, token_count: int) -> None:
        """Main entry point for adding a message to the sliding window."""
        self.state.history.append(msg)
        self.state.total_tokens += token_count
        
       # Fire-and-forget persistent write (awaited to maintain sequence order)
        msg_dict = {"role": msg.role.value if hasattr(msg.role, "value") else str(msg.role), "content": msg.content, "name": msg.name}
        await self._persist_message(msg_dict, token_count)
        
        # Evaluate compaction...
        if self.state.total_tokens > self.max_tokens:
            pass
            # await self._chunked_compaction() # The compaction logic is handled later in the file inside build_safe_context()

    def compaction_status(self) -> Dict[str, Any]:
        base: Dict[str, Any] = {
            "disabled": self.compaction_disabled,
            "reason": self.compaction_disabled_reason,
            "model": self.model_name,
            "fix_hint": f"ollama pull {self.model_name}" if self._is_model_missing_for_model() else "",
            "pending_overflow": len(self._pending_snapshot.snapshot_ids) if self._pending_snapshot else 0,
            "chunk_size": self.compaction_chunk_size,
        }
        return base

    def _is_model_missing_for_model(self) -> bool:
        return "not available on the local server" in self.compaction_disabled_reason

    async def _generate_summary(
        self, existing_summary: str, dropped_text: str, available_tokens: int = 0, messages_dropped: int = 0
    ) -> str:
        """Calls the LLM in plain-text mode to summarize the dropped history.

        The ``dropped_text`` parameter is a pre-serialized string built by the
        caller (``build_safe_context``), so this method never touches Message
        objects and holds zero references into ``state.history``.

        Wraps the LLM call in a dedicated ``context_compaction`` OpenTelemetry span.

        OpenInference semantic conventions are applied:
        https://github.com/Arize-ai/openinference

        The ``llm.task`` attribute is set to ``context_compaction`` so that
        Phoenix dashboards can split reasoning vs. compaction spend.
        """
        from services.orchestrator.src.prompts import load_prompt

        template = load_prompt("compaction_v1")
        prompt = template.format(
            existing_summary=existing_summary if existing_summary else "None",
            dropped_text=dropped_text,
        )

        context = [{"role": "system", "content": prompt}]
        prompt_tokens = self._estimate_tokens(prompt)

        with tracer.start_as_current_span("context_compaction") as compaction_span:
            compaction_span.set_attribute("llm.task", "context_compaction")
            compaction_span.set_attribute("compaction.mechanism", "async_background")
            compaction_span.set_attribute("compaction.messages_dropped", messages_dropped)
            compaction_span.set_attribute("compaction.chunk_size", int(self.compaction_chunk_size))
            compaction_span.set_attribute("compaction.available_tokens_before", int(available_tokens))
            compaction_span.set_attribute("compaction.max_window_tokens", int(self.max_tokens))
            compaction_span.set_attribute("llm.provider", type(self.llm_provider).__name__)
            compaction_span.set_attribute(
                "llm.model_family", self._normalize_model_name(self.model_name)
            )

            try:
                # Wrap the blocking synchronous SDK call to yield to the event loop
                response = await asyncio.get_running_loop().run_in_executor(
                    None, 
                    lambda: self.llm_provider.generate(context, require_json=False).strip()
                )
            except Exception as exc:
                compaction_span.set_status(
                    trace.Status(trace.StatusCode.ERROR, f"Compaction LLM call failed: {exc}")
                )
                compaction_span.record_exception(exc)
                compaction_span.set_attribute("llm.token_count.prompt", int(prompt_tokens))
                compaction_span.set_attribute("llm.token_count.completion", 0)
                compaction_span.set_attribute("llm.token_count.total", int(prompt_tokens))
                compaction_span.set_attribute("compaction.token_overhead", int(prompt_tokens))

                self._raise_model_missing_alert(exc)
                self.last_compaction_token_overhead = int(prompt_tokens)
                raise  # Re-raise so the caller can handle task failure gracefully

            if self.compaction_disabled:
                self.compaction_disabled = False
                self.compaction_disabled_reason = ""

            completion_tokens = self._estimate_tokens(response)
            total_tokens = prompt_tokens + completion_tokens

            compaction_span.set_attribute("llm.token_count.prompt", int(prompt_tokens))
            compaction_span.set_attribute("llm.token_count.completion", int(completion_tokens))
            compaction_span.set_attribute("llm.token_count.total", int(total_tokens))
            compaction_span.set_attribute("compaction.summary_length_before", len(existing_summary or ""))
            compaction_span.set_attribute("compaction.summary_length_after", len(response or ""))
            compaction_span.set_attribute("compaction.token_overhead", int(total_tokens))

            logger.info(
                f"[Governance] Async Background Compaction: {prompt_tokens} prompt + "
                f"{completion_tokens} completion = {total_tokens} total tokens "
                f"for {messages_dropped} dropped messages."
            )

            self.last_compaction_token_overhead = int(total_tokens)
            return response

    def build_safe_context(self, state: Any, system_prompt: str) -> List[Dict[str, str]]:
        """Build the LLM-ready context window using batch-eviction compaction.

        Strategy (Batch Eviction / Chunking + Async Background Routing):
        1. If a previous background compaction task has resolved, perform
           differential reintegration: merge the summary and prune only the
           snapshot IDs from history (new messages are preserved).
        2. Walk history newest→oldest, fitting messages into the token budget.
        3. When overflow reaches ``compaction_chunk_size``, dispatch an async
           background summarization task on the secondary model.
        4. While the task is in flight, inject the raw overflow as a non-
           blocking fallback so the flagship never stalls.
        """
        # --- Semantic & Episodic Memory Read Path (cached per run/goal for KV prefix cache) ---
        cache_key = (self.state.run_id, self.state.user_goal or "", system_prompt)
        if self._cached_system_key != cache_key or self._cached_enriched_system_prompt is None:
            semantic_rules = ""
            if self._semantic_graph:
                try:
                    # Kuzu's execute() is annotated to return a union of
                    # list/dict/QueryResult, which poisons the row projection
                    # below (row would bind to a union of non-indexable types).
                    # The driver actually yields tuple rows, so pin the local
                    # to Any rather than casting at each use site.
                    pref_results: Any = self._semantic_graph.conn.execute(
                        "MATCH (u:User {id: 'default_user'})-[r:PREFERS]->(t:Tool) "
                        "WHERE r.valid_until IS NULL "
                        "RETURN DISTINCT t.name, max(r.weight) AS w "
                        "ORDER BY w DESC, t.name ASC LIMIT 30"
                    )
                    prefs = list(dict.fromkeys(row[0] for row in pref_results if row))
                    if prefs:
                        semantic_rules += f"\n\n[USER PREFERENCES]\nPreferred tooling conventions: {', '.join(prefs)}"
                except Exception as e:
                    logger.warning(f"Failed to retrieve semantic graph facts: {e}")

            episodic_rules = ""
            if getattr(self, '_vector_store', None) and self.state.user_goal:
                try:
                    if self._vector_store and self.state.user_goal is not None:
                        episodes = cast(
                            list,
                            self._vector_store.search_episodes(
                                self.state.user_goal, self.workspace_root or ".", limit=3
                            ),
                        )

                        if episodes:
                            successes = [e for e in episodes if isinstance(e, dict) and e.get("outcome") == "success"]
                            failures = [e for e in episodes if isinstance(e, dict) and e.get("outcome") == "failure"]

                            if successes:
                                episodic_rules += "\n\n[VERIFIED PATTERNS: Successful past trajectories for similar tasks]\n"
                                import typing
                                for ep in successes:
                                    raw_traj = json.loads(str(ep.get("trajectory", "[]")))
                                    traj = typing.cast(List[Dict[str, Any]], raw_traj)
                                    chain = " -> ".join(
                                        [str(t.get("tool", "action")) for t in traj if isinstance(t, dict) and "tool" in t]
                                    )
                                    episodic_rules += f"- Goal: {ep.get('task_summary', 'Unknown')}\n  Successful Tool Chain: {chain}\n"

                            if failures:
                                episodic_rules += "\n\n[KNOWN PITFALLS: Past failures to avoid]\n"
                                import typing
                                for ep in failures:
                                    raw_traj = json.loads(str(ep.get("trajectory", "[]")))
                                    traj = typing.cast(List[Dict[str, Any]], raw_traj)
                                    chain = " -> ".join(
                                        [str(t.get("tool", "action")) for t in traj if isinstance(t, dict) and "tool" in t]
                                    )
                                    episodic_rules += f"- Goal: {ep.get('task_summary', 'Unknown')}\n  Failed Tool Chain: {chain} (Do not repeat this exact sequence)\n"
                except Exception as e:
                    logger.warning(f"Failed to retrieve episodic vector context: {e}")

            self._cached_enriched_system_prompt = system_prompt + semantic_rules + episodic_rules
            self._cached_system_key = cache_key

        enriched_system_prompt = self._cached_enriched_system_prompt

        # 1. Differential Reintegration (id-based prune, immune to __eq__)
        if self._pending_task is not None and self._pending_task.done():
            try:
                new_summary = self._pending_task.result()
                if new_summary and self._pending_snapshot:
                    state.summary = (
                        f"{state.summary}\\n{new_summary}".strip()
                        if state.summary
                        else new_summary
                    )
                    snap_ids = self._pending_snapshot.snapshot_ids
                    state.history = [m for m in state.history if id(m) not in snap_ids]
                    logger.info(
                        f"[Compaction-Background] Reintegrated summary for "
                        f"{len(snap_ids)} messages."
                    )
            except Exception as exc:
                logger.error(f"Background compaction task failed: {exc}")
            finally:
                self._pending_task = None
                self._pending_snapshot = None

        # 2. Pin the Core Prompts (Utilizing the Enriched Prompt)
        core_context = [
            {"role": "system", "content": enriched_system_prompt},
            {"role": "user", "content": state.user_goal},
        ]
        core_tokens = sum(self._estimate_tokens(msg["content"]) for msg in core_context)

        # 3. Pin the Running Summary (if it exists)
        summary_context: List[Dict[str, str]] = []
        summary_tokens = 0
        if state.summary:
            summary_context = [
                {"role": "system", "content": f"Summary of earlier actions:\\n{state.summary}"}
            ]
            summary_tokens = self._estimate_tokens(summary_context[0]["content"])

        # --- FIX-3b: reserve room for the volatile block measured by the gauge ---
        # The agent loop appends ledger + critique + contract AFTER measuring, so
        # without this subtraction a full turn reads 101-104% and violates AC-1.
        # FIX-1 watermarks and the FIX-2 fallback_budget both derive from this same
        # value, so the reserve propagates through every packing target.
        # Capped PROPORTIONALLY, not as a fixed constant: a hardcoded reserve
        # (e.g. 500 tokens) would zero out `available_tokens` in small windows
        # and break tight unit-test budgets.
        reserve = min(self.volatile_reserve, int(self.max_tokens * 0.15))
        available_tokens = self.max_tokens - core_tokens - summary_tokens - reserve
        if available_tokens <= 0:
            logger.warning(
                "[Context] Non-positive packing target (max=%d, core=%d, summary=%d, "
                "reserve=%d). Falling back to a %d-token window.",
                self.max_tokens,
                core_tokens,
                summary_tokens,
                reserve,
                max(512, self.max_tokens // 2),
            )
            available_tokens = max(512, self.max_tokens // 2)

        # 4. Process history newest to oldest (batch-aligned trimming for KV prefix cache)
        retained_history: List[Dict[str, str]] = []
        overflow_messages: List[Any] = []
        current_tokens = 0

        # Compute a stable batch-aligned set of tool message IDs to trim.
        # Between multiples of compaction_chunk_size, this set does not change,
        # keeping the entire prior message prefix byte-identical for Ollama's KV cache.
        tool_msg_ids = [
            id(m)
            for m in state.history
            if (m.role.value if hasattr(m.role, "value") else str(m.role)) == "tool"
        ]
        eligible_to_trim = max(0, len(tool_msg_ids) - self.retain_recent_observations)
        batch_size = max(1, self.compaction_chunk_size)
        trim_count = (eligible_to_trim // batch_size) * batch_size
        trimmed_tool_ids = set(tool_msg_ids[:trim_count])

        max_single_obs_tokens = max(64, min(512, int(available_tokens * 0.6)))
        max_chars = int(max_single_obs_tokens * self.chars_per_token)

        for msg in reversed(state.history):
            content = msg.content
            role_str = msg.role.value if hasattr(msg.role, "value") else str(msg.role)

            if role_str == "tool":
                if id(msg) in trimmed_tool_ids:
                    status = "error" if self._is_error(msg.content) else "ok"
                    content = (
                        f"[Stale Observation Trimmed: {msg.name}] "
                        f"status={status} length={len(msg.content)}"
                    )
                else:
                    obs_body = msg.content
                    if getattr(msg, "name", None) != "review_plan" and len(obs_body) > max_chars:
                        obs_body = (
                            obs_body[:max_chars]
                            + f"\n\n[Truncated {len(obs_body) - max_chars} chars to fit context window. "
                            "Narrow your query or use a smaller limit.]"
                        )
                    content = (
                        f"Tool '{msg.name}' Observation:\n{obs_body}\n\n"
                        "What is your next action?"
                    )
                mapped_role = "user"
            else:
                mapped_role = role_str

            msg_tokens = self._estimate_tokens(content)

            if current_tokens + msg_tokens > available_tokens:
                overflow_messages.insert(0, msg)
            else:
                retained_history.insert(0, {"role": mapped_role, "content": content})
                current_tokens += msg_tokens

        # --- FIX-1: second-pass eviction to the low watermark (RC-2) ---
        # The fill above has zero hysteresis: it stops flush against
        # `available_tokens`, so headroom never exceeds one message and the
        # agent loop stays pinned near 99% firing the warning every turn.
        # A non-empty `overflow_messages` is the proof the ceiling was hit.
        target_tokens = int(available_tokens * self.compaction_high_watermark)
        release_tokens = int(available_tokens * self.compaction_low_watermark)
        if overflow_messages and current_tokens > release_tokens:
            evicted = 0
            while retained_history and current_tokens > release_tokens:
                oldest = retained_history[0]
                # Single-message floor: NEVER empty the window. The newest turn
                # is always retained; if it alone exceeds the release target it is
                # truncated with the existing breadcrumb style instead of dropped.
                if len(retained_history) == 1:
                    keep_chars = max(256, int(release_tokens * self.chars_per_token))
                    if self._estimate_tokens(oldest["content"]) <= keep_chars:
                        break
                    dropped_chars = len(oldest["content"]) - keep_chars
                    oldest["content"] = (
                        oldest["content"][:keep_chars]
                        + f"\n\n[Stale Observation Trimmed: {dropped_chars} chars released "
                        "to restore context headroom. Narrow your query.]"
                    )
                    current_tokens = self._estimate_tokens(oldest["content"])
                    break
                current_tokens -= self._estimate_tokens(oldest["content"])
                # overflow_messages is chronological (oldest-first) because the
                # newest->oldest walk uses insert(0, ...). Appending to the END
                # preserves that order — never reverse or prepend, or the async
                # summarizer reads history backwards. Nothing is discarded: these
                # items still reach `_classify_for_pruning` and the FIX-2 fallback.
                overflow_messages.append(
                    Message(
                        role=Role(oldest["role"]),
                        content=oldest["content"],
                        name=None,
                    )
                )
                retained_history.pop(0)
                evicted += 1
            if evicted:
                logger.info(
                    "[Compaction-Watermark] Released %d message(s) to reach the low "
                    "watermark: %d retained tokens <= %d (target %d, high=%.2f, low=%.2f).",
                    evicted,
                    current_tokens,
                    release_tokens,
                    target_tokens,
                    self.compaction_high_watermark,
                    self.compaction_low_watermark,
                )

        surviving_overflow = overflow_messages

        # 5. Trigger Async Compaction (only if no task already in flight)
        if overflow_messages and self._pending_task is None:
            
            surviving_overflow, pruned = self._classify_for_pruning(overflow_messages)
            
            if pruned:
                total_chars = sum(p.chars_saved for p in pruned)
                logger.info(
                    f"[Prune] Dropped {len(pruned)} of {len(overflow_messages)} overflow messages "
                    f"({total_chars} chars) before compaction. Reasons: {[p.reason for p in pruned]}"
                )
                if (span := trace.get_current_span()).is_recording():
                    span.set_attribute("compaction.pruned_messages", len(pruned))
                    span.set_attribute("compaction.pruned_chars", total_chars)
            
            if not surviving_overflow:
                return core_context + summary_context + retained_history

            # --- Pre-Compaction Heuristic Noise Filtering ---
            non_noise_overflow: List[Any] = []
            noise_filtered_count = 0
            for m in surviving_overflow:
                if getattr(m, "is_noise", False):
                    noise_filtered_count += 1
                else:
                    non_noise_overflow.append(m)

            if noise_filtered_count:
                logger.info(
                    f"[Noise-Filter] Stripped {noise_filtered_count} of "
                    f"{len(surviving_overflow)} overflow messages tagged as noise "
                    f"before compaction."
                )
            surviving_overflow = non_noise_overflow
            # ---------------------------------------------------------------

            if not surviving_overflow:
                return core_context + summary_context + retained_history

            if len(surviving_overflow) >= self.compaction_chunk_size:
                logger.info(
                    f"Compaction threshold reached ({len(surviving_overflow)} >= "
                    f"{self.compaction_chunk_size}). Dispatching async background task..."
                )

                snapshot_ids = frozenset(id(m) for m in surviving_overflow)
                dropped_text = "\n".join(
                    f"{m.role.value if hasattr(m.role, 'value') else str(m.role)}: {m.content}"
                    for m in surviving_overflow
                )

                self._pending_snapshot = CompactionSnapshot(
                    snapshot_ids=snapshot_ids,
                    summary_at_time=state.summary or "",
                    dropped_text=dropped_text,
                    created_at=asyncio.get_running_loop().time(),
                )

                self._pending_task = asyncio.create_task(
                    self._generate_summary(
                        existing_summary=state.summary or "",
                        dropped_text=dropped_text,
                        available_tokens=int(available_tokens),
                        messages_dropped=len(surviving_overflow),
                    )
                )

        # 6. Non-Blocking Fallback or Normal Return
        #    FIX-2: the fallback is TOKEN-CAPPED. Previously every surviving
        #    overflow message was injected verbatim while an async summary was
        #    in flight, ballooning the prompt far past self.max_tokens (observed
        #    a 204% gauge reading). Budget headroom is computed from
        #    available_tokens, which ALREADY excludes core_tokens and
        #    summary_tokens, so those are not subtracted again.
        if self._pending_task is not None and overflow_messages:
            _breadcrumb_tokens = 24
            fallback_budget = max(0, available_tokens - current_tokens - _breadcrumb_tokens)
            raw_fallback: List[Dict[str, str]] = []
            withheld = 0
            used_budget = 0
            for m in surviving_overflow:
                role_str = m.role.value if hasattr(m.role, "value") else str(m.role)
                content = m.content
                if role_str == "tool":
                    content = f"Tool '{m.name}' Observation:\n{m.content}\n\nWhat is your next action?"
                    role_str = "user"
                msg_tokens = self._estimate_tokens(content)
                if used_budget + msg_tokens > fallback_budget:
                    # Stop at the first message that does not fit; order is
                    # chronological (oldest-first), so the remainder is the
                    # newest overflow. Withhold it behind a breadcrumb below.
                    withheld = len(surviving_overflow) - len(raw_fallback)
                    break
                raw_fallback.append({"role": role_str, "content": content})
                used_budget += msg_tokens

            if withheld > 0:
                breadcrumb_text = f"[+{withheld} older observations pending async summary]"
                raw_fallback.append({"role": "user", "content": breadcrumb_text})

            return core_context + summary_context + raw_fallback + retained_history
        return core_context + summary_context + retained_history

    def _classify_for_pruning(
        self, messages: List[Any]
    ) -> Tuple[List[Any], List[PruneCandidate]]:
        """Split overflow into (surviving, pruned) using deterministic heuristics.

        BREADCRUMB TRADE-OFF:
        We DO NOT prune general tool errors or dead-end searches here. The 
        Stale Observation Trimmer already reduces these to ~15-token breadcrumbs 
        (e.g., "[Stale Observation Trimmed...] status=error"). 
        Deleting those breadcrumbs would save negligible tokens but cause the 
        LLM summarizer to permanently forget the failure, leading to infinite 
        retry loops.

        We ONLY prune exact-match superseded retries (Rule 3), as a later 
        identical attempt makes the earlier one entirely redundant.
        """
        if not messages:
            return messages, []

        pruned: List[PruneCandidate] = []
        surviving: List[Any] = []

        # Rule 3: Identify superseded retries (exact content match + same tool name)
        # O(n^2) pre-pass, but n is small (only overflow messages) and string 
        # equality check is a fast C-level memcmp.
        superseded_ids: set[int] = set()
        
        for i in range(len(messages) - 1):
            for j in range(i + 1, len(messages)):
                a, b = messages[i], messages[j]
                
                a_role = a.role.value if hasattr(a.role, "value") else str(a.role)
                b_role = b.role.value if hasattr(b.role, "value") else str(b.role)
                
                if (
                    a_role == "tool"
                    and b_role == "tool"
                    and getattr(a, "name", None) == getattr(b, "name", None)
                    and a.content == b.content
                ):
                    superseded_ids.add(id(a))
                    break

        for msg in messages:
            msg_id = id(msg)
            if msg_id in superseded_ids:
                pruned.append(PruneCandidate(msg_id, "superseded_retry", len(msg.content or "")))
            else:
                surviving.append(msg)

        return surviving, pruned