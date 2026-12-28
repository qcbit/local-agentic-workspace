"""Agent construction and memory-pressure escalation tests.

Rewritten against the current API.  The previous version targeted an interface
that no longer exists:

* ``asyncio.coroutine`` -- removed in Python 3.11 (this venv is 3.12).
* ``Agent(memory_config=..., llm_config=...)`` -- ``Agent.__init__`` never
  accepted those; it reads a single ``config`` dict via ``config.get("memory")``
  and ``config.get("llm")``.
* ``llm_provider.agenerate`` -- no production call site exists for it.

The escalation test is now ``xfail``: its assertion surface (a ``volatile_state``
dict on ``result["state"]`` carrying "WARNING: Memory pressure is" and
"ABORTING TASK") does not exist in the current API at all.  See
``test_escalation_surface_is_absent`` below for the exact gap.
"""

import inspect
from dataclasses import fields

import pytest

from src.agent.agent_loop import Agent
from src.agent.state import AgentState


class StubLLMProvider:
    """Minimal stand-in for ``UniversalLLMProvider``.

    Deliberately a plain class rather than ``unittest.mock.Mock``.
    ``Agent.__init__`` constructs a real ``SlidingContextManager``, whose
    ``__init__`` coerces provider attributes through
    ``getattr(llm_provider, name, default)`` -- e.g. ``float(getattr(
    llm_provider, "chars_per_token", 3.5))``.  A ``Mock`` auto-vivifies every
    attribute as yet another ``Mock``, so the first coercion raises ``TypeError``
    and every subsequent numeric attribute would need stubbing in turn.  A plain
    stub falls through to each real default instead, resolving the whole chain in
    one move.
    """

    model = "stub-model"
    chars_per_token = 3.5


def _build_agent() -> Agent:
    """Construct an ``Agent`` with a small context window."""
    return Agent(
        llm_provider=StubLLMProvider(),
        config={
            "memory": {"max_tokens": 1000},
            "llm": {"context_length": 2000},
        },
    )


def test_agent_constructs_with_stub_provider_and_config():
    """``Agent`` accepts a plain provider stub plus a nested ``config`` dict."""
    agent = _build_agent()
    assert agent is not None


def test_run_signature_has_no_state_or_context_kwargs():
    """Locks the current ``Agent.run`` contract.

    The old test called ``agent.run([...], state=..., context=...)``; those
    kwargs do not exist, and the input is a goal *string*, not a task list.
    """
    params = inspect.signature(Agent.run).parameters
    assert "user_goal" in params
    assert "state" not in params
    assert "context" not in params
    assert params["user_goal"].annotation == "typing.Optional[str]" or "Optional" in str(
        params["user_goal"].annotation
    )


def test_agent_state_fields():
    """``AgentState`` is the dataclass ``Agent.run`` actually returns."""
    names = {f.name for f in fields(AgentState)}
    assert names == {
        "user_goal",
        "history",
        "is_complete",
        "is_canceled",
        "iterations",
        "max_iterations",
        "summary",
        "run_id",
        "workflow_context",
        "total_tokens",
    }


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Memory-pressure warning/escalation surface is absent from the current "
        "API: AgentState has no `volatile_state` field and Agent.run() takes no "
        "`state`/`context` kwargs, so the original "
        "test_warning_escalates_after_three_turns cannot be expressed. Rehome "
        "this intent at the SlidingContextManager/compaction layer."
    ),
)
def test_escalation_surface_is_absent():
    """Fails on purpose while the escalation surface is missing.

    Deliberately asserts on a field name rather than calling ``agent.run()``:
    a real run would attempt an actual LLM generation, making this slow and
    network-dependent instead of a deterministic signal.
    """
    names = {f.name for f in fields(AgentState)}
    assert "volatile_state" in names, (
        "AgentState still exposes no `volatile_state`; the memory-pressure "
        "warning/escalation test has nothing to assert against."
    )
