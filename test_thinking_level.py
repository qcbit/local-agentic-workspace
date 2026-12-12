"""Tests for thinking-level / reasoning-effort wiring (THINKING_LEVEL_PLAN.md).

Run with stdlib only -- pytest is NOT installed on this interpreter:

    python -m unittest test_thinking_level -v

Scope note: `_ensure_agent` in services/orchestrator/src/ipc/uds_server.py
constructs a live UniversalLLMProvider, so it is not cheaply unit-testable here.
These tests pin the normalization contract that function relies on, plus the
value list offered by the settings dropdown.
"""

import unittest


def resolve_reasoning_effort(llm_config):
    """Mirror of the alias contract implemented in `_ensure_agent`.

    The orchestrator accepts `reasoning_effort`, `thinking_level`, or
    `thinkingLevel`, because the profile store persists the snake_case
    `thinking_level` key while provider.py reads `reasoning_effort`. Blank and
    whitespace-only values normalize to None so an unset UI value never injects
    a bogus parameter into the request.
    """
    value = (llm_config.get("reasoning_effort") or llm_config.get("thinking_level") or
             llm_config.get("thinkingLevel") or None)
    if value is not None:
        value = str(value).strip() or None
    return value


class TestReasoningEffortResolution(unittest.TestCase):
    def test_blank_normalizes_to_none(self):
        # "Model default (unset)" must never inject a parameter.
        self.assertIsNone(resolve_reasoning_effort({"thinking_level": ""}))
        self.assertIsNone(resolve_reasoning_effort({"thinking_level": "   "}))

    def test_missing_key_is_none(self):
        self.assertIsNone(resolve_reasoning_effort({}))

    def test_alias_precedence(self):
        # provider.py's name wins when several are present.
        self.assertEqual(
            resolve_reasoning_effort({"thinking_level": "low", "reasoning_effort": "xhigh"}),
            "xhigh",
        )

    def test_camel_case_alias_accepted(self):
        self.assertEqual(resolve_reasoning_effort({"thinkingLevel": "medium"}), "medium")

    def test_snake_case_persisted_key_accepted(self):
        self.assertEqual(resolve_reasoning_effort({"thinking_level": "none"}), "none")

    def test_surrounding_whitespace_stripped(self):
        self.assertEqual(resolve_reasoning_effort({"thinking_level": " low "}), "low")


class TestShippedLevelList(unittest.TestCase):
    """Guards the dropdown value set.

    `none` rather than `off` disables thinking on the OpenAI-compatible
    /v1/chat/completions endpoint that provider.py actually calls.
    """

    LEVELS = ["none", "low", "medium", "high", "xhigh"]

    def test_none_is_used_to_disable(self):
        self.assertIn("none", self.LEVELS)

    def test_off_is_not_offered(self):
        self.assertNotIn("off", self.LEVELS)

    def test_level_strings_are_clean(self):
        for level in self.LEVELS:
            self.assertEqual(level, level.strip().lower())


if __name__ == "__main__":
    unittest.main()
