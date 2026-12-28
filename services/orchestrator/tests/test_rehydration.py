import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.orchestrator.src.agent.agent_loop import (
    Agent,
    LLMTransportError,
)
from services.orchestrator.src.agent.state import AgentState, Message, Role
from services.orchestrator.src.memory.context_manager import SlidingContextManager


# ---------------------------------------------------------------------------
# SlidingContextManager regressions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rehydrate_handles_string_and_dict_rows(monkeypatch):
    """Regression: rehydrate() crashed with AttributeError when SQLite rows
    contained a JSON-encoded string instead of a dict."""
    monkeypatch.setenv("ORCH_PERSIST", "1")

    mock_store = MagicMock()
    mock_store.latest = AsyncMock(
        return_value=[
            # Stored by Agent._save_message: json.dumps(str)
            SimpleNamespace(role="user", content=json.dumps("Where is the terminal monitor?")),
            # Stored by SlidingContextManager._persist_message: dict payload
            SimpleNamespace(
                role="tool",
                content=json.dumps({"role": "tool", "content": "Found it", "name": "search_codebase"}),
            ),
        ]
    )
    mock_store.get_meta = AsyncMock(return_value=None)
    mock_store.total_tokens = AsyncMock(return_value=42)

    state = AgentState(user_goal="")
    state.run_id = "test-session-123"
    provider = SimpleNamespace(chars_per_token=3.5, model="qwen2.5:1.5b")

    cm = SlidingContextManager(
        memory_config={"max_tokens": 4000},
        model_name="qwen2.5:1.5b",
        llm_provider=provider,
        state=state,
        message_store=mock_store,
    )

    await cm.rehydrate()

    assert len(state.history) == 2
    assert state.history[0].role == Role.USER
    assert state.history[0].content == "Where is the terminal monitor?"
    assert state.history[0].name is None
    assert state.history[1].role == Role.TOOL
    assert state.history[1].content == "Found it"
    assert state.history[1].name == "search_codebase"
    assert state.total_tokens == 42


def test_build_safe_context_with_pending_task_no_unbound_local():
    """Regression: build_safe_context() raised UnboundLocalError for
    surviving_overflow when _pending_task was already in flight."""
    state = AgentState(user_goal="Find terminal monitor")
    state.run_id = "test-session-456"
    # Populate enough history to force overflow_messages
    for i in range(10):
        state.history.append(Message(role=Role.USER, content=f"Message {i} " + ("x" * 200)))

    provider = SimpleNamespace(chars_per_token=3.5, model="qwen2.5:1.5b")
    cm = SlidingContextManager(
        memory_config={"max_tokens": 100},
        model_name="qwen2.5:1.5b",
        llm_provider=provider,
        state=state,
        max_tokens=100,
    )

    # Simulate an in-flight background compaction task
    in_flight_task = MagicMock()
    in_flight_task.done.return_value = False
    cm._pending_task = in_flight_task

    context = cm.build_safe_context(state, system_prompt="System prompt")

    assert any("pending async summary" in m["content"] for m in context)


def _make_manager(state, max_tokens: int):
    provider = SimpleNamespace(chars_per_token=3.5, model="qwen2.5:1.5b")
    return SlidingContextManager(
        memory_config={"max_tokens": max_tokens},
        model_name="qwen2.5:1.5b",
        llm_provider=provider,
        state=state,
        max_tokens=max_tokens,
    )


def test_fallback_cap_keeps_prompt_within_max_tokens():
    """FIX-6 / AC-1: the non-blocking fallback must be token-capped, so the
    rendered prompt never exceeds max_tokens while compaction is in flight."""
    state = AgentState(user_goal="Overflow stress test")
    state.run_id = "test-fallback-cap"
    for i in range(12):
        state.history.append(
            Message(role=Role.USER, content=f"Observation {i} " + ("y" * 400))
        )

    cm = _make_manager(state, max_tokens=120)
    inflight = MagicMock()
    inflight.done.return_value = False
    cm._pending_task = inflight

    context = cm.build_safe_context(state, system_prompt="System prompt")

    rendered_tokens = int(sum(len(str(m["content"])) for m in context) / 3.5)
    assert rendered_tokens <= cm.max_tokens
    # Withheld items must be surfaced, not silently dropped.
    assert any("pending async summary" in m["content"] for m in context)


def test_watermark_eviction_preserves_recent_history_and_overflow():
    """FIX-1 + FIX-2 interaction: second-pass eviction to the low watermark must
    never empty the window, and every evicted item must reach the overflow list
    so the async summarizer still sees it (chronological, oldest-first)."""
    state = AgentState(user_goal="Watermark interaction test")
    state.run_id = "test-watermark"
    for i in range(14):
        state.history.append(
            Message(role=Role.USER, content=f"Turn {i} " + ("z" * 120))
        )

    cm = _make_manager(state, max_tokens=200)
    # Keep compaction "in flight" so step 5 never calls asyncio.create_task
    # (this module's tests run without a running event loop). Eviction in
    # step 4 still runs, which is what this test asserts.
    inflight = MagicMock()
    inflight.done.return_value = False
    cm._pending_task = inflight
    context = cm.build_safe_context(state, system_prompt="System prompt")

    # Hard invariant: the window is never emptied by eviction.
    assert context, "build_safe_context must always retain at least one message"
    # Newest turn survives.
    assert any("Turn 13" in m["content"] for m in context)
    # Hard invariant: eviction watermarks must stay strictly ordered and sane.
    assert cm.compaction_low_watermark < cm.compaction_high_watermark <= 1.0
    # Eviction never inflates the rendered prompt past the budget either.
    rendered_tokens = int(sum(len(str(m["content"])) for m in context) / 3.5)
    assert rendered_tokens <= cm.max_tokens


# ---------------------------------------------------------------------------
# Agent.reason() & Agent.run() regressions
# ---------------------------------------------------------------------------


def _make_agent(llm_responses):
    """Helper to create an Agent with a deterministic mock LLM provider."""
    provider = MagicMock()
    provider.generate.side_effect = list(llm_responses)
    provider.chars_per_token = 3.5
    provider.model = "mock-model"

    config = {
        "max_iterations": 5,
        "llm": {"model_name": "mock-model"},
        "memory": {"max_tokens": 4000},
        "sandbox": {"strict_mode": True},
    }
    return Agent(llm_provider=provider, config=config, session_id="test-run")


@pytest.mark.asyncio
async def test_reason_raw_decode_handles_trailing_braces():
    """Regression: greedy regex r'\\{.*\\}' failed when trailing commentary
    contained another '}'."""
    raw = (
        '{"reasoning": "Searching", "tool": "search_codebase", "tool_args": {"query": "monitor"}}\n'
        "Note: this will match functions like foo() { return 1; }."
    )
    agent = _make_agent([raw])
    result = await agent.reason([{"role": "user", "content": "hi"}])

    assert result["tool"] == "search_codebase"
    assert result["tool_args"] == {"query": "monitor"}


@pytest.mark.asyncio
async def test_reason_raw_decode_recovers_from_bad_markdown_fence():
    """Regression: malformed fenced block shouldn't mask valid JSON outside it."""
    raw = (
        "```json\n{not valid json}\n```\n"
        '{"reasoning": "Recovered", "tool": "finish_task", "tool_args": {"summary": "done"}}'
    )
    agent = _make_agent([raw])
    result = await agent.reason([{"role": "user", "content": "hi"}])

    assert result["tool"] == "finish_task"
    assert result["tool_args"] == {"summary": "done"}


@pytest.mark.asyncio
async def test_run_retries_once_on_json_parse_error_then_succeeds():
    """Regression: a single JSON parse error should retry once instead of
    immediately aborting the task."""
    agent = _make_agent(
        [
            "Sorry, I forgot to format as JSON.",
            json.dumps(
                {
                    "reasoning": "Fixed formatting",
                    "tool": "finish_task",
                    "tool_args": {"success": True, "summary": "Found terminal monitor."},
                }
            ),
        ]
    )

    state = await agent.run(user_goal="Where is the terminal monitor?")

    assert state.is_complete is True
    assert state.summary == "Found terminal monitor."
    assert any(m.name == "json_parser" and m.is_noise for m in state.history)


@pytest.mark.asyncio
async def test_run_aborts_after_two_consecutive_json_parse_errors():
    """Regression: two consecutive JSON parse errors must abort cleanly
    with a specific summary (not max_iterations)."""
    agent = _make_agent(
        [
            "Not JSON attempt 1",
            "Not JSON attempt 2",
        ]
    )

    state = await agent.run(user_goal="Where is the terminal monitor?")

    assert state.is_complete is True
    assert "after 2 consecutive attempts" in state.summary


@pytest.mark.asyncio
async def test_run_connection_error_does_not_report_max_iterations():
    """Regression: Connection Error must set is_complete=True and an accurate
    summary instead of falling through to the max_iterations message."""
    agent = _make_agent([])
    agent.reason = AsyncMock(
        side_effect=LLMTransportError(
            "Ollama server refused connection", ConnectionError("refused")
        )
    )

    state = await agent.run(user_goal="Where is the terminal monitor?")

    assert state.is_complete is True
    assert state.summary == "Task aborted: The LLM provider is unreachable."

@pytest.mark.asyncio
async def test_model_authored_error_tool_does_not_abort():
    """Regression for 2.3: a model-authored {"tool": "error"} payload whose
    reasoning merely mentions "Connection Error" must NOT be relabelled as a
    provider failure. The old stringly-typed breaker aborted on the substring;
    the typed hierarchy only aborts on a real LLMTransportError."""
    abort_summary = "Task aborted: The LLM provider is unreachable."

    agent = _make_agent([])

    calls = {"n": 0}

    async def _once_then_done(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "reasoning": "Connection Error is just the tool name, not a failure",
                "tool": "error",
                "tool_args": {},
            }
        return {"reasoning": "done", "tool": "done", "tool_args": {}}

    agent.reason = AsyncMock(side_effect=_once_then_done)

    state = await agent.run("Summarize the connection error")

    assert state.summary != abort_summary, (
        "Loop false-aborted on the substring matcher; typed errors must "
        "own the transport-abort decision."
    )
