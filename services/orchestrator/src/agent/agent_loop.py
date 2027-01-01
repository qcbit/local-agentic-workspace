import asyncio
import inspect
import json
import os
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, cast
import uuid

from loguru import logger
from opentelemetry import trace

# Import from refactored modules
from services.orchestrator.src.agent.state import AgentState, Message, Role
from services.orchestrator.src.llm.provider import UniversalLLMProvider
from services.orchestrator.src.memory.context_manager import SlidingContextManager
from services.orchestrator.src.tools.dispatcher import ToolDispatcher
from services.orchestrator.src.tools.registry import ToolRegistry

tracer = trace.get_tracer(__name__)


class LLMError(RuntimeError):
    """Base class for every failure raised at the LLM boundary.

    Exists so a caller can catch "any LLM failure" without accidentally
    swallowing unrelated RuntimeError subclasses. Kept thin on purpose.
    """


class LLMTransportError(LLMError):
    """Raised when the provider call itself fails (connection, socket reset,
    timeout, provider-side error). Transport only — no retry happens here.
    """

    def __init__(self, detail: str, original: Exception) -> None:
        self.detail = detail
        self.original = original
        super().__init__(f"LLM transport failure: {detail}")


class LLMParseError(LLMError):
    """Raised when the LLM responds but the payload cannot be parsed.

    Deliberately carries NO attempt counter: retry ownership lives in
    Agent.run() (audit item 2.4), which tracks consecutive_parse_errors.
    `raw` is preserved so the corrective feedback can quote what came back.
    """

    def __init__(self, raw: str, detail: str = "") -> None:
        self.raw = raw
        self.detail = detail
        super().__init__(
            f"LLM response could not be parsed: {detail or 'invalid payload'}"
        )


class TokenBudgetExceededError(RuntimeError):
    """Raised when the cumulative token counter trips the governance circuit breaker
    so that the agent loop can be cleanly aborted and reported."""

    def __init__(self, cumulative_total: int, budget: int) -> None:
        self.cumulative_total = cumulative_total
        self.budget = budget
        super().__init__(
            f"Token budget circuit breaker tripped: cumulative {cumulative_total} "
            f"tokens exceeded the configured budget of {budget}."
        )


class Agent:
    def __init__(
        self,
        llm_provider,
        config: Dict[str, Any],
        uds_server=None,
        workspace_root: Optional[str] = None,
        permission_callback=None,
        session_id: Optional[str] = None,
        read_only: bool = False,
        agent_manager=None,
    ):
        self.agent_id_str = "Primary"
        self.llm_provider = llm_provider
        self.uds_server = uds_server
        self.workspace_root = workspace_root or os.getcwd()
        self.sandbox_config = config.get("sandbox", {})
        self.search_config = config.get("search", {})
        self.auto_approve = False
        self.user_inbox: asyncio.Queue[str] = asyncio.Queue()
        self.state = AgentState(user_goal="")
        self.state.run_id = session_id or str(uuid.uuid4())

        llm_config = config.get("llm", {})
        memory_config = config.get("memory", {})
        # FIX-4 (RC-4): shared default — matches SlidingContextManager so
        # `dynamic_char_limit` is no longer sized for a phantom 6000-token window.
        max_tokens = memory_config.get("max_tokens", 32768)
        dynamic_char_limit = int(max_tokens * 3.5 * 0.8)

        self.dispatcher = ToolDispatcher(
            uds_server=uds_server,
            workspace_root=self.workspace_root,
            permission_callback=permission_callback,
            sandbox_config=self.sandbox_config,
            max_file_read_chars=dynamic_char_limit,
            read_only=read_only,
        )
        self.tool_registry = ToolRegistry(uds_server=uds_server, config=config, agent_manager=agent_manager)
        self.max_iterations = config.get("max_iterations", 25)

        # ------------------------------------------------------------------
        # AI Governance: Model Routing (Phase C)
        # ------------------------------------------------------------------
        compaction_cfg: Dict[str, Any] = llm_config.get("compaction") or {}
        compaction_provider: Any = self.llm_provider  # default: flagship fallback
        compaction_model_name: str = llm_config.get("model_name", "llama3:8b")

        if compaction_cfg.get("model_name"):
            compaction_endpoint: Optional[str] = (
                compaction_cfg.get("endpoint_url") or llm_config.get("endpoint_url")
            )
            compaction_api_key: Optional[str] = compaction_cfg.get(
                "api_key", llm_config.get("api_key")
            )
            if not compaction_endpoint:
                logger.warning(
                    "\U0001f4a1 [Model Routing] compaction.model_name is set but "
                    "endpoint_url is missing in both the compaction block and the "
                    "parent llm block. Falling back to the flagship provider for "
                    "context compaction."
                )
            else:
                compaction_provider = UniversalLLMProvider(
                    endpoint_url=compaction_endpoint,
                    model=compaction_cfg["model_name"],
                    api_key=compaction_api_key,
                    chars_per_token=float(
                        compaction_cfg.get(
                            "chars_per_token",
                            llm_config.get("chars_per_token", 3.5),
                        )
                    ),
                )
                compaction_model_name = compaction_cfg["model_name"]
                logger.info(
                    f"\U0001f504 [Model Routing] Context compaction routed to "
                    f"'{compaction_model_name}' "
                    f"(chars/token={compaction_provider.chars_per_token}), "
                    f"reasoning stays on flagship."
                )

        # Extract the store from the uds_server instance
        message_store = uds_server.message_store if uds_server else None
        semantic_graph = uds_server.semantic_graph if uds_server else None
        vector_store = uds_server.vector_store if uds_server else None

        self.soft_budget = memory_config.get("max_tokens", 32768)
        self.hard_limit = llm_config.get("context_length", 0)
        if self.hard_limit > 0 and self.soft_budget > self.hard_limit:
            logger.warning(
                f"[Configuration Warning] soft_budget ({self.soft_budget}) > hard_limit ({self.hard_limit}). "
                f"This guarantees provider-side truncation before compaction can help."
            )

        self.memory = SlidingContextManager(
            memory_config=memory_config,
            model_name=compaction_model_name,
            llm_provider=compaction_provider,
            llm_config=llm_config,
            state=self.state,
            max_tokens=self.soft_budget,
            summary_budget=4096,
            message_store=message_store,
            semantic_graph=semantic_graph,
            vector_store=vector_store,
            workspace_root=self.workspace_root,
        )

        # ------------------------------------------------------------------
        # AI Governance: Token Budgets (Economic Governance)
        # ------------------------------------------------------------------
        governance_config = config.get("governance", {})
        self.token_budget: int = int(governance_config.get("token_budget", 0))  # 0 == unlimited
        self.cumulative_token_count: int = 0
        self._token_call_count: int = 0

        # Anti-Loop Circuit Breaker State (Persisted across Resume)
        self._call_counts: Dict[str, int] = {}
        self._file_read_counts: Dict[str, int] = {}
        self._visited_breadcrumbs: List[str] = []

    async def _save_message(self, msg: Message, token_count: int = 0):
        if self.uds_server and getattr(self.uds_server, "message_store", None):
            try:
                # Serialize the content for SQLite so JSON.parse() in React works cleanly
                content_json = json.dumps(msg.content)
                role_str = msg.role.value if hasattr(msg.role, "value") else str(msg.role)
                max_seq = await self.uds_server.message_store.max_seq(self.state.run_id)
                next_seq = 0 if max_seq is None else max_seq + 1
                await self.uds_server.message_store.append(
                    session_id=self.state.run_id,
                    seq=next_seq,
                    role=role_str,
                    content_json=content_json,
                    token_count=token_count,
                )
            except Exception as e:
                logger.error(f"SQLite DB Write Error: {e}")

    def _record_token_usage(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        span: Optional[trace.Span] = None,
    ) -> None:
        """Governance hook: enrich the current span with OpenInference token
        count attributes, update the cumulative counter, and trip the circuit
        breaker if the corporate token budget has been exceeded."""
        total = int(prompt_tokens) + int(completion_tokens)

        active_span: trace.Span = span if span is not None else trace.get_current_span()
        if active_span.is_recording():
            active_span.set_attribute("llm.token_count.prompt", int(prompt_tokens))
            active_span.set_attribute("llm.token_count.completion", int(completion_tokens))
            active_span.set_attribute("llm.token_count.total", total)

        self._token_call_count += 1
        self.cumulative_token_count += total

        if active_span.is_recording():
            active_span.set_attribute("governance.cumulative_token_count", int(self.cumulative_token_count))
            active_span.set_attribute("governance.token_call_index", int(self._token_call_count))

        logger.debug(
            f"[Governance] LLM call #{self._token_call_count}: "
            f"prompt={prompt_tokens}, completion={completion_tokens}, "
            f"cumulative={self.cumulative_token_count}"
            + (f" / budget={self.token_budget}" if self.token_budget else " / unlimited")
        )

        if self.token_budget > 0 and self.cumulative_token_count > self.token_budget:
            if active_span.is_recording():
                active_span.set_attribute("governance.budget_exceeded", True)
                active_span.set_attribute("governance.token_budget", int(self.token_budget))
                active_span.set_status(
                    trace.Status(
                        trace.StatusCode.ERROR,
                        f"Token budget exceeded ({self.cumulative_token_count} > {self.token_budget})",
                    )
                )
            logger.warning(
                f"\u26a0\ufe0f [Governance] Circuit breaker: cumulative tokens "
                f"{self.cumulative_token_count} exceeded budget {self.token_budget}. "
                "Aborting agent loop."
            )
            raise TokenBudgetExceededError(
                cumulative_total=self.cumulative_token_count,
                budget=self.token_budget,
            )

    def _normalize_tool_signature(self, tool_name: str, tool_args: Dict[str, Any]) -> Tuple[str, Optional[str]]:
        """
        Returns (exact_call_signature, target_file_path_if_read_only).
        Maps both `file_system` reads and `terminal_proxy` grep/cat/sed/awk reads
        to the same canonical file path so the model cannot bypass read limits by switching tools.
        """
        try:
            canonical_args = json.dumps(tool_args, sort_keys=True)
        except Exception:
            canonical_args = str(tool_args)
        exact_sig = f"{tool_name}:{canonical_args}"

        target_file = None
        if tool_name == "file_system" and tool_args.get("action") == "read":
            # Only count whole-file reads toward the per-file read limit;
            # bounded line-range slices are deduplicated by exact_sig instead.
            if tool_args.get("start_line") is None and tool_args.get("end_line") is None:
                raw_path = str(tool_args.get("path", "")).strip()
                if raw_path:
                    target_file = os.path.normpath(raw_path)
        elif tool_name == "terminal_proxy":
            cmd = str(tool_args.get("command", "")).strip()
            if re.search(r"\b(grep|cat|sed|awk|head|tail|rg)\b", cmd):
                tokens = re.findall(r"[a-zA-Z0-9_.\-/]+\.[a-zA-Z0-9]+", cmd)
                if tokens:
                    target_file = os.path.normpath(tokens[-1])

        return exact_sig, target_file

    def _is_forbidden_shell_search(self, tool_name: str, tool_args: Dict[str, Any]) -> Optional[str]:
        """Blocks terminal_proxy from being used as a file reader or codebase search tool."""
        if tool_name != "terminal_proxy":
            return None
        cmd = str(tool_args.get("command", "")).strip()
        if (
            re.search(r"(?:^|&&|;|\|\|)\s*(grep|rg|cat|head|tail)\b", cmd)
            or re.search(r"\|\s*(grep|rg)\b", cmd)
        ):
            # Allow `cat << 'EOF' > file` heredoc file creation if needed, but block pure reads
            if not re.search(r"\bcat\s+<<", cmd):
                return (
                    "Error: Using `terminal_proxy` for `grep`, `cat`, `head`, or `tail` is disabled by the harness "
                    "to prevent timeouts and context thrashing. Use `search_codebase` for searching or "
                    "`file_system` (`action: 'read'`) to inspect files."
                )
        if (
            re.search(r"(?:^|&&|;|\|\|)\s*(sed\s+-n|awk\b)", cmd)
            or ("open(" in cmd and ".read()" in cmd)
        ):
            return (
                "Error: Using `terminal_proxy` (`sed -n`, `awk`, or `python -c open().read()`) to read file snippets "
                "is disabled. Use `file_system` (`action: 'read'`) instead."
            )
        return None

    def _build_system_prompt(self, tool_descriptions: str) -> str:
        """Default Layer 1 system prompt assembly. Subclasses may override."""
        from services.orchestrator.src.prompts import load_prompt

        _system_tpl = load_prompt("agent_system_v1")
        system_prompt = _system_tpl.format(
            tool_descriptions=tool_descriptions,
            workspace_root=self.workspace_root,
        )

        for instructions_file in ("AGENTS.md", "CLAUDE.md"):
            instructions_path = os.path.join(self.workspace_root, instructions_file)
            if os.path.isfile(instructions_path):
                with open(instructions_path, "r", encoding="utf-8") as f:
                    system_prompt += f"\n\nPROJECT INSTRUCTIONS ({instructions_file}):\n{f.read().strip()}"
                break

        return system_prompt

    async def reason(
        self,
        context: List[Dict[str, str]],
        reasoning_effort: Optional[str] = None,
    ) -> Dict[str, Any]:
        cptr: float = getattr(self.memory, "chars_per_token", 3.5)
        prompt_chars = sum(len(msg.get("content", "")) for msg in context)
        prompt_tokens = max(1, int(prompt_chars / cptr))

        with tracer.start_as_current_span("llm_call") as llm_span:
            llm_span.set_attribute("llm.provider", type(self.llm_provider).__name__)
            llm_span.set_attribute("llm.token_count.prompt", int(prompt_tokens))

            try:
                sig = inspect.signature(self.llm_provider.generate)
                accepts_effort = "reasoning_effort" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
                if accepts_effort:
                    raw_response = await asyncio.to_thread(
                        self.llm_provider.generate,
                        context,
                        reasoning_effort=reasoning_effort,
                    )
                else:
                    raw_response = await asyncio.to_thread(
                        self.llm_provider.generate,
                        context,
                    )
            except Exception as exc:
                llm_span.set_status(
                    trace.Status(trace.StatusCode.ERROR, f"LLM call failed: {exc}")
                )
                llm_span.record_exception(exc)
                llm_span.set_attribute("llm.token_count.completion", 0)
                llm_span.set_attribute("llm.token_count.total", int(prompt_tokens))
                if isinstance(exc, (LLMError, TokenBudgetExceededError)):
                    raise
                raise LLMTransportError(str(exc), exc) from exc

            completion_tokens = max(1, int(len(raw_response or "") / cptr))
            self._record_token_usage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                span=llm_span,
            )

        logger.info(f"\U0001f9e0 [{self.agent_id_str}] LLM Output:\n{raw_response}")

        clean_response = raw_response.strip()

        markdown_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", clean_response, re.DOTALL)
        if markdown_match:
            clean_response = markdown_match.group(1)

        try:
            obj = json.loads(clean_response)
            if isinstance(obj, dict) and "tool" in obj:
                return obj
        except json.JSONDecodeError:
            pass

        decoder = json.JSONDecoder()
        for match in re.finditer(r"\{", raw_response):
            try:
                obj, _ = decoder.raw_decode(raw_response[match.start():])
                if isinstance(obj, dict) and "tool" in obj:
                    return obj
            except json.JSONDecodeError:
                continue

        raise LLMParseError(
            raw=raw_response,
            detail="Failed to parse JSON. Remember to output ONLY a single valid JSON object.",
        )

    async def run(
        self,
        user_goal: Optional[str],
        ui_callback=None,
        auto_approve: bool = False,
        workflow_config: Optional[Dict[str, Any]] = None,
        history_payload: Optional[list] = None,
        status_callback: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> AgentState:
        with tracer.start_as_current_span("agent_execution_loop") as parent_span:
            self.auto_approve = auto_approve

            # --- Trigger Async DB Rehydration Before Generating Context ---
            if getattr(self.memory, "rehydrate", None):
                await self.memory.rehydrate()

                normalized_history = []
                for item in self.state.history:
                    # 1. Already a Message object
                    if hasattr(item, "role") and hasattr(item, "content"):
                        if not isinstance(item.content, str):
                            item.content = json.dumps(item.content)
                        normalized_history.append(item)
                    
                    # 2. Dictionary (e.g., from SQLite fetch or UI payload)
                    elif isinstance(item, dict):
                        role_str = str(item.get("role", "user")).lower()
                        raw_content = item.get("content", "")
                        
                        # Un-escape stringified strings, but leave stringified JSON objects as strings
                        if isinstance(raw_content, str):
                            try:
                                parsed = json.loads(raw_content)
                                if isinstance(parsed, str):
                                    raw_content = parsed
                            except Exception:
                                pass
                        
                        # Guarantee the final payload to the LLM is a string
                        if not isinstance(raw_content, str):
                            raw_content = json.dumps(raw_content)
                            
                        try:
                            role_enum = Role(role_str)
                        except ValueError:
                            role_enum = Role.USER
                            
                        normalized_history.append(Message(role=role_enum, content=raw_content))
                        
                    # 3. Raw string fallback
                    elif isinstance(item, str):
                        raw_item = str(item)
                        try:
                            parsed = json.loads(raw_item)
                            if isinstance(parsed, str):
                                raw_item = parsed
                        except Exception:
                            pass
                        normalized_history.append(Message(role=Role.USER, content=raw_item))
                        
                self.state.history = normalized_history

            def log(msg: str):
                if ui_callback:
                    ui_callback(msg)

            # Only fall back to UI history_payload if SQLite rehydration yielded no history
            if history_payload and not self.state.history:
                log("\U0001f504 [System] Restoring session context from UI...")
                self.state.user_goal = history_payload[0].get("content", "") if history_payload else (user_goal or "")

                # Check if this session_id already has rows in SQLite to avoid duplicate inserts
                existing_max_seq = None
                if self.uds_server and getattr(self.uds_server, "message_store", None) and self.state.run_id:
                    try:
                        existing_max_seq = await self.uds_server.message_store.max_seq(self.state.run_id)
                    except Exception:
                        existing_max_seq = None

                for msg_data in history_payload:
                    ui_role = msg_data.get("role", "user").lower()
                    if ui_role == "thought":
                        continue
                    role_str = "user"
                    if ui_role == "agent":
                        role_str = "assistant"
                    elif ui_role == "error":
                        role_str = "tool"
                    elif ui_role == "user":
                        role_str = "user"
                    try:
                        msg = Message(
                            role=Role(role_str),
                            content=msg_data.get("content", ""),
                            name=msg_data.get("name", "ui_rehydration"),
                        )
                        self.state.history.append(msg)
                        if existing_max_seq is None:
                            await self._save_message(msg)
                    except ValueError:
                        continue

            self.state.is_complete = False
            self.state.is_canceled = False
            if user_goal:
                is_followup = len(self.state.history) > 0
                if not is_followup:
                    # Preserve self.state.run_id during session restoration.
                    current_run_id = self.state.run_id
                    self.state = AgentState(user_goal=user_goal)
                    self.state.run_id = current_run_id or str(uuid.uuid4())
                    self.state.user_goal = user_goal
                    self.state.iterations = 0
                    self.state.max_iterations = self.max_iterations
                    self.state.summary = ""
                    self.state.workflow_context = None

                    # 🎯 Keep SlidingContextManager's state reference synchronized!
                    if getattr(self, "memory", None) is not None:
                        self.memory.state = self.state

                    # Persist turn-0 prompt to SQLite at seq=0 for chat history & titles,
                    # without appending to state.history (already pinned in core_context).
                    await self._save_message(Message(role=Role.USER, content=user_goal))

                    log(f"[bold cyan]\U0001f680 --- Starting Agent Loop ---[/bold cyan]\nGoal: {user_goal}")
                else:
                    self.state.iterations = 0
                    self.state.max_iterations = self.max_iterations
                    log(f"[bold cyan]\u25b6\ufe0f --- Continuing Agent Loop ---[/bold cyan]\nFollow-up: {user_goal}")
                    msg = Message(role=Role.USER, content=user_goal)
                    self.state.history.append(msg)
                    await self._save_message(msg)

                if workflow_config:
                    orch_cfg = workflow_config.get("orchestrator_config", {})
                    if "max_iterations" in orch_cfg:
                        self.state.max_iterations = orch_cfg["max_iterations"]
                    if "sandbox" in orch_cfg:
                        self.sandbox_config.update(orch_cfg["sandbox"])
                        self.dispatcher.sandbox_config = self.sandbox_config
                    if "search" in orch_cfg:
                        self.search_config.update(orch_cfg["search"])
                    self.state.workflow_context = cast(dict, workflow_config).get("context_engineering", {})
                    for action in workflow_config.get("pre_flight_actions", []):
                        tool = action.get("tool")
                        args = action.get("args", {})
                        log(f"[bold yellow]\u2708\ufe0f [Pre-Flight][/bold yellow] Dispatching {tool}...")
                        if tool in self.tool_registry.tools:
                            obs = await self.tool_registry.execute_tool_async(tool, args)
                        else:
                            obs = await self.dispatcher.execute_async(tool, args, auto_approve=True)
                        msg = Message(role=Role.TOOL, content=f"Pre-flight Observation: {obs}", name=tool)
                        self.state.history.append(msg)
                        await self._save_message(msg)
            else:
                log("[bold cyan]\u25b6\ufe0f --- Resuming Agent Loop (No New Prompt) ---[/bold cyan]")

            parent_span.set_attribute("agent.run_id", self.state.run_id)
            parent_span.set_attribute("agent.user_goal", user_goal or "Resumed")

            my_run_id = self.state.run_id
            task_success = False

            with logger.contextualize(run_id=self.state.run_id, agent_id=self.agent_id_str):
                budget_exhausted = False
                if hasattr(self.tool_registry, "get_formatted_tool_descriptions"):
                    tool_descriptions = self.tool_registry.get_formatted_tool_descriptions()
                else:
                    tool_descriptions = "\n".join(
                        [f"- {name}: {info['description']}" for name, info in self.tool_registry.tools.items()]  # type: ignore
                    )

                system_prompt = self._build_system_prompt(tool_descriptions)

                if getattr(self.state, "workflow_context", None):
                    ctx = self.state.workflow_context
                    if ctx:
                        system_prompt += f"""
                        
                        WORKFLOW CONSTRAINTS & ROLE:
                        - ROLE: {ctx.get('role', '')}
                        - TASK: {ctx.get('task', '')}
                        - CONSTRAINTS: {json.dumps(ctx.get('constraints', []))}
                        - FAILURE BEHAVIOR: {ctx.get('failure_behavior', '')}
                        - OUTPUT CONTRACT: {ctx.get('output_contract', '')}
                        """

                # --- Anti-Loop Circuit Breaker State (Persisted across Resume) ---
                if user_goal or not hasattr(self, "_call_counts"):
                    self._call_counts = {}
                    self._file_read_counts = {}
                    self._visited_breadcrumbs = []

                call_counts = self._call_counts
                file_read_counts = self._file_read_counts
                visited_breadcrumbs = self._visited_breadcrumbs
                consecutive_parse_errors = 0
                stuck_window_count = 0
                last_retained_tokens = 0
                while (
                    not self.state.is_complete
                    and not self.state.is_canceled
                    and not budget_exhausted
                    and self.state.iterations < self.state.max_iterations
                ):
                    with tracer.start_as_current_span(f"iteration_{self.state.iterations}") as iter_span:
                        log(f"\n[dim]\U0001f504 --- Iteration {self.state.iterations + 1} ---[/dim]")

                        # --- HITL: Drain Mid-Task User Input ---
                        while not self.user_inbox.empty():
                            injected_msg = self.user_inbox.get_nowait()
                            formatted_input = f"\u26a0\ufe0f [User Input Interjected]: {injected_msg}"
                            msg = Message(role=Role.USER, content=formatted_input)
                            self.state.history.append(msg)
                            await self._save_message(msg)
                            log("\U0001f4e5 [System] Injected user input into context window.")

                        # --- 1. Evaluate Reflection (No System Prompt Mutation) ---
                        needs_reflection = False
                        if self.state.iterations > 0 and self.state.iterations % 3 == 0:
                            needs_reflection = True
                        elif self.state.history and self.state.history[-1].role == Role.TOOL:
                            last_obs = self.state.history[-1].content.lower()
                            if "error" in last_obs or ("exit code" in last_obs and "exit code 0" not in last_obs):
                                needs_reflection = True

                        if self.uds_server and needs_reflection:
                            await self.uds_server.send_notification(
                                "agent_status",
                                {"status": "reflecting", "message": "Critique Required: Evaluating recent actions..."},
                            )

                        # --- 2. Build Base Context (Layer 1 Static + Layer 2 History) ---
                        context = self.memory.build_safe_context(self.state, system_prompt)

                        # --- 3. Append Volatile State (Layer 3 Dynamic) ---
                        volatile_state = f"[System State]\nAuto-Approve: {self.auto_approve}\n"

                        if visited_breadcrumbs:
                            recent_crumbs = "\n".join(visited_breadcrumbs[-12:])
                            volatile_state += (
                                f"\n[Pinned Investigation Ledger (Do NOT re-run these reads/searches)]\n"
                                f"{recent_crumbs}\n"
                            )

                        if needs_reflection:
                            volatile_state += (
                                "\nCRITIQUE REQUIRED: Review your last observations and the Pinned Investigation Ledger. "
                                "Did your last action succeed? State a NEW hypothesis before calling the next tool."
                            )

                        # --- FIX-3b: measure the VOLATILE block too (RC-5) ---
                        # The old gauge summed only `context` and ran BEFORE
                        # `volatile_state` was appended, so the pinned ledger,
                        # the critique nudge, and the status line itself were
                        # invisible to it — the loop read ~78% while the wire
                        # carried more. Measure everything that is actually sent.
                        cptr = getattr(self.memory, "chars_per_token", 3.5)
                        _status_allowance_chars = 140  # the gauge line this block appends
                        current_chars = sum(
                            len(str(m.get("content", ""))) for m in context
                        ) + len(volatile_state) + _status_allowance_chars
                        current_tokens = int(current_chars / cptr)
                        max_tokens = self.memory.max_tokens
                        context_pressure = (current_tokens / max_tokens) * 100

                        if hasattr(self, "hard_limit") and self.hard_limit > 0:
                            hard_pct = (current_tokens / self.hard_limit) * 100
                            volatile_state += (
                                f"\n[Context Window Status]\n"
                                f"Tokens Used: {current_tokens} / {max_tokens} soft ({context_pressure:.1f}% of budget, {hard_pct:.1f}% of n_ctx {self.hard_limit})\n"
                            )
                        else:
                            volatile_state += (
                                f"\n[Context Window Status]\n"
                                f"Tokens Used: {current_tokens} / {max_tokens} ({context_pressure:.1f}% of budget)\n"
                            )

                        # --- FIX-5: Stuck-window escalation gate ---
                        pending = getattr(self.memory, "_pending_task", None)
                        is_compaction_in_flight = pending is not None and not pending.done()
                        if is_compaction_in_flight:
                            volatile_state += "(compaction in flight — window will shrink on next turn)\n"

                        if context_pressure <= 85.0 or current_tokens < last_retained_tokens:
                            stuck_window_count = 0
                        elif not is_compaction_in_flight:
                            stuck_window_count += 1

                        last_retained_tokens = current_tokens

                        if context_pressure > 85.0:
                            if stuck_window_count >= 3:
                                volatile_state += "CRITICAL WARNING: Context window is persistently stuck. You MUST immediately call `finish_task` with a partial summary of your progress. Do NOT continue reading or searching."
                            else:
                                volatile_state += "WARNING: Context window is nearly full. You MUST use precise tools (e.g., extract_code_structure, apply_inline_diff) and avoid large codebase searches or full file reads."

                        if (
                            self.state.iterations > 0
                            and self.state.iterations == self.state.max_iterations - 1
                        ):
                            volatile_state += (
                                "\nFINAL ITERATION WARNING: This is your last turn. Do NOT call any more "
                                "read/search tools. You MUST call `finish_task` NOW with your best result "
                                "based on what you have already verified."
                            )
                        # 🎯 INVERT PROMPT STRUCTURE: Place the JSON contract at the absolute end
                        volatile_state += (
                            "\n\nFINAL DIRECTIVE: Your output MUST be a single valid JSON object with EXACTLY these keys: "
                            '"reasoning" (string), "tool" (string), and "tool_args" (dictionary).'
                        )

                        context.append({"role": "user", "content": volatile_state.strip()})

                        # --- AI Governance: Fold compaction overhead into cumulative budget ---
                        compaction_overhead = getattr(self.memory, "last_compaction_token_overhead", 0)
                        if compaction_overhead > 0:
                            self._record_token_usage(
                                prompt_tokens=compaction_overhead,
                                completion_tokens=0,
                                span=iter_span,
                            )
                            self.memory.last_compaction_token_overhead = 0

                        # Use the profile default on the initial planning turn and
                        # reflection/error-recovery turns; drop to "low" for routine
                        # tool-dispatch iterations.
                        pinned_effort = getattr(self.llm_provider, "reasoning_effort", None)
                        step_effort: Optional[str] = (
                            None
                            if (self.state.iterations == 0 or needs_reflection)
                            else "low"
                        )

                        # --- AI Governance: Token Budget Circuit Breaker ---
                        try:
                            llm_response = await self.reason(
                                context,
                                reasoning_effort=pinned_effort or step_effort,
                            )
                            # Explicit reset: a returned response means valid JSON.
                            consecutive_parse_errors = 0
                        except LLMParseError:
                            consecutive_parse_errors += 1
                            if consecutive_parse_errors >= 2:
                                log("🛑 [Circuit Breaker] LLM produced invalid JSON twice in a row. Aborting loop.")
                                self.state.is_complete = True
                                self.state.summary = (
                                    "Task aborted: The local engine failed to produce valid JSON "
                                    "after 2 consecutive attempts."
                                )
                                break
                            # Feed a clean correction back to the model and retry
                            msg = Message(
                                role=Role.TOOL,
                                content="Error: Your last response was not valid JSON. Output ONLY a single valid JSON object with keys 'reasoning', 'tool', and 'tool_args'.",
                                name="json_parser",
                                is_noise=True,
                            )
                            self.state.history.append(msg)
                            await self._save_message(msg)
                            self.state.iterations += 1
                            continue
                        except LLMTransportError:
                            log("🛑 [Circuit Breaker] LLM provider is unreachable. Aborting loop.")
                            self.state.is_complete = True
                            self.state.summary = (
                                "Task aborted: The LLM provider is unreachable."
                            )
                            break
                        except TokenBudgetExceededError as tb_e:
                            budget_exhausted = True
                            clean_budget_msg = (
                                f"\U0001f6d1 [Governance] Agent aborted: cumulative token usage "
                                f"({tb_e.cumulative_total}) exceeded the configured "
                                f"budget ({tb_e.budget}). Platform operator must raise "
                                f"the ceiling or audit the workload."
                            )
                            log(clean_budget_msg)
                            self.state.is_complete = True
                            self.state.summary = clean_budget_msg
                            msg = Message(role=Role.TOOL, content=clean_budget_msg, name="governance_budget_breaker")
                            self.state.history.append(msg)
                            await self._save_message(msg)
                            iter_span.set_attribute("governance.budget_exceeded", True)
                            iter_span.set_attribute(
                                "governance.cumulative_token_count", int(self.cumulative_token_count)
                            )
                            iter_span.set_attribute("governance.token_budget", int(self.token_budget))
                            iter_span.set_status(
                                trace.Status(
                                    trace.StatusCode.ERROR,
                                    "Token budget circuit breaker tripped",
                                )
                            )
                            break

                        if self.state.run_id != my_run_id:
                            log("\U0001f47b [Agent] Aborting orphaned ghost loop (new task started).")
                            raise asyncio.CancelledError("Ghost loop aborted.")

                        if self.state.is_canceled:
                            log("\U0001f6d1 [Agent] Task was manually cancelled by the user.")
                            break

                        msg = Message(role=Role.ASSISTANT, content=json.dumps(llm_response))
                        self.state.history.append(msg)
                        await self._save_message(msg)

                        tool_name = llm_response.get("tool", "unknown")

                        tool_args = llm_response.get("tool_args", {})

                        iter_span.set_attribute("tool.name", tool_name)
                        iter_span.set_attribute("agent.reasoning", llm_response.get("reasoning", ""))

                        if isinstance(tool_args, str):
                            log("[dim]\u26a0\ufe0f Auto-correcting malformed tool_args string into a dictionary...[/dim]")
                            if tool_name == "terminal_proxy":
                                tool_args = {"command": tool_args}
                            elif tool_name == "math_operation":
                                tool_args = {"expression": tool_args}
                            else:
                                tool_args = {}

                        reasoning = llm_response.get("reasoning", "No reasoning provided.")
                        log(f"[bold magenta]\U0001f9e0 [Reasoning][/bold magenta] {reasoning}")

                        if self.uds_server:
                            try:
                                if hasattr(self.memory, "compaction_status"):
                                    _comp_status = self.memory.compaction_status()
                                    if (
                                        _comp_status
                                        and _comp_status.get("disabled")
                                        and not getattr(self, "_compaction_alert_sent", False)
                                    ):
                                        self._compaction_alert_sent = True
                                        logger.warning(
                                            "[Compaction-Disabled] Relaying alert to UI: %s",
                                            _comp_status.get("reason"),
                                        )
                                        await self.uds_server.send_notification(
                                            "agent_status",
                                            {
                                                "status": "compaction_disabled",
                                                "message": _comp_status.get("reason", "Compaction disabled"),
                                                "fix_hint": _comp_status.get("fix_hint", ""),
                                                "model": _comp_status.get("model", ""),
                                            },
                                        )
                            except Exception as _comp_alert_exc:
                                logger.debug("Compaction status relay failed: %s", _comp_alert_exc)

                            await self.uds_server.send_notification(
                                "agent_status", {"status": "thinking", "message": reasoning}
                            )
                        elif status_callback:
                            await status_callback(reasoning)

                        log(f"[bold yellow]\U0001f527 [Dispatching][/bold yellow] {tool_name} with args: {tool_args}")

                        # 5.4 RAG Context Relevance Tracking
                        if (
                            tool_name in ["apply_inline_diff", "file_system"]
                            and isinstance(tool_args, dict)
                            and "file_path" in tool_args
                        ):
                            iter_span.set_attribute("rag.context_utilized_file", tool_args.get("file_path"))

                        if tool_name == "finish_task":
                            self.state.is_complete = True
                            summary = tool_args.get("summary", "Task completed successfully.")
                            log(f"[bold green]✅ [Task Complete][/bold green] {summary}")
                            self.state.summary = summary
                            msg = Message(role=Role.TOOL, content=summary, name=tool_name)
                            self.state.history.append(msg)
                            await self._save_message(msg)

                            success_flag = tool_args.get("success", True)
                            iter_span.set_attribute("task.success", success_flag)
                            task_success = success_flag # <-- Mark success for the global hook
                            if not success_flag:
                                iter_span.set_status(trace.Status(trace.StatusCode.ERROR, "Task reported failure"))
                            
                            break

                        dispatcher_tools = ["file_system", "terminal_proxy", "python_repl", "apply_inline_diff"]

                        # --- Canonicalize aliases & validate required schema arguments ---
                        if hasattr(self.tool_registry, "canonicalize_tool_args"):
                            tool_args = self.tool_registry.canonicalize_tool_args(tool_name, tool_args)
                        schema_err = (
                            self.tool_registry.validate_tool_args(tool_name, tool_args)
                            if hasattr(self.tool_registry, "validate_tool_args")
                            else None
                        )

                        # --- Guardrail 1: Block forbidden shell file-reads/greps ---
                        shell_block_msg = self._is_forbidden_shell_search(tool_name, tool_args)

                        # --- Guardrail 2: Duplicate Tool-Call & File-Inspection Circuit Breaker ---
                        exact_sig, target_file = self._normalize_tool_signature(tool_name, tool_args)

                        # Move increments up here so blocked calls (like forbidden shell greps) count toward the limit
                        call_counts[exact_sig] = call_counts.get(exact_sig, 0) + 1
                        if target_file:
                            file_read_counts[target_file] = file_read_counts.get(target_file, 0) + 1

                        if schema_err:
                            observation = schema_err
                            iter_span.set_attribute("harness.guardrail_triggered", "invalid_tool_arguments")
                        elif shell_block_msg:
                            observation = shell_block_msg
                            iter_span.set_attribute("harness.guardrail_triggered", "forbidden_shell_search")
                        else:
                            if target_file and file_read_counts[target_file] > 2:
                                observation = (
                                    f"Error [Circuit Breaker]: You have already read or searched `{target_file}` "
                                    f"{file_read_counts[target_file] - 1} times in this session. Re-reading the same file "
                                    f"is blocked to prevent an infinite loop. Inspect a different file in the call chain "
                                    f"or apply your fix."
                                )
                                iter_span.set_attribute("harness.guardrail_triggered", "duplicate_file_inspection")
                            elif not target_file and call_counts[exact_sig] >= 2:
                                observation = (
                                    f"Error [Circuit Breaker]: You have already executed `{tool_name}` with these exact "
                                    f"arguments ({call_counts[exact_sig]} times). Do NOT repeat identical tool calls. "
                                    f"Formulate a new hypothesis or inspect a different component."
                                )
                                iter_span.set_attribute("harness.guardrail_triggered", "duplicate_exact_call")
                            elif tool_name not in self.tool_registry.tools and tool_name != "finish_task":
                                observation = f"Error: Tool '{tool_name}' is disabled or not recognized in this workflow."
                            elif tool_name in dispatcher_tools:
                                observation = await self.dispatcher.execute_async(
                                    tool_name, tool_args, auto_approve=self.auto_approve
                                )
                                if target_file and file_read_counts[target_file] == 2:
                                    observation = (
                                        f"⚠️ [Harness Notice: This is your 2nd time reading `{target_file}`. "
                                        f"Further reads of this file will be blocked by the circuit breaker.]\n"
                                        f"{observation}"
                                    )
                                if target_file:
                                    visited_breadcrumbs.append(
                                        f"- Iter {self.state.iterations + 1}: Inspected `{target_file}` via `{tool_name}` (Read #{file_read_counts[target_file]})"
                                    )
                            else:
                                # Pre-execution hook setup
                                if tool_name == "web_search":
                                    tool_args["run_id"] = self.state.run_id
                                    tool_args["search_config"] = self.search_config
                                    tool_args["max_chars"] = getattr(self.dispatcher, "max_file_read_chars", 4000)

                                # --- Execute the tool asynchronously ---
                                raw_obs = await self.tool_registry.execute_tool_async(tool_name, tool_args)
                                observation = raw_obs if raw_obs is not None else "No observation returned."

                                # Post-execution breadcrumb logging
                                if tool_name == "search_codebase":
                                    q_str = tool_args.get("query", "")
                                    p_pref = tool_args.get("path_prefix") or tool_args.get("path")
                                    offset_val = tool_args.get("offset", 0)
                                    scope_str = f" (in `{p_pref}`)" if p_pref else ""
                                    offset_str = f" [offset: {offset_val}]" if offset_val > 0 else ""
                                    visited_breadcrumbs.append(
                                        f"- Iter {self.state.iterations + 1}: Searched codebase for `{q_str}`{scope_str}{offset_str}"
                                    )

                        log(f"[bold blue]\U0001f440 [Observation][/bold blue]\n{observation}")
                        obs_str = str(observation)
                        
                        # --- PRE-LLM TRUNCATION SHIELD (Moved here) ---
                        cptr = getattr(self.memory, "chars_per_token", 3.5)
                        max_obs_chars = int(self.memory.max_tokens * cptr * 0.4)
                        if tool_name != "review_plan" and len(obs_str) > max_obs_chars:
                            truncated_obs = obs_str[: max(0, max_obs_chars - 300)]
                            truncated_obs += (
                                "\n\n... [SYSTEM WARNING: Observation truncated due to context limits. "
                                "Use the 'limit' and 'offset' parameters to page through results, "
                                "or use extract_code_structure.]"
                            )
                            observation = truncated_obs
                            iter_span.set_attribute("context.forced_truncation", True)

                        obs_str = str(observation).lower()
                        is_violation = obs_str.startswith("error: command blocked by sandbox") or obs_str.startswith(
                            "security violation:"
                        )

                        if is_violation:
                            log("\u26a0\ufe0f [System] Sandbox violation detected. Requesting override from user...")

                            bypass_approved = False
                            if self.uds_server:
                                bypass_res = await self.uds_server.request_client_context(
                                    "request_sandbox_bypass",
                                    {"tool_name": tool_name, "observation": observation},
                                )
                                bypass_approved = bypass_res.get("approved", False)

                            if bypass_approved:
                                log("\u2705 User approved sandbox bypass. Retrying action...")
                                old_strict = self.dispatcher.sandbox_config.get("strict_mode", True)
                                self.dispatcher.sandbox_config["strict_mode"] = False
                                try:
                                    if tool_name in dispatcher_tools:
                                        try:
                                            observation = await self.dispatcher.execute_async(
                                                tool_name, tool_args, auto_approve=True, bypass_sandbox=True
                                            )
                                        except TypeError:
                                            observation = await self.dispatcher.execute_async(
                                                tool_name, tool_args, auto_approve=True
                                            )
                                    else:
                                        raw_obs = await self.tool_registry.execute_tool_async(tool_name, tool_args)
                                        observation = raw_obs if raw_obs is not None else "No observation returned."
                                finally:
                                    self.dispatcher.sandbox_config["strict_mode"] = old_strict
                                is_violation = False
                                log(f"[bold blue]\U0001f440 [Observation (Retry)][/bold blue]\n{observation}")
                            else:
                                log("\U0001f6d1 [System] Sandbox bypass denied. Forcing agent termination.")
                                self.state.is_complete = True
                                clean_error_msg = (
                                    "Task aborted by system sandbox constraints. "
                                    "The requested action was blocked for security reasons."
                                )
                                self.state.summary = str(clean_error_msg) # type: ignore
                                msg = Message(role=Role.TOOL, content=self.state.summary, name="finish_task")
                                self.state.history.append(msg)
                                await self._save_message(msg)

                                iter_span.set_attribute("error", True)
                                iter_span.set_attribute("error.message", "Sandbox constraint violation")
                                iter_span.set_status(
                                    trace.Status(trace.StatusCode.ERROR, "Sandbox constraint violation")
                                )
                                break

                        # --- Pre-Compaction Heuristic Noise Tagging ---
                        obs_lower = str(observation).lower()
                        is_noise = any(
                            pattern in obs_lower
                            for pattern in (
                                "blocked by sandbox",
                                "security violation",
                                "blocked",
                                "forbidden",
                                "denied",
                                "outside authorized workspace",
                                "json parse error",
                                "failed to parse json",
                                "json.decoder",
                                "jsondecodeerror",
                                "file not found",
                                "no such file",
                                "not found: file",
                                "no such directory",
                                "error [circuit breaker]",
                                "disabled by the harness",
                            )
                        )
                        msg = Message(role=Role.TOOL, content=str(observation), name=tool_name, is_noise=is_noise)
                        self.state.history.append(msg)
                        await self._save_message(msg)
                        if is_noise:
                            logger.debug(
                                f"[Noise-Tag] Observation from '{tool_name}' flagged as noise for pre-compaction filtering."
                            )
                        self.state.iterations += 1

            if not self.state.is_complete and not self.state.is_canceled:
                log("\n\u26a0\ufe0f --- Agent Loop Terminated (Max Iterations Reached) ---")

                if parent_span.is_recording():
                    parent_span.set_status(
                        trace.Status(
                            trace.StatusCode.ERROR,
                            f"Agent loop terminated: max_iterations ({self.state.max_iterations}) "
                            f"reached after {self.state.iterations} iterations without completion.",
                        )
                    )
                    parent_span.set_attribute("governance.termination_reason", "max_iterations_reached")
                    parent_span.set_attribute("governance.max_iterations", int(self.state.max_iterations))
                    parent_span.set_attribute("governance.iterations_executed", int(self.state.iterations))
                    parent_span.set_attribute(
                        "governance.cumulative_token_count_at_termination", int(self.cumulative_token_count)
                    )

                self.state.summary = str(
                    f"\u26a0\ufe0f Agent loop terminated: max_iterations limit "
                    f"({self.state.max_iterations}) reached. The agent was unable "
                    f"to complete the task within the allocated iteration budget."
                ) # type: ignore

            elif self.state.is_canceled:
                if parent_span.is_recording():
                    parent_span.set_status(trace.Status(trace.StatusCode.ERROR, "Agent loop was manually cancelled by the user."))
                    parent_span.set_attribute("governance.termination_reason", "user_cancelled")
                log("\n🛑 --- Agent Loop Cancelled ---")

            else:
                # Rely on task_success to accurately flag the root span in Phoenix
                if parent_span.is_recording():
                    if task_success:
                        parent_span.set_status(trace.Status(trace.StatusCode.OK))
                    else:
                        parent_span.set_status(trace.Status(trace.StatusCode.ERROR, str(self.state.summary)))
                        parent_span.set_attribute("error", True)
                        parent_span.set_attribute("error.message", str(self.state.summary))
                log("\n🏁 --- Agent Loop Completed ---")

            # ------------------------------------------------------------------
            # POST-RUN MEMORY CONSOLIDATION (Write Path)
            # ------------------------------------------------------------------
            if self.uds_server and not self.state.is_canceled:
                # 1. Compress the trajectory for vector storage
                trajectory_log = []
                for m in self.state.history:
                    role = m.role.value if hasattr(m.role, 'value') else str(m.role)
                    if role == "assistant":
                        try:
                            parsed = json.loads(m.content)
                            if parsed.get("tool"):
                                trajectory_log.append({"tool": parsed["tool"], "args": parsed.get("tool_args")})
                        except Exception:
                            pass
                    elif role == "tool" and getattr(m, 'name', None):
                        content_str = str(m.content)
                        trajectory_log.append({"observation": content_str[:150] + "..." if len(content_str) > 150 else content_str})

                if not task_success:
                    trajectory_log.append({
                        "tool": "SYSTEM_ABORT", 
                        "args": {"reason": self.state.summary}
                    })

                # 2. Semantic Extraction (ONLY on success to prevent learning bad habits)
                if task_success and getattr(self.uds_server, 'semantic_graph', None):
                    trajectory_text = "\n".join([f"{m.role.value if hasattr(m.role, 'value') else str(m.role)}: {m.content}" for m in self.state.history[-15:]])
                    asyncio.create_task(
                        self.uds_server.semantic_graph.extract_and_store(
                            trajectory_text=trajectory_text,
                            workspace_scope=self.workspace_root,
                            llm_provider=self.memory.llm_provider
                        )
                    )

                # 3. Episodic Write (Record BOTH successes and failures for few-shot learning)
                if getattr(self.uds_server, 'vector_store', None):
                    episode_id = self.state.run_id or str(uuid.uuid4())
                    outcome_str = "success" if task_success else "failure"
                    asyncio.create_task(
                        asyncio.to_thread(
                            self.uds_server.vector_store.upsert_episode,
                            episode_id=episode_id,
                            workspace_scope=self.workspace_root,
                            task_summary=f"Goal: {self.state.user_goal} | Result: {self.state.summary}",
                            trajectory=trajectory_log,
                            outcome=outcome_str
                        )
                    )

            return self.state

    def is_path_authorized(self, target_path: str) -> bool:
        sandbox_config = self.sandbox_config
        if not sandbox_config.get("strict_mode", True):
            return True

        abs_target = os.path.abspath(os.path.expanduser(target_path))
        abs_workspace = os.path.abspath(self.workspace_root)

        if abs_target.startswith(abs_workspace):
            return True

        allowed_paths = sandbox_config.get("allowed_external_paths", [])
        for allowed_dir in allowed_paths:
            abs_allowed = os.path.abspath(os.path.expanduser(allowed_dir))
            if abs_target.startswith(abs_allowed):
                return True

        return False