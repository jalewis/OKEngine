"""v1.0.7 custom profile with OKEngine's endpoint-scoped local policy.

The provider name covers Ollama, llama.cpp, vLLM, and hosted OpenAI-compatible
routes. Ollama-native body fields must never be sent merely because the route
uses provider="custom".

OKEngine delta over the bundled v1.0.7 profile (everything else is upstream's):
- local endpoints get the OKEngine sampling temperature (``OKENGINE_LOCAL_TEMPERATURE``);
- ``options.num_ctx`` and ``think`` go only to an identifiable Ollama endpoint
  (upstream sends ``options.num_ctx`` to any endpoint once ``model.ollama_num_ctx``
  is configured, which reaches llama.cpp);
- an identified Ollama endpoint defaults to thinking off;
- no profile-level ``medium`` default for an unset ``agent.reasoning_effort``: the
  endpoint owns its reasoning default, as on v0.21.3;
- malformed reasoning values fail closed to "no reasoning field" instead of raising.
"""

import math
import os
from typing import Any
from urllib.parse import urlparse

from agent.reasoning_effort import OPENAI_COMPAT_WIRE_EFFORTS, clamp_effort
from providers import register_provider
from providers.base import ProviderProfile
from utils import base_url_host_matches


_DEFAULT_LOCAL_TEMPERATURE = 0.2


def _local_temperature() -> float | None:
    """None restores the model/caller default; invalid finite values use 0.2."""
    raw = (os.getenv("OKENGINE_LOCAL_TEMPERATURE", "0.2") or "").strip()
    if not raw or raw.lower() in {"default", "caller", "none"}:
        return None
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_LOCAL_TEMPERATURE
    if not math.isfinite(value):
        return _DEFAULT_LOCAL_TEMPERATURE
    return max(0.0, min(value, 2.0))


def _looks_like_ollama_endpoint(base_url: str | None) -> bool:
    """True only for explicit Ollama signatures (port 11434 or an ``ollama`` host label).
    ``think`` is Ollama-native; strict hosts (Mistral, Groq) 422 on it, and
    arbitrary localhost may be llama.cpp / vLLM / LM Studio."""
    raw = (base_url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw if "://" in raw else f"//{raw}")
    try:  # urlparse raises ValueError on malformed ports ("host:99999"); treat as not-Ollama.
        if parsed.port == 11434:
            return True
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return bool(host) and (host == "ollama.com" or host.endswith(".ollama.com") or "ollama" in host.split("."))


def _always_thinks(model: str | None) -> bool:
    """Models that reject ``reasoning_effort: "none"`` (MiniMax-M4 / M3.1-Flash via any OpenAI-compatible host)."""
    return str(model or "").strip().lower().rsplit("/", 1)[-1] in {"minimax-m4", "minimax-m3.1-flash"}


class CustomProfile(ProviderProfile):
    """Local sampling and Ollama-only body fields on their actual endpoint."""

    def supported_reasoning_efforts(self, model: str | None) -> tuple[str, ...]:
        """The OpenAI-compat wire set, mirroring this profile's own chat-completions clamp (upstream #114249)."""
        return OPENAI_COMPAT_WIRE_EFFORTS

    def default_reasoning_config(self, model: str | None = None) -> dict | None:
        """No profile default. Upstream answers ``medium`` here, which would send
        ``reasoning_effort: medium`` to every local endpoint whose operator left the effort unset,
        and turn thinking on for a thinking-capable Ollama model. OKEngine's local policy is
        thinking off on Ollama and the endpoint's own default elsewhere."""
        return None

    def build_api_kwargs_extras(
        self, *, reasoning_config: dict | None = None, ollama_num_ctx: int | None = None, **ctx: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        extra_body: dict[str, Any] = {}
        top_level: dict[str, Any] = {}
        base_url = ctx.get("base_url")
        base_url = base_url if isinstance(base_url, str) else ""
        ollama = _looks_like_ollama_endpoint(base_url)
        # Lazy import avoids a provider/model-metadata initialization cycle.
        from agent.model_metadata import is_local_endpoint
        if is_local_endpoint(base_url):
            temperature = _local_temperature()
            if temperature is not None:
                top_level["temperature"] = temperature
        if ollama and isinstance(ollama_num_ctx, int) and not isinstance(ollama_num_ctx, bool) and ollama_num_ctx > 0:
            extra_body["options"] = {"num_ctx": ollama_num_ctx}
        # disabled -> top-level reasoning_effort="none" (Ollama's /v1 ignores
        # extra_body.think) plus think=False only on Ollama URLs; enabled+effort ->
        # top-level reasoning_effort clamped to the OpenAI-compat wire (GLM/ARK,
        # vLLM and SGLang all top out at "max"; "ultra" verbatim 400s); enabled
        # without effort -> omit so the server default applies, except on Ollama,
        # where OKEngine's default is no thinking. Never emit think=True (Ollama-only flag).
        if isinstance(reasoning_config, dict):
            raw_effort = reasoning_config.get("effort")
            effort = raw_effort.strip().lower() if isinstance(raw_effort, str) else ""
            if effort == "none" or reasoning_config.get("enabled", True) is False:
                # See #14820. MiniMax-M4 / M3.1-Flash always think and 400 on "none", so they get the lowest level.
                top_level["reasoning_effort"] = "low" if _always_thinks(ctx.get("model")) else "none"
                if ollama:
                    extra_body["think"] = False
            elif effort and base_url_host_matches(base_url, "api.groq.com"):
                # Groq's OpenAI-compatible wire accepts top-level reasoning_effort only as
                # "none" / "default"; any graded level ("medium", "high") 400s (#75089).
                top_level["reasoning_effort"] = "default"
            elif effort:
                top_level["reasoning_effort"] = clamp_effort(effort, OPENAI_COMPAT_WIRE_EFFORTS)
            elif ollama:
                # OKEngine's local Ollama default: no unrequested thinking.
                # A real effort above intentionally leaves it enabled.
                top_level["reasoning_effort"] = "none"
                extra_body["think"] = False
        elif ollama:
            top_level["reasoning_effort"] = "none"
            extra_body["think"] = False
        return extra_body, top_level

    def fetch_models(
        self, *, api_key: str | None = None, base_url: str | None = None, timeout: float = 8.0
    ) -> list[str] | None:
        """base_url is user-configured; fetch only if set."""
        if not (base_url or self.base_url):
            return None
        return super().fetch_models(api_key=api_key, base_url=base_url, timeout=timeout)


custom = CustomProfile(
    name="custom", aliases=("ollama", "local", "vllm", "llamacpp", "llama.cpp", "llama-cpp"),
    env_vars=(),  # No fixed key — custom endpoint
    base_url="",  # User-configured
    # An arbitrary client ceiling can exceed a local server's actual output limit.
    # The endpoint owns its generation default.
    relay_aware_catalog=True,  # _custom_catalog lists the configured endpoint itself
)

register_provider(custom)
