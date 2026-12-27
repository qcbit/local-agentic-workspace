import logging
import os
from typing import Dict, List, Optional, cast, Any
from urllib.parse import urlparse

import httpx
from openai import OpenAI
from opentelemetry import trace

logger = logging.getLogger(__name__)


def _ensure_phoenix_tracing() -> None:
    """Auto-initialise Phoenix tracing if PHOENIX_TRACING env var is set.

    Set ``PHOENIX_TRACING=1`` (optionally ``PHOENIX_COLLECTOR_ENDPOINT`` and
    ``PHOENIX_PROJECT_NAME``) in the environment to enable tracing without
    any code changes.
    """
    if os.getenv("PHOENIX_TRACING") not in ("1", "true", "yes"):
        return
    try:
        from services.orchestrator.src.llm.tracing import setup_phoenix_tracing
        project_name = os.getenv("PHOENIX_PROJECT_NAME", "orchestrator-token-baseline")
        endpoint = os.getenv("PHOENIX_COLLECTOR_ENDPOINT", "http://localhost:6006/v1/traces")
        setup_phoenix_tracing(endpoint=endpoint, project_name=project_name)
    except Exception as exc:
        logger.warning("Could not enable Phoenix tracing: %s", exc)


class UniversalLLMProvider:
    """Connects the Python agent loop using the OpenAI-compatible SDK interface.

    Exposes ``chars_per_token`` as a first-class property so downstream consumers
    (e.g. the context compaction manager) can interrogate the provider instead of
    re-parsing the config dictionary. This keeps the memory system decoupled from
    the config parser.
    """

    def __init__(
        self,
        endpoint_url: str,
        model: str,
        api_key: Optional[str] = None,
        chars_per_token: float = 3.5,
        reasoning_effort: Optional[str] = None,
    ) -> None:
        _ensure_phoenix_tracing()

        # Audit item 2.8: validate config up front so unusable input fails loudly
        # here instead of surfacing a confusing error deep inside the SDK on the
        # first generate() call.
        if not isinstance(endpoint_url, str) or not endpoint_url.strip():
            raise ValueError("UniversalLLMProvider requires a non-empty `endpoint_url`.")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("UniversalLLMProvider requires a non-empty `model`.")

        self.endpoint_url = endpoint_url
        self.model = model
        # Audit item 2.8: a bad chars_per_token is a config typo, not a crash.
        try:
            self.chars_per_token: float = float(chars_per_token)
        except (TypeError, ValueError):
            logger.warning(
                "Invalid chars_per_token=%r; falling back to 3.5.", chars_per_token
            )
            self.chars_per_token = 3.5
        if self.chars_per_token <= 0:
            logger.warning(
                "chars_per_token=%r must be positive; falling back to 3.5.",
                self.chars_per_token,
            )
            self.chars_per_token = 3.5
        self.reasoning_effort = reasoning_effort

        base_url = endpoint_url.split("/chat/completions")[0].split("/responses")[0]
        proxy_url = os.getenv("HTTPS_PROXY") or os.getenv("HTTP_PROXY")
        http_client = httpx.Client(proxy=proxy_url) if proxy_url else None

        parsed = urlparse(endpoint_url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
        self._is_local_ollama: bool = host in ("127.0.0.1", "localhost", "0.0.0.0") or port == 11434

        if host in ("127.0.0.1", "localhost", "0.0.0.0") or port == 11434:
            self.client = OpenAI(base_url=base_url, api_key="ollama", http_client=http_client) # type: ignore[arg-type]
        else:
            if (host == "azure.com" or host.endswith(".azure.com")) and (not api_key or api_key.lower() in ["none", ""]):
                # Audit item 2.1: Azure auth is the most opaque construction-time
                # failure, so wrap the import and credential acquisition separately
                # and fail with actionable context instead of a bare traceback.
                try:
                    from azure.identity import DefaultAzureCredential, get_bearer_token_provider
                except ImportError as e:
                    raise RuntimeError(
                        "Azure Entra ID auth requires the optional 'azure-identity' "
                        f"dependency for endpoint {self.endpoint_url!r}. Install it with "
                        "`pip install azure-identity`, or supply an explicit `api_key`."
                    ) from e

                try:
                    token_provider = get_bearer_token_provider(
                        DefaultAzureCredential(), "https://ai.azure.com/.default"
                    )
                except Exception as e:
                    raise RuntimeError(
                        "Failed to acquire an Azure Entra ID bearer token for "
                        f"endpoint {self.endpoint_url!r}. Check that you are signed in "
                        "(`az login`) and that the credential chain is available."
                    ) from e
                logger.info("\ud83d\udd10 Azure Entra ID authentication enabled via OpenAI SDK.")
                self.client = OpenAI(base_url=base_url, api_key=token_provider, http_client=http_client) # type: ignore
            else:
                self.client = OpenAI(base_url=base_url, api_key=api_key or "sk-dummy", http_client=http_client) # type: ignore

    def generate(
        self,
        context: list,
        require_json: bool = True,
        reasoning_effort: Optional[str] = None,
    ) -> Optional[str]:
        try:
            parsed = urlparse(self.endpoint_url)
            host = (parsed.hostname or "").lower()
            if (host == "azure.com" or host.endswith(".azure.com")) and "/responses" in self.endpoint_url:
                response = self.client.responses.create(model=self.model, input=context)
                self._log_token_usage(response, context)
                try:
                    import typing
                    return typing.cast(typing.Any, response).output[0].content[0].text
                except (KeyError, IndexError, AttributeError):
                    return str(getattr(response, "output", response))
            else:
                kwargs: Dict[str, Any] = {
                    "model": self.model,
                    "messages": context,
                }
                if require_json:
                    kwargs["response_format"] = {"type": "json_object"}

                if self._is_local_ollama:
                    from services.orchestrator.src.llm.model_specs import resolve_level

                    resolved = resolve_level(
                        self.model,
                        requested=self.reasoning_effort,
                        step_override=reasoning_effort,
                        endpoint_url=self.endpoint_url,
                    )
                    if resolved:
                        kwargs["reasoning_effort"] = resolved

                response = self.client.chat.completions.create(**kwargs)
                self._log_token_usage(response, context)

                resp_any = cast(Any, response)
                if hasattr(resp_any, "choices") and resp_any.choices:
                    choice = resp_any.choices[0]
                    content = choice.message.content or ""
                    if not content.strip():
                        reasoning = getattr(choice.message, "reasoning", None) or ""
                        logger.warning(
                            "⚠️ Empty content from %s | finish_reason=%s | reasoning_chars=%d",
                            self.model,
                            getattr(choice, "finish_reason", None),
                            len(reasoning),
                        )
                    return content
                if hasattr(resp_any, "output") and isinstance(resp_any.output, list) and len(resp_any.output) > 0:
                    if hasattr(resp_any.output[0], "content") and isinstance(resp_any.output[0].content, list) and len(resp_any.output[0].content) > 0:
                        return resp_any.output[0].content[0].text
                return str(getattr(response, "output", response))
        except TypeError as e:
            # Audit item 2.5: a malformed `messages` shape (or a similar
            # programming error) must surface as a bug. A bare re-raise preserves
            # the original traceback and root-cause type instead of relabelling it
            # as an unreachable provider, which was masking real defects.
            logger.error(
                "[Provider Bug] TypeError while building the SDK request: %s", e
            )
            raise
        except Exception as e:
            logger.error(f"\u274c [SDK Connection Error] Failed to generate: {e}")
            # `from e` preserves the root-cause traceback (httpx.ConnectTimeout,
            # openai.AuthenticationError, ...) for the caller. Audit item 2.2.
            raise RuntimeError(f"LLM Provider unreachable: {e}") from e

    def _log_token_usage(self, response: object, context: list) -> None:
        """Extract and log token counts from the API response for baseline tracking.

        This records the *current* pre-prefix-caching token usage so we can
        compare against post-caching numbers in Phoenix.
        """
        try:
            usage = getattr(response, "usage", None)
            if usage is None:
                return
            prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
            completion_tokens = getattr(usage, "completion_tokens", 0) or 0
            total_tokens = getattr(usage, "total_tokens", 0) or 0

            prompt_chars = sum(
                len(msg.get("content") or "") if isinstance(msg, dict) else len(str(getattr(msg, "content", "")))
                for msg in context
            )

            # Extract cached tokens (vLLM/OpenAI compatible)
            cached_tokens = 0
            if hasattr(usage, "prompt_tokens_details") and usage.prompt_tokens_details:
                cached_tokens = getattr(usage.prompt_tokens_details, "cached_tokens", 0)
            
            # Attach custom metrics to the active OTel span so Phoenix can index them
            current_span = trace.get_current_span()
            if current_span.is_recording():
                current_span.set_attribute("llm.token_count.prompt_cache_hit", cached_tokens)
                current_span.set_attribute("llm.token_count.prompt_cache_miss", prompt_tokens - cached_tokens)

            logger.info(
                "\U0001f50d [Token Baseline] model=%s | "
                "prompt_tokens=%d completion_tokens=%d total_tokens=%d | "
                "prompt_chars=%d (est chars/token=%.1f) | "
                "chars_per_token_config=%.1f",
                self.model,
                prompt_tokens,
                completion_tokens,
                total_tokens,
                prompt_chars,
                (prompt_chars / prompt_tokens) if prompt_tokens else 0.0,
                self.chars_per_token,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not extract token usage: %s", exc)


class MockLLMProvider:
    """Mocks structured JSON generation for unit tests.

    Mirrors the ``UniversalLLMProvider`` introspection surface (``model`` and
    ``chars_per_token``) so that consumers which interrogate the provider do not
    need to distinguish real from mock providers.
    """

    def __init__(
        self,
        mock_responses: List[str],
        model: str = "mock",
        chars_per_token: float = 3.5,
    ) -> None:
        self.mock_responses = mock_responses
        self.index = 0
        self.model = model
        self.chars_per_token: float = float(chars_per_token)

    def generate(self, context: List[Dict[str, str]], require_json: bool = True) -> str:
        if self.index < len(self.mock_responses):
            response = self.mock_responses[self.index]
            self.index += 1
            return response
        return '{"reasoning": "No more instructions.", "tool": "finish_task", "tool_args": {}}'
