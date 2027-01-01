import json
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from services.orchestrator.src.agent.agent_manager import AgentManager, MAX_REVIEW_ROUNDS
from services.orchestrator.src.agent.review_plan_agent import READ_ONLY_TOOLS, ReviewPlanAgent
from services.orchestrator.src.agent.state import Message, Role
from services.orchestrator.src.tools.registry import ToolRegistry


class SequencedLLMProvider:
    """Deterministic mock provider compatible with Agent.reason()."""

    chars_per_token = 4.0

    def __init__(self, responses: List[Dict[str, Any]]):
        self._responses = list(responses)
        self.calls: List[List[Dict[str, str]]] = []

    def generate(self, context: List[Dict[str, str]], **kwargs: Any) -> str:
        self.calls.append(context)
        if not self._responses:
            raise AssertionError("Unexpected extra LLM call after responses were exhausted.")
        return json.dumps(self._responses.pop(0))


def _seed_workspace(tmp_path: Path, include_agents_md: bool = True) -> Path:
    """Creates minimal prompt, AGENTS.md, and a DRAFT plan inside tmp_path."""
    prompt_dir = tmp_path / "services" / "orchestrator" / "src" / "prompts"
    prompt_dir.mkdir(parents=True, exist_ok=True)
    (prompt_dir / "plan_reviewer_v1.txt").write_text(
        "You are an adversarial Plan Reviewer. Return PASS or numbered defects.",
        encoding="utf-8",
    )

    if include_agents_md:
        (tmp_path / "AGENTS.md").write_text(
            "## Pre-Approval Plan Review Gate\nVerify all root causes.",
            encoding="utf-8",
        )

    docs_dir = tmp_path / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    plan_file = docs_dir / "sample-plan.md"
    plan_file.write_text("# Sample Plan\n**Status:** DRAFT\n", encoding="utf-8")
    return plan_file


@pytest.fixture
def mock_vector_store():
    """Avoids loading LanceDB/ONNX models during unit tests."""
    with patch("services.orchestrator.src.tools.registry.LocalVectorStore") as mock_vs:
        mock_vs.return_value = MagicMock()
        yield mock_vs


@pytest.mark.asyncio
async def test_reviewer_is_strictly_read_only(tmp_path: Path, mock_vector_store):
    """Verify mutating actions are blocked in both ToolRegistry and ToolDispatcher even with auto_approve=True."""
    _seed_workspace(tmp_path)
    target = tmp_path / "sample.py"
    target.write_text("x = 1\n", encoding="utf-8")

    config = {"max_iterations": 5, "memory": {"max_tokens": 6000}}
    base_registry = ToolRegistry(uds_server=None, config=config)
    reviewer = ReviewPlanAgent(
        llm_provider=SequencedLLMProvider([]),
        config=config,
        base_registry=base_registry,
        workspace_root=str(tmp_path),
    )

    assert reviewer.dispatcher.read_only is True

    # 1. Registry-level guard blocks file_system write
    err = reviewer.tool_registry.validate_tool_args(
        "file_system", {"action": "write", "path": "sample.py", "content": "x = 2\n"}
    )
    assert err is not None and "read-only" in err.lower()

    # 2. Dispatcher-level read_only blocks write & mutating tools even when auto_approve=True
    write_obs = await reviewer.dispatcher.execute_async(
        "file_system",
        {"action": "write", "path": "sample.py", "content": "x = 2\n"},
        auto_approve=True,
    )
    assert "disabled in read-only mode" in write_obs
    assert target.read_text(encoding="utf-8") == "x = 1\n"

    for blocked_tool, args in [
        ("terminal_proxy", {"command": "echo hi"}),
        ("apply_inline_diff", {"file_path": "sample.py", "search_string": "x = 1", "replace_string": "x = 2"}),
        ("python_repl", {"code": "print(1)"}),
    ]:
        obs = await reviewer.dispatcher.execute_async(blocked_tool, args, auto_approve=True)
        assert "disabled in read-only mode" in obs

    # 3. Read action succeeds
    read_obs = await reviewer.dispatcher.execute_async(
        "file_system", {"action": "read", "path": "sample.py"}, auto_approve=True
    )
    assert "x = 1" in read_obs


def test_no_recursive_review_plan_or_search_codebase(tmp_path: Path, mock_vector_store):
    """Reviewer registry must exclude review_plan and search_codebase, drop agent_manager, and keep find_in_file."""
    _seed_workspace(tmp_path)
    config = {"max_iterations": 5, "memory": {"max_tokens": 6000}}
    manager = AgentManager(uds_server=None, config=config, workspace_root=str(tmp_path))
    base_registry = ToolRegistry(uds_server=None, config=config, agent_manager=manager)

    reviewer = ReviewPlanAgent(
        llm_provider=SequencedLLMProvider([]),
        config=config,
        base_registry=base_registry,
        workspace_root=str(tmp_path),
    )

    assert set(reviewer.tool_registry.tools.keys()).issubset(READ_ONLY_TOOLS)
    assert "review_plan" not in reviewer.tool_registry.tools
    assert "search_codebase" not in reviewer.tool_registry.tools
    assert "find_in_file" in reviewer.tool_registry.tools
    assert reviewer.tool_registry.agent_manager is None


def test_agents_md_injected_once_into_reviewer_prompt(tmp_path: Path, mock_vector_store):
    """_build_system_prompt() injects plan_reviewer_v1.txt + AGENTS.md when present and degrades cleanly when absent."""
    _seed_workspace(tmp_path, include_agents_md=True)
    config = {"max_iterations": 5, "memory": {"max_tokens": 6000}}
    base_registry = ToolRegistry(uds_server=None, config=config)

    reviewer = ReviewPlanAgent(
        llm_provider=SequencedLLMProvider([]),
        config=config,
        base_registry=base_registry,
        workspace_root=str(tmp_path),
    )
    prompt = reviewer._build_system_prompt("- file_system: read")
    assert "adversarial Plan Reviewer" in prompt
    assert prompt.count("Pre-Approval Plan Review Gate") == 1
    assert "AVAILABLE TOOLS:\n- file_system: read" in prompt
    assert f"WORKSPACE ROOT: {tmp_path}" in prompt

    # Remove AGENTS.md and confirm clean fallback
    (tmp_path / "AGENTS.md").unlink()
    prompt_no_agents = reviewer._build_system_prompt("- file_system: read")
    assert "adversarial Plan Reviewer" in prompt_no_agents
    assert "Repository Guidelines (AGENTS.md)" not in prompt_no_agents


@pytest.mark.asyncio
async def test_review_plan_defects_pass_and_round_cap(tmp_path: Path, mock_vector_store):
    """Verifies alias canonicalization, defect/PASS formatting, 2-round cap, and ephemeral cleanup."""
    _seed_workspace(tmp_path)
    llm = SequencedLLMProvider(
        [
            {
                "reasoning": "Found a threshold collision.",
                "tool": "finish_task",
                "tool_args": {
                    "summary": "1. [THRESHOLD COLLISIONS] agent_loop.py::run — 85% collides with 1.00 watermark.",
                    "success": True,
                },
            },
            {
                "reasoning": "All checks pass.",
                "tool": "finish_task",
                "tool_args": {"summary": "PASS", "success": True},
            },
        ]
    )

    config = {"max_iterations": 5, "memory": {"max_tokens": 6000}}
    manager = AgentManager(
        uds_server=None,
        config=config,
        workspace_root=str(tmp_path),
        llm_provider=llm,
    )
    registry = ToolRegistry(uds_server=None, config=config, agent_manager=manager)

    # Round 1 (using 'path' alias to verify canonicalize_tool_args)
    r1 = await registry.execute_tool_async("review_plan", {"path": "docs/sample-plan.md"})
    assert r1 is not None
    assert f"[Plan Review Round 1/{MAX_REVIEW_ROUNDS}] DEFECTS FOUND:" in r1
    assert "THRESHOLD COLLISIONS" in r1

    # Round 2 -> PASS
    r2 = await registry.execute_tool_async("review_plan", {"plan_path": "docs/sample-plan.md"})
    assert r2 == f"[Plan Review Round 2/{MAX_REVIEW_ROUNDS}] PASS — Ready to mark PROPOSED."

    # Round 3 -> Capped without invoking the LLM
    r3 = await registry.execute_tool_async("review_plan", {"plan_path": "docs/sample-plan.md"})
    assert r3 is not None and "REVIEW_CAP_REACHED" in r3
    assert len(llm.calls) == 2

    # Ephemeral reviewer instances & tasks must be cleaned up
    assert manager.agents == {}
    assert manager.active_tasks == {}


@pytest.mark.asyncio
async def test_review_plan_rejects_missing_and_outside_workspace_paths(tmp_path: Path, mock_vector_store):
    """Paths missing or escaping workspace_root must fail fast before invoking the LLM."""
    _seed_workspace(tmp_path)
    llm = SequencedLLMProvider([])
    config = {"max_iterations": 5, "memory": {"max_tokens": 6000}}
    manager = AgentManager(uds_server=None, config=config, workspace_root=str(tmp_path), llm_provider=llm)
    registry = ToolRegistry(uds_server=None, config=config, agent_manager=manager)

    missing_res = await manager.review_plan("docs/does-not-exist.md", base_registry=registry)
    assert "Plan file not found" in missing_res

    escape_res = await manager.review_plan("../outside.md", base_registry=registry)
    assert "outside the authorized workspace root" in escape_res
    assert len(llm.calls) == 0


@pytest.mark.asyncio
async def test_isolated_reviewer_context_from_primary_agent(tmp_path: Path, mock_vector_store):
    """Reviewer must start with a clean context and never see the primary agent's chat history."""
    _seed_workspace(tmp_path)
    llm = SequencedLLMProvider(
        [
            {
                "reasoning": "Verified plan.",
                "tool": "finish_task",
                "tool_args": {"summary": "PASS", "success": True},
            }
        ]
    )

    config = {"max_iterations": 5, "memory": {"max_tokens": 6000}}
    manager = AgentManager(uds_server=None, config=config, workspace_root=str(tmp_path), llm_provider=llm)

    primary = manager.get_or_create("primary", session_id="primary-session")
    secret_marker = "PRIMARY_SECRET_CHAIN_OF_THOUGHT_XYZ"
    primary.state.history.append(Message(role=Role.USER, content=secret_marker))

    res = await manager.review_plan("docs/sample-plan.md", base_registry=primary.tool_registry)
    assert "PASS" in res
    assert len(llm.calls) == 1

    reviewer_prompt_blob = "\n".join(msg.get("content", "") for msg in llm.calls[0])
    assert secret_marker not in reviewer_prompt_blob

@pytest.mark.asyncio
async def test_review_plan_incomplete_and_final_iteration_warning(tmp_path: Path, mock_vector_store, monkeypatch):
    """Verify the critic receives FINAL ITERATION WARNING on its last turn and timeouts return REVIEW_INCOMPLETE."""
    _seed_workspace(tmp_path)
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("y = 2\n", encoding="utf-8")

    # Force a 2-iteration cap where the critic never calls finish_task
    monkeypatch.setattr("services.orchestrator.src.agent.review_plan_agent.REVIEWER_MAX_ITERATIONS", 2)

    llm = SequencedLLMProvider(
        [
            {"reasoning": "Read a.py", "tool": "file_system", "tool_args": {"action": "read", "path": "a.py"}},
            {"reasoning": "Read b.py", "tool": "file_system", "tool_args": {"action": "read", "path": "b.py"}},
        ]
    )

    config = {"max_iterations": 5, "memory": {"max_tokens": 6000}}
    manager = AgentManager(uds_server=None, config=config, workspace_root=str(tmp_path), llm_provider=llm)
    registry = ToolRegistry(uds_server=None, config=config, agent_manager=manager)

    res = await manager.review_plan("docs/sample-plan.md", base_registry=registry)

    assert f"[Plan Review Round 1/{MAX_REVIEW_ROUNDS}] REVIEW_INCOMPLETE" in res
    assert "DEFECTS FOUND" not in res
    assert len(llm.calls) == 2

    # Turn 0 should NOT have the final-iteration warning; Turn 1 MUST have it
    assert "FINAL ITERATION WARNING" not in llm.calls[0][-1]["content"]
    assert "FINAL ITERATION WARNING" in llm.calls[1][-1]["content"]

@pytest.mark.asyncio
async def test_notes_only_passes_and_round2_uses_delta_verification(tmp_path: Path, mock_vector_store):
    """[NOTE]-only verdicts pass; [BLOCKER] verdicts trigger Round 2 delta verification."""
    _seed_workspace(tmp_path)
    llm = SequencedLLMProvider(
        [
            # Round 1: returns 1 BLOCKER + 1 NOTE
            {
                "reasoning": "Found one blocker and one minor note.",
                "tool": "finish_task",
                "tool_args": {
                    "summary": (
                        "1. [BLOCKER] [MATH] provider.py::generate — sleep_budget can exceed ceiling.\n"
                        "2. [NOTE] [PROSE] plan.md — minor typo in heading."
                    ),
                    "success": True,
                },
            },
            # Round 2: returns only a NOTE -> should PASS
            {
                "reasoning": "Blocker resolved; only a minor note remains.",
                "tool": "finish_task",
                "tool_args": {
                    "summary": "1. [NOTE] [PROSE] plan.md — optional wording cleanup.",
                    "success": True,
                },
            },
        ]
    )

    config = {"max_iterations": 5, "memory": {"max_tokens": 6000}}
    manager = AgentManager(uds_server=None, config=config, workspace_root=str(tmp_path), llm_provider=llm)
    registry = ToolRegistry(uds_server=None, config=config, agent_manager=manager)

    r1 = await manager.review_plan("docs/sample-plan.md", base_registry=registry)
    assert "DEFECTS FOUND:" in r1

    r2 = await manager.review_plan("docs/sample-plan.md", base_registry=registry)
    assert "PASS (non-blocking notes only)" in r2
    assert "Ready to mark PROPOSED." in r2

    # Verify Round 2's prompt was scoped to DELTA VERIFICATION with the Round 1 blocker
    round2_user_prompt = llm.calls[1][1]["content"]
    assert "DELTA VERIFICATION" in round2_user_prompt
    assert "sleep_budget can exceed ceiling" in round2_user_prompt
    assert "minor typo in heading" not in round2_user_prompt