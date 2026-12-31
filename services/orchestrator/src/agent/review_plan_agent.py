from pathlib import Path
from typing import Dict, Any

from services.orchestrator.src.agent.agent_loop import Agent
from services.orchestrator.src.tools.registry import ToolRegistry

REVIEWER_MAX_ITERATIONS = 12
READ_ONLY_TOOLS = {
    "file_system",
    "extract_code_structure",
    "get_symbol_references",
    "finish_task",
    "find_in_file"
}


class ReviewPlanAgent(Agent):
    """Read-only adversarial critic agent for reviewing DRAFT implementation plans."""

    def __init__(
        self,
        llm_provider: Any,
        config: Dict[str, Any],
        base_registry: ToolRegistry,
        workspace_root: str,
    ):
        reviewer_config = {**config, "max_iterations": REVIEWER_MAX_ITERATIONS}
        super().__init__(
            llm_provider=llm_provider,
            config=reviewer_config,
            uds_server=None,  # Keeps reviewer out of SQLite/KùzuDB/UI notifications
            workspace_root=workspace_root,
            read_only=True,
        )
        self.agent_id_str = "Plan Reviewer"
        # Swap in the restricted, guarded registry (retains LSP access via cloned uds_server ref)
        self.tool_registry = base_registry.clone_subset(allowed_tools=READ_ONLY_TOOLS)
        self.tool_registry.set_tool_guard(
            "file_system",
            lambda args: args.get("action") == "read",
            error_msg="Reviewer is read-only: only 'read' action is permitted.",
        )

    def _build_system_prompt(self, tool_descriptions: str) -> str:
        prompt_path = Path(self.workspace_root) / "services/orchestrator/src/prompts/plan_reviewer_v1.txt"
        base_prompt = prompt_path.read_text(encoding="utf-8")

        agents_md_path = Path(self.workspace_root) / "AGENTS.md"
        if agents_md_path.is_file():
            agents_md = agents_md_path.read_text(encoding="utf-8").strip()
            base_prompt = f"{base_prompt}\n\n---\n## Repository Guidelines (AGENTS.md)\n{agents_md}"

        return (
            f"{base_prompt}\n\n"
            f"AVAILABLE TOOLS:\n{tool_descriptions}\n\n"
            f"WORKSPACE ROOT: {self.workspace_root}"
        )