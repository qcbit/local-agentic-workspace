"""Tests for dynamic ``ollama show`` thinking-level discovery.

These cover the failure mode that motivated discovery: this Ollama build
silently ignores an unrecognized ``reasoning_effort`` instead of rejecting it,
so a mismatched level produces a successful completion with thinking quietly
off. The discovery warning is the only signal such a mismatch will ever emit.

Run with: ``python -m unittest test_model_specs -v``
"""

import importlib.util
import json
import logging
import tempfile
import unittest
from pathlib import Path

_MODULE_PATH = (
    Path(__file__).resolve().parent
    / "services"
    / "orchestrator"
    / "src"
    / "llm"
    / "model_specs.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("model_specs", _MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ms = _load_module()


class TestLevelParsing(unittest.TestCase):
    def test_orders_and_dedupes_advertised_levels(self):
        # Out-of-order and duplicated input must come back sorted into
        # SUPPORTED_LEVELS order with no repeats.
        text = "capabilities: high, low, medium\nThinking: xhigh, high supported\n"
        self.assertEqual(
            ms._parse_levels(text), ["low", "medium", "high", "xhigh"]
        )

    def test_xhigh_is_not_counted_as_high_twice(self):
        # 'xhigh' contains 'high'; the word-boundary pattern must not double count.
        levels = ms._parse_levels("thinking levels: xhigh")
        self.assertEqual(levels.count("high"), 0)
        self.assertEqual(levels, ["xhigh"])

    def test_off_is_normalized_to_none(self):
        self.assertEqual(ms._parse_levels("disable thinking: off"), ["none"])

    def test_unrelated_output_yields_nothing(self):
        self.assertEqual(ms._parse_levels("param stop: [EOS]"), [])

    def test_empty_input_is_safe(self):
        self.assertEqual(ms._parse_levels(""), [])


class TestEndpointDetection(unittest.TestCase):
    def test_local_endpoint_is_accepted(self):
        self.assertIsNotNone(
            ms._base_url("http://localhost:11434/v1/chat/completions")
        )

    def test_remote_endpoint_is_rejected(self):
        # Discovery must never shell out against a host it does not own.
        self.assertIsNone(ms._base_url("https://api.openai.com/v1/chat/completions"))

    def test_missing_endpoint_is_rejected(self):
        self.assertIsNone(ms._base_url(None))


class TestResolveLevel(unittest.TestCase):
    def setUp(self):
        self._original = ms.discover_and_cache

    def tearDown(self):
        ms.discover_and_cache = self._original

    def test_blank_normalizes_to_none(self):
        ms.discover_and_cache = lambda *a, **k: ["low", "medium"]
        self.assertIsNone(ms.resolve_level("m", requested="   "))

    def test_step_override_wins_over_configured(self):
        ms.discover_and_cache = lambda *a, **k: ["low", "medium", "high"]
        with self.assertLogs(ms.logger, level="INFO") as captured:
            result = ms.resolve_level(
                "m", requested="low", step_override="high"
            )
        self.assertEqual(result, "high")
        self.assertTrue(any("step_override" in line for line in captured.output))

    def test_unsupported_level_warns(self):
        ms.discover_and_cache = lambda *a, **k: ["low", "medium"]
        with self.assertLogs(ms.logger, level="WARNING") as captured:
            ms.resolve_level("m", requested="xhigh")
        self.assertTrue(any("silently ignores" in line for line in captured.output))

    def test_supported_level_does_not_warn(self):
        ms.discover_and_cache = lambda *a, **k: ["low", "medium", "high"]
        with self.assertLogs(ms.logger, level="INFO") as captured:
            result = ms.resolve_level("m", requested="medium")
        self.assertEqual(result, "medium")
        self.assertFalse(any("WARNING" in line for line in captured.output))


class TestCacheMerge(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "modelSpecs.json"
        self._original = ms.discover_levels

    def tearDown(self):
        ms.discover_levels = self._original
        self._tmp.cleanup()

    def test_discovery_preserves_existing_recommended_max(self):
        self.path.write_text(
            json.dumps({"qwen3.8:latest": {"recommendedMax": 32768}})
        )
        ms.discover_levels = lambda model, url=None: ["low", "medium"]

        levels = ms.discover_and_cache(
            "qwen3.8:latest", path=self.path
        )

        self.assertEqual(levels, ["low", "medium"])
        saved = json.loads(self.path.read_text())
        # Discovery must merge, never clobber, extension-side data.
        self.assertEqual(saved["qwen3.8:latest"]["recommendedMax"], 32768)
        self.assertEqual(saved["qwen3.8:latest"]["thinking_levels"], ["low", "medium"])

    def test_uninspectable_model_falls_back_to_stale_cache(self):
        self.path.write_text(
            json.dumps(
                {
                    "old:latest": {
                        "recommendedMax": 8192,
                        "thinking_levels": ["medium"],
                        "thinking_levels_discovered_at": 1,
                    }
                }
            )
        )
        ms.discover_levels = lambda model, url=None: None

        levels = ms.discover_and_cache("old:latest", path=self.path)

        # A failed inspection must not downgrade a model to 'cannot think'.
        self.assertEqual(levels, ["medium"])


if __name__ == "__main__":
    unittest.main()
