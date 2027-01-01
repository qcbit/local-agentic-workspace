import asyncio
import os
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Type, Awaitable

from opentelemetry import trace

from services.orchestrator.src.agent.agent_loop import Agent, AgentState
from services.orchestrator.src.agent.review_plan_agent import ReviewPlanAgent
from services.orchestrator.src.llm.provider import UniversalLLMProvider
from services.orchestrator.src.tools.registry import ToolRegistry

# Agent type registry (in uds_server.py or a dedicated agent_manager.py)
AGENT_TYPES: Dict[str, Type[Agent]] = {
    "primary": Agent,
    "plan_reviewer": ReviewPlanAgent,
}

MAX_REVIEW_ROUNDS = 2

class AgentManager:
    def __init__(self, uds_server, config: Dict[str, Any], workspace_root: str, llm_provider: Optional[Any] = None):
        self.uds_server = uds_server
        self.config = config
        self.workspace_root = workspace_root
        self.llm_provider = llm_provider
        self.agents: Dict[str, Agent] = {}
        self.active_tasks: Dict[str, asyncio.Task] = {}
        self._review_rounds: Dict[str, int] = {}
        self._last_blockers: Dict[str, List[str]] = {}

    @staticmethod
    def _extract_blockers(verdict: str) -> List[str]:
        """Returns lines tagged [BLOCKER]. Falls back to non-empty verdict if no tags were emitted."""
        lines = [line.strip() for line in verdict.splitlines() if line.strip()]
        blockers = [line for line in lines if "[BLOCKER]" in line.upper()]
        has_notes = any("[NOTE]" in line.upper() for line in lines)
        if not blockers and not has_notes and verdict.strip().upper() != "PASS":
            return [verdict.strip()]
        return blockers

    def get_or_create(self, agent_id: str, session_id: Optional[str] = None) -> Agent:
        if agent_id not in self.agents:
            cls = AGENT_TYPES[agent_id]
            self.agents[agent_id] = self._build_agent(cls, session_id=session_id)
        return self.agents[agent_id]

    async def run_ephemeral(
        self,
        agent_type: str,
        goal: str,
        base_registry: Optional[ToolRegistry] = None,
        auto_approve: bool = True,
        status_callback: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> AgentState:
        instance_id = f"{agent_type}:{uuid.uuid4().hex[:8]}"
        cls = AGENT_TYPES[agent_type]
        agent = self._build_agent(cls, base_registry=base_registry, auto_approve=auto_approve)
        self.agents[instance_id] = agent
        task = asyncio.create_task(agent.run(goal, auto_approve=auto_approve, status_callback=status_callback))
        self.active_tasks[instance_id] = task
        try:
            return await task
        finally:
            self.active_tasks.pop(instance_id, None)
            self.agents.pop(instance_id, None)

    async def cancel_all(self) -> None:
        for agent in self.agents.values():
            agent.state.is_canceled = True
        for task in list(self.active_tasks.values()):
            if not task.done():
                task.cancel()

    def _resolve_active_config_and_llm(self) -> tuple[Dict[str, Any], Any]:
        """Resolves the active profile config and constructs the LLM provider."""
        active_profile = self.config.get("active_profile", "home")
        profiles = self.config.get("profiles", {})
        raw_active = (
            profiles.get(active_profile, self.config)
            if isinstance(profiles, dict)
            else self.config
        )
        active_config: Dict[str, Any] = (
            raw_active if isinstance(raw_active, dict) else self.config
        )

        # Allow unit tests or TUI callers to inject a pre-built provider
        if getattr(self, "llm_provider", None) is not None:
            return active_config, self.llm_provider

        raw_llm_cfg = active_config.get("llm")
        llm_cfg: Dict[str, Any] = (
            raw_llm_cfg if isinstance(raw_llm_cfg, dict) else active_config
        )
        endpoint = (
            llm_cfg.get("endpoint_url")
            or llm_cfg.get("endpoint")
            or self.config.get("endpoint_url")
            or self.config.get("endpoint")
            or ""
        )
        model_name = (
            llm_cfg.get("model_name")
            or llm_cfg.get("model")
            or self.config.get("model_name")
            or self.config.get("model")
            or ""
        )
        api_key = (
            llm_cfg.get("apiKey")
            or llm_cfg.get("api_key")
            or self.config.get("apiKey")
            or self.config.get("api_key")
        )
        raw_effort = (
            llm_cfg.get("reasoning_effort")
            or llm_cfg.get("thinking_level")
            or llm_cfg.get("thinkingLevel")
        )
        reasoning_effort = str(raw_effort).strip() or None if raw_effort is not None else None

        if endpoint and endpoint.endswith("11434"):
            endpoint = f"{endpoint}/v1/chat/completions"

        llm = UniversalLLMProvider(
            endpoint_url=endpoint,
            model=model_name,
            api_key=api_key,
            reasoning_effort=reasoning_effort,
        )
        return active_config, llm

    def _build_agent(
        self,
        cls: Type[Agent],
        session_id: Optional[str] = None,
        base_registry: Optional[ToolRegistry] = None,
        auto_approve: bool = False,
    ) -> Agent:
        active_config, llm = self._resolve_active_config_and_llm()

        if issubclass(cls, ReviewPlanAgent):
            if base_registry is None:
                raise ValueError("ReviewPlanAgent requires a base_registry to clone read-only tools.")
            return cls(
                llm_provider=llm,
                config=active_config,
                base_registry=base_registry,
                workspace_root=self.workspace_root,
            )

        agent = cls(
            llm_provider=llm,
            config=active_config,
            uds_server=self.uds_server,
            workspace_root=self.workspace_root,
            session_id=session_id,
        )
        agent.tool_registry.agent_manager = self
        agent.auto_approve = auto_approve
        return agent

    async def review_plan(
        self,
        plan_path: str,
        referenced_files: Optional[List[str]] = None,
        base_registry: Optional[ToolRegistry] = None,
    ) -> str:
        """Runs an ephemeral read-only ReviewPlanAgent against a DRAFT plan file."""
        if not plan_path or not plan_path.strip():
            return "Error: 'plan_path' is required for review_plan."

        if base_registry is None:
            return "Error: base_registry is required to run review_plan."

        norm_path = os.path.normpath(plan_path.strip())
        abs_workspace = os.path.abspath(self.workspace_root)
        abs_target = os.path.abspath(
            norm_path if os.path.isabs(norm_path) else os.path.join(abs_workspace, norm_path)
        )

        if os.path.commonpath([abs_target, abs_workspace]) != abs_workspace:
            return f"Error: Plan path '{plan_path}' is outside the authorized workspace root."

        if not os.path.isfile(abs_target):
            return f"Error: Plan file not found at '{norm_path}'."

        rel_path = os.path.relpath(abs_target, abs_workspace)
        round_num = self._review_rounds.get(rel_path, 0) + 1
        if round_num > MAX_REVIEW_ROUNDS:
            return (
                f"REVIEW_CAP_REACHED ({MAX_REVIEW_ROUNDS} rounds completed for {rel_path}). "
                "Do NOT recommend re-running `review_plan`. Present the current plan and any "
                "unresolved blockers to the user for a final go/no-go decision."
            )
        self._review_rounds[rel_path] = round_num

        plan_content = Path(abs_target).read_text(encoding="utf-8")
        max_inline_chars = 24000
        if len(plan_content) > max_inline_chars:
            plan_content = (
                plan_content[:max_inline_chars]
                + "\n\n...[PLAN TRUNCATED — use file_system with start_line/end_line if you need the remainder]..."
            )

        refs = referenced_files or []
        prior_blockers = self._last_blockers.get(rel_path, [])

        if round_num > 1 and prior_blockers:
            blocker_checklist = "\n".join(prior_blockers)
            goal = (
                f"Round {round_num} DELTA VERIFICATION for `{rel_path}`.\n"
                f"Referenced files: {', '.join(refs) if refs else '(identify from plan below)'}\n"
                "The updated plan is inlined below — do NOT re-read the plan file.\n"
                "Check ONLY whether the Round 1 `[BLOCKER]` items below were resolved without "
                "introducing a direct contradiction. Do NOT open new nitpicks or prose-drift notes.\n"
                "Return `PASS` if all blockers are resolved, or list ONLY remaining `[BLOCKER]` items via `finish_task`.\n\n"
                f"--- ROUND 1 BLOCKERS TO VERIFY ---\n{blocker_checklist}\n--- END BLOCKERS ---\n\n"
                f"--- PLAN ({rel_path}) ---\n{plan_content}\n--- END PLAN ---"
            )
        else:
            goal = (
                f"Review the implementation plan at `{rel_path}` against the live codebase.\n"
                f"Referenced files to verify: {', '.join(refs) if refs else '(identify from plan below)'}\n"
                "The full plan is inlined below — do NOT call `file_system` to re-read the plan file.\n"
                "Go straight to verifying referenced symbols/lines with `find_in_file`, `extract_code_structure`, "
                "`get_symbol_references`, or read-only `file_system` slices on the source files (and `docs/wiki/` if relevant).\n"
                "Return PASS or a severity-tagged defect list (`[BLOCKER]` / `[NOTE]`) via `finish_task`.\n\n"
                f"--- PLAN ({rel_path}) ---\n{plan_content}\n--- END PLAN ---"
            )

        span = trace.get_current_span()
        if span.is_recording():
            span.set_attribute("a2a.review_plan.path", rel_path)
            span.set_attribute("a2a.review_plan.round", round_num)

        async def _notify_reviewer(reasoning: str) -> None:
            if self.uds_server:
                await self.uds_server.send_notification(
                    "agent_status",
                    {"status": "thinking", "message": f"[Plan Reviewer] {reasoning}"},
                )

        result = await self.run_ephemeral(
            agent_type="plan_reviewer",
            goal=goal,
            base_registry=base_registry,
            status_callback=_notify_reviewer,
        )
        verdict = (result.summary or "").strip()

        if not result.is_complete:
            return (
                f"[Plan Review Round {round_num}/{MAX_REVIEW_ROUNDS}] REVIEW_INCOMPLETE — "
                f"{verdict or 'Critic hit max_iterations before finishing.'} "
                "Keep the plan as DRAFT and report this caveat to the user."
            )

        blockers = self._extract_blockers(verdict)
        if not blockers:
            self._last_blockers.pop(rel_path, None)
            if verdict.upper() == "PASS":
                return f"[Plan Review Round {round_num}/{MAX_REVIEW_ROUNDS}] PASS — Ready to mark PROPOSED."
            return (
                f"[Plan Review Round {round_num}/{MAX_REVIEW_ROUNDS}] PASS (non-blocking notes only) — "
                f"Ready to mark PROPOSED.\n{verdict}"
            )

        self._last_blockers[rel_path] = blockers
        return f"[Plan Review Round {round_num}/{MAX_REVIEW_ROUNDS}] DEFECTS FOUND:\n{verdict}"