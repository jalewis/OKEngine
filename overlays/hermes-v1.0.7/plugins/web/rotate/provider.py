"""Opt-in round-robin web search across the available keyed backends (OKEngine #190).

Replaces carried patch 08 (``tools/web_tools.py`` rotation) with a web-search provider
plugin. Selecting it is the same config as before: ``web.backend: rotate`` (shared) or
``web.search_backend: rotate`` (search only). Hermes resolves a pinned backend name to the
registered provider, so this provider is called for every ``web_search`` and delegates each
call to the next AVAILABLE backend in the rotation cohort.

Semantics carried from patch 08:
- the cohort is the legacy keyed order ``tavily, exa, parallel, firecrawl, searxng,
  brave-free, ddgs``, then every other registered plugin provider (for example ``serper``),
  minus paid ``xai`` and this provider itself;
- a backend joins a call's ring only when it is available and supports the capability;
- the cursor advances once per search call, under a lock, so concurrent gateway workers
  share one balanced ring;
- extraction is never rotated: with the shared ``web.backend: rotate`` it goes to the first
  available extract-capable backend, so a search-only provider never receives ``web_extract``.
  An explicit ``web.extract_backend`` (or ``web.search_backend``) pin still wins, because
  Hermes resolves each capability's pin independently.

Differences from the patch, all upstream 1.0 behavior around the provider seam:
- an empty ring returns a typed failure envelope instead of selecting ``firecrawl``;
- Hermes' search memo keys on this provider's name, so an identical query within the memo
  TTL is answered from the memo and does not advance the ring;
- a failed delegated call is eligible for Hermes' one-shot keyless rescue.

The provider reports itself available only when the config selects it, so the
never-configured autodetect walk never lands on it.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
from typing import Any

from agent.web_search_provider import WebSearchProvider

logger = logging.getLogger(__name__)

NAME = "rotate"
# Keyed built-in cohort, in patch 08's order. Built-ins outside it (paid xai, perplexity,
# keenable) do not join; plugin providers outside the built-in set are appended.
ROTATION_ORDER = ("tavily", "exa", "parallel", "firecrawl", "searxng", "brave-free", "ddgs")
EXCLUDED = frozenset({"xai", NAME})
_CONFIG_KEYS = ("backend", "search_backend", "extract_backend")


def _web():
    """``tools.web_tools``: the dispatcher's own availability chokepoint and registry lookups.

    A private core import (``hermes plugins validate`` warns): no published API exposes
    backend availability or the provider registry to plugins."""
    import tools.web_tools as web_tools
    return web_tools


def _search_fail(error: str) -> dict[str, Any]:
    return {"success": False, "error": error}


class RotatingWebSearchProvider(WebSearchProvider):
    """Delegates each search to the next available backend; extraction to the first capable one."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cursor = -1

    @property
    def name(self) -> str:
        return NAME

    @property
    def display_name(self) -> str:
        return "Rotate (round-robin across configured backends)"

    def is_available(self) -> bool:
        """Opt-in only: selected by config and at least one search backend is available."""
        web = _web()
        if not any(web._configured_backend(key) == NAME for key in _CONFIG_KEYS):
            return False
        return bool(self.candidates("search"))

    def supports_search(self) -> bool:
        return True

    def supports_extract(self) -> bool:
        # True so a shared ``web.backend: rotate`` routes extraction here, where it is pinned
        # to the first extract-capable backend instead of failing as "search-only".
        return True

    def candidates(self, capability: str) -> list[WebSearchProvider]:
        """Available providers for *capability* ("search" | "extract"), in rotation order."""
        web = _web()
        names = list(ROTATION_ORDER)
        for provider in web._list_registered_web_providers():
            name = getattr(provider, "name", "")
            if (isinstance(name, str) and name and name not in EXCLUDED
                    and name not in web._LEGACY_WEB_BACKENDS and name not in names):
                names.append(name)
        method = "supports_search" if capability == "search" else "supports_extract"
        ring = []
        for name in names:
            if name in EXCLUDED or not web._is_backend_available(name):
                continue
            provider = web._registered_web_provider(name)
            if provider is not None and provider is not self and web._probe(provider, method):
                ring.append(provider)
        return ring

    def next_search_provider(self) -> WebSearchProvider | None:
        """Advance the shared cursor once and return that backend (None for an empty ring)."""
        ring = self.candidates("search")
        if not ring:
            return None
        with self._lock:
            self._cursor = (self._cursor + 1) % len(ring)
            return ring[self._cursor]

    def search(self, query: str, limit: int = 5) -> dict[str, Any]:
        provider = self.next_search_provider()
        if provider is None:
            return _search_fail(
                "web backend 'rotate' has no available search backend to rotate across; "
                "configure at least one keyed web search provider")
        logger.info("Web search rotation -> %s", provider.name)
        try:
            return provider.search(query, limit)
        except Exception as exc:  # noqa: BLE001 - a raising vendor is a failure envelope
            logger.warning("rotated web search via %s raised: %s", provider.name, exc)
            return _search_fail(f"{provider.display_name} search failed: {exc}")

    async def extract(self, urls: list[str], **kwargs: Any) -> Any:
        ring = self.candidates("extract")
        if not ring:
            error = ("web backend 'rotate' has no available extract-capable backend; "
                     "set web.extract_backend")
            return [{"url": url, "title": "", "content": "", "error": error} for url in urls]
        provider = ring[0]
        logger.info("Web extract (rotation, not rotated) -> %s", provider.name)
        if inspect.iscoroutinefunction(provider.extract):
            return await provider.extract(urls, **kwargs)
        return await asyncio.to_thread(provider.extract, urls, **kwargs)

    def get_setup_schema(self) -> dict[str, Any]:
        return {"name": "Rotate", "badge": "", "tag": "Round-robin across the configured keyed backends.",
                "env_vars": []}
