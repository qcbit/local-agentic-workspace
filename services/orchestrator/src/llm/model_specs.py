"""Dynamic thinking-level discovery for local Ollama models.

See ``THINKING_LEVEL_PLAN.md``. This Ollama build *silently ignores* an
unrecognized ``reasoning_effort`` value: requesting ``"bogus"`` returns a normal
completion rather than a 400. The failure mode is therefore not a rejected
request, it is a silent no-op that looks like it worked while doing nothing.

Discovery closes that gap by asking the running server which thinking levels a
model actually advertises, and caching the answer so the check costs one call
per model instead of one per request.

The cache lives in ``apps/vscode-extension/src/modelSpecs.json`` next to the
existing ``recommendedMax`` entries and merges into it rather than replacing it,
so a discovery run can never destroy extension-side data.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

#: Levels the settings panel offers. ``none`` (not ``off``) is what disables
#: thinking on the OpenAI-compatible ``/v1/chat/completions`` endpoint that
#: ``provider.py`` actually calls.
SUPPORTED_LEVELS: Tuple[str, ...] = ("none", "low", "medium", "high", "xhigh")

_REPO_ROOT = Path(__file__).resolve().parents[4]
MODEL_SPECS_PATH = Path(
    os.getenv(
        "AGENTIC_MODEL_SPECS_PATH",
        str(_REPO_ROOT / "apps" / "vscode-extension" / "src" / "modelSpecs.json"),
    )
)

#: Re-discover once the cached answer is older than this.
TTL_SECONDS = 7 * 24 * 3600

# The longer `x*high` alternatives must precede the bare `high` alternative so the
# longer level wins; the leading `\b` also stops `high` from matching inside `xhigh`.
_LEVEL_PATTERN = re.compile(
    r"\b(x-?high|xhigh|high|medium|low|none|off)\b", re.IGNORECASE
)

_NORMALIZED: Dict[str, str] = {
    "xhigh": "xhigh",
    "x-high": "xhigh",
    "high": "high",
    "medium": "medium",
    "low": "low",
    "none": "none",
    # Some builds advertise "off"; the OpenAI-compatible endpoint wants "none".
    "off": "none",
}


def _base_url(endpoint_url: Optional[str]) -> Optional[str]:
    """Return the local Ollama base URL, or ``None`` for a remote endpoint.

    Mirrors the local-Ollama detection in ``provider.py`` so discovery never
    shells out against a host it does not own.
    """
    if not endpoint_url:
        return None
    parsed = urlparse(endpoint_url)
    host = (parsed.hostname or "").lower()
    if not (host in ("127.0.0.1", "localhost", "0.0.0.0") or parsed.port == 11434):
        return None
    base = endpoint_url.split("/chat/completions")[0].split("/responses")[0]
    return base.rstrip("/") or "http://localhost:11434"


def _parse_levels(text: str) -> List[str]:
    """Map free-form ``ollama show`` output onto :data:`SUPPORTED_LEVELS`.

    Word-boundary matching matters: ``xhigh`` contains ``high``, so a naive
    substring scan would double-count a level the model may not support.
    """
    found = set()
    for match in _LEVEL_PATTERN.findall(text or ""):
        normalized = _NORMALIZED.get(match.lower())
        if normalized:
            found.add(normalized)
    # Preserve SUPPORTED_LEVELS ordering rather than set order.
    return [level for level in SUPPORTED_LEVELS if level in found]


def discover_levels(
    model: str, endpoint_url: Optional[str] = None
) -> Optional[List[str]]:
    """Ask ``ollama show`` which thinking levels ``model`` advertises.

    Returns ``None`` when the model could not be inspected (unknown model, CLI
    absent, server down) so callers can fall back to a stale cache instead of
    concluding the model is incapable of thinking.
    """
    env = dict(os.environ)
    base = _base_url(endpoint_url)
    if base:
        env["OLLAMA_HOST"] = urlparse(base).netloc or base
    try:
        proc = subprocess.run(
            ["ollama", "show", model],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("ollama show %s unavailable: %s", model, exc)
        return None

    if proc.returncode != 0:
        logger.debug(
            "ollama show %s exited %d: %s",
            model,
            proc.returncode,
            (proc.stderr or "").strip()[:200],
        )
        return None

    levels = _parse_levels(proc.stdout)
    logger.debug("Discovered thinking levels for %s: %s", model, levels or "none")
    return levels


def load_specs(path: Path = MODEL_SPECS_PATH) -> Dict[str, Any]:
    """Read the shared model-specs cache, tolerating a missing or corrupt file."""
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        logger.warning("Could not read model specs cache %s: %s", path, exc)
        return {}
    return raw if isinstance(raw, dict) else {}


def save_specs(specs: Dict[str, Any], path: Path = MODEL_SPECS_PATH) -> bool:
    """Persist the cache. Failure here is logged, never raised: discovery is an
    optimization and must not take the agent loop down with it."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(specs, indent=2, sort_keys=True) + "\n")
        return True
    except OSError as exc:
        logger.warning("Could not write model specs cache %s: %s", path, exc)
        return False


def discover_and_cache(
    model: str,
    endpoint_url: Optional[str] = None,
    force: bool = False,
    path: Path = MODEL_SPECS_PATH,
) -> List[str]:
    """Return cached thinking levels for ``model``, refreshing when stale.

    Existing keys (``recommendedMax`` and anything the extension added) are
    preserved; only the ``thinking_*`` keys are written.
    """
    specs = load_specs(path)
    entry = specs.get(model)
    if not isinstance(entry, dict):
        entry = {}

    cached = entry.get("thinking_levels")
    cached_at = entry.get("thinking_levels_discovered_at") or 0
    fresh = (
        isinstance(cached, list)
        and not force
        and (time.time() - float(cached_at)) < TTL_SECONDS
    )
    # `fresh` already implies `cached` is a list, but mypy cannot narrow through
    # an intermediate boolean, so restate the isinstance check to satisfy it.
    if fresh and isinstance(cached, list):
        return [str(level) for level in cached]

    discovered = discover_levels(model, endpoint_url)
    if discovered is None:
        # Uninspectable: trust a stale cache over an empty one.
        return [str(level) for level in cached] if isinstance(cached, list) else []

    entry["thinking_levels"] = discovered
    entry["thinking_levels_discovered_at"] = int(time.time())
    entry["thinking_supported"] = bool(discovered)
    specs[model] = entry
    save_specs(specs, path)
    return discovered


def resolve_level(
    model: str,
    requested: Optional[str] = None,
    endpoint_url: Optional[str] = None,
    step_override: Optional[str] = None,
    path: Path = MODEL_SPECS_PATH,
) -> Optional[str]:
    """Resolve the effective thinking level for one call and log the outcome.

    ``step_override`` (per-step, supplied by the state machine) wins over the
    configured ``requested`` level, so a step can escalate or suppress thinking
    without rewriting the profile.

    Because this build ignores an unknown level instead of rejecting it, an
    unsupported level is logged at WARNING -- a loud warning is the only signal
    this failure mode will ever produce.
    """
    value = step_override if step_override else requested
    if value is not None:
        value = str(value).strip() or None

    source = "step_override" if step_override else "configured"
    if not value:
        logger.info("[thinking] model=%s | level=unset (%s) | model default applies", model, source)
        return None

    logger.info(
        "[thinking] model=%s | level=%s (%s) | requesting reasoning_effort=%s",
        model,
        value,
        source,
        value,
    )

    discovered = discover_and_cache(model, endpoint_url, path=path)
    if discovered and value not in discovered:
        logger.warning(
            "[thinking] model=%s does not advertise '%s' (advertises: %s). "
            "This build silently ignores unrecognized reasoning_effort, so the "
            "request will succeed with thinking effectively disabled.",
            model,
            value,
            ", ".join(discovered),
        )
    return value
