"""Web-search rotation as a v1.0.7 provider plugin (retires carried patch 08).

Ported from patch 08's tests/tools/test_okengine_web_rotation.py. Runs against the real
v1.0.7 dispatcher (tools.web_tools), registry (agent.web_search_registry) and plugin discovery.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import tools.web_tools as web
from agent.web_search_provider import WebSearchProvider


SOURCE = Path.cwd()
STAGED = Path(__file__).resolve().parents[1] / "plugins/web/rotate"
for _name in ("__init__.py", "provider.py", "plugin.yaml"):
    assert (SOURCE / "plugins/web/rotate" / _name).read_bytes() == (STAGED / _name).read_bytes(), \
        f"target checkout rotate plugin {_name} differs from staged source"

from plugins.web.rotate import provider as rotate  # noqa: E402  (after the staged-source check)


class _FixtureProvider(WebSearchProvider):
    def __init__(self, name, *, extract=False, available=True, fail=None):
        self._name = name
        self._extract = extract
        self._available = available
        self._fail = fail
        self.extracted = []

    @property
    def name(self):
        return self._name

    def is_available(self):
        return self._available

    def supports_extract(self):
        return self._extract

    def search(self, query, limit=5):
        if self._fail is not None:
            raise self._fail
        return {"success": True, "data": {"web": [
            {"title": self.name, "url": "https://example.test/fixture", "description": query,
             "position": 1}]}}

    def extract(self, urls, **_kwargs):
        self.extracted.append(list(urls))
        return [{"url": url, "title": self.name, "content": "body", "raw_content": "body",
                 "metadata": {"sourceURL": url}} for url in urls]


def _configured(monkeypatch, config=None, extra=()):
    """Patch 08's fixture cohort behind the dispatcher's own availability and registry helpers."""
    providers = {
        "tavily": _FixtureProvider("tavily"),
        "exa": _FixtureProvider("exa", extract=True),
        "serper": _FixtureProvider("serper"),
        "xai": _FixtureProvider("xai"),
    }
    for item in extra:
        providers[item.name] = item
    selected = rotate.RotatingWebSearchProvider()
    providers["rotate"] = selected
    monkeypatch.setattr(web, "_load_web_config", lambda: dict({"backend": "rotate"} if config is None else config))
    monkeypatch.setattr(web, "_registered_web_provider", lambda name: providers.get(name))
    monkeypatch.setattr(web, "_list_registered_web_providers",
                        lambda: sorted(providers.values(), key=lambda p: p.name))
    monkeypatch.setattr(web, "_is_backend_available",
                        lambda name: name in providers and providers[name].is_available())
    return selected, providers


def _names(ring):
    return [p.name for p in ring]


def test_rotate_selects_each_available_search_provider_then_wraps(monkeypatch):
    selected, _providers = _configured(monkeypatch)
    assert [selected.next_search_provider().name for _ in range(6)] == [
        "tavily", "exa", "serper", "tavily", "exa", "serper"]


def test_search_delegates_to_the_rotated_backend_envelope(monkeypatch):
    selected, _providers = _configured(monkeypatch)
    titles = [selected.search(f"q{i}")["data"]["web"][0]["title"] for i in range(3)]
    assert titles == ["tavily", "exa", "serper"]


def test_cohort_order_excludes_paid_xai_and_the_rotate_provider_itself(monkeypatch):
    selected, _providers = _configured(monkeypatch)
    assert _names(selected.candidates("search")) == ["tavily", "exa", "serper"]


def test_unavailable_backend_leaves_the_ring(monkeypatch):
    selected, providers = _configured(monkeypatch)
    providers["exa"]._available = False
    assert [selected.next_search_provider().name for _ in range(4)] == ["tavily", "serper"] * 2


def test_shared_rotate_keeps_extract_on_a_capable_provider(monkeypatch):
    selected, providers = _configured(monkeypatch)
    for _ in range(4):
        results = asyncio.run(selected.extract(["https://example.test/a"], format="markdown"))
        assert results[0]["title"] == "exa"
    assert providers["exa"].extracted == [["https://example.test/a"]] * 4


def test_shared_rotate_routes_web_extract_through_the_real_resolver(monkeypatch):
    """v1.0.7's _resolve_extract_provider must accept the rotate provider, not call it search-only."""
    from tools.web_tools_extract import _resolve_extract_provider

    selected, _providers = _configured(monkeypatch)
    monkeypatch.setattr("agent.web_search_registry.get_provider",
                        lambda name: selected if name == "rotate" else None)
    assert web._get_extract_backend() == "rotate"
    provider, error = _resolve_extract_provider("rotate")
    assert error is None and provider is selected


@pytest.mark.parametrize(
    ("specific_key", "selected_name", "resolve"),
    [
        ("search_backend", "tavily", web._get_search_backend),
        ("extract_backend", "firecrawl", web._get_extract_backend),
    ],
)
def test_explicit_capability_selection_overrides_shared_rotation(
    monkeypatch, specific_key, selected_name, resolve
):
    _configured(monkeypatch, {"backend": "rotate", specific_key: selected_name})
    assert [resolve() for _ in range(3)] == [selected_name] * 3


def test_concurrent_rotation_is_balanced_and_excludes_paid_xai(monkeypatch):
    selected, _providers = _configured(monkeypatch)
    with ThreadPoolExecutor(max_workers=12) as pool:
        chosen = list(pool.map(lambda _i: selected.next_search_provider().name, range(60)))
    assert Counter(chosen) == Counter({"tavily": 20, "exa": 20, "serper": 20})


def test_empty_rotation_is_a_typed_failure_without_selecting_a_backend(monkeypatch):
    selected, providers = _configured(monkeypatch)
    for item in providers.values():
        if item is not selected:
            item._available = False
    assert selected.next_search_provider() is None
    assert selected.is_available() is False
    result = selected.search("query")
    assert result["success"] is False and "no available search backend" in result["error"]
    extracted = asyncio.run(selected.extract(["https://example.test/a"]))
    assert extracted[0]["error"].startswith("web backend 'rotate' has no available extract-capable")


def test_raising_backend_is_a_failure_envelope(monkeypatch):
    broken = _FixtureProvider("tavily", fail=RuntimeError("vendor down"))
    selected, _providers = _configured(monkeypatch, extra=(broken,))
    result = selected.search("query")
    assert result == {"success": False, "error": "tavily search failed: vendor down"}


def test_rotation_is_opt_in_and_never_wins_autodetect(monkeypatch):
    selected, _providers = _configured(monkeypatch, {})
    assert selected.is_available() is False, "unselected rotation must not report available"
    monkeypatch.setattr(web, "_has_env", lambda _name: False)
    monkeypatch.setattr(web, "_is_tool_gateway_ready", lambda: False)
    monkeypatch.setattr(web, "_ddgs_package_importable", lambda: False)
    monkeypatch.setattr(web, "_probe", lambda provider, method, context="": bool(getattr(provider, method)()))
    # Every built-in rung is empty, so autodetect walks plugin providers in name order;
    # "rotate" sorts before "serper" and must still be skipped.
    assert web._autodetect_backend() == "serper"
    _configured(monkeypatch, {"search_backend": "rotate"})
    assert rotate.RotatingWebSearchProvider().is_available() is True


def test_search_dispatch_rotates_real_registered_provider_envelopes(monkeypatch, tmp_path):
    """End to end: real plugin discovery registers rotate; web_search_tool alternates backends."""
    import agent.web_search_registry as registry
    from hermes_cli.plugins import _ensure_plugins_discovered

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    _ensure_plugins_discovered()
    discovered = registry.get_provider("rotate")
    assert isinstance(discovered, rotate.RotatingWebSearchProvider), "rotate plugin did not auto-load"
    monkeypatch.setattr(web, "_load_web_config", lambda: {"backend": "rotate"})
    monkeypatch.setattr(web, "_ensure_web_plugins_loaded", lambda: None)
    monkeypatch.setattr(web, "_is_backend_available",
                        lambda name: name in {"fixture-tavily", "fixture-serper"})
    providers = [_FixtureProvider("fixture-tavily"), _FixtureProvider("fixture-serper")]
    prior = {p.name: registry.snapshot_registration(p.name) for p in providers}
    for item in providers:
        registry.register_provider(item)
    try:
        actual = [json.loads(web.web_search_tool(f"rotate-dispatch-query-{i}")) for i in range(4)]
        titles = [row["data"]["web"][0]["title"] for row in actual]
        assert Counter(titles) == Counter({"fixture-tavily": 2, "fixture-serper": 2})
        assert titles[0] != titles[1] and titles[0] == titles[2] and titles[1] == titles[3]
        assert all(row["success"] and row["data"]["web"][0]["position"] == 1 for row in actual)
    finally:
        for item in providers:
            registry.restore_registration(item.name, item, prior[item.name])


def test_accepted_limit_identical_query_is_served_by_the_memo_without_advancing(monkeypatch, tmp_path):
    """Hermes memoizes on the provider name ("rotate"): a repeat query does not reach a backend."""
    import agent.web_search_registry as registry

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    selected = rotate.RotatingWebSearchProvider()
    providers = [_FixtureProvider("fixture-a"), _FixtureProvider("fixture-b")]
    monkeypatch.setattr(web, "_load_web_config", lambda: {"backend": "rotate"})
    monkeypatch.setattr(web, "_ensure_web_plugins_loaded", lambda: None)
    monkeypatch.setattr(web, "_is_backend_available", lambda name: name in {"fixture-a", "fixture-b"})
    everyone = [selected, *providers]
    prior = {p.name: registry.snapshot_registration(p.name) for p in everyone}
    for item in everyone:
        registry.register_provider(item)
    try:
        first = json.loads(web.web_search_tool("rotate-memo-identical-query"))
        second = json.loads(web.web_search_tool("rotate-memo-identical-query"))
        assert first["data"]["web"][0]["title"] == second["data"]["web"][0]["title"]
        assert selected._cursor == 0, "the memo hit must not advance the ring"
    finally:
        for item in everyone:
            registry.restore_registration(item.name, item, prior[item.name])


class _AsyncExtractProvider(_FixtureProvider):
    async def extract(self, urls, **kwargs):
        self.extracted.append((list(urls), kwargs))
        return [{"url": url, "title": "async-" + self.name, "content": "body"} for url in urls]


def test_an_async_extract_backend_is_awaited_directly_with_its_arguments(monkeypatch):
    exa = _AsyncExtractProvider("exa", extract=True)
    selected, _providers = _configured(monkeypatch, extra=(exa,))
    results = asyncio.run(selected.extract(["https://example.test/a"], format="markdown"))
    assert results == [{"url": "https://example.test/a", "title": "async-exa", "content": "body"}]
    assert exa.extracted == [(["https://example.test/a"], {"format": "markdown"})]


def test_rotate_names_itself_and_asks_for_no_credentials_of_its_own():
    """Setup shows rotate as a keyless mode: its backends carry the keys."""
    selected = rotate.RotatingWebSearchProvider()
    assert selected.name == "rotate"
    assert "round-robin" in selected.display_name.lower()
    schema = selected.get_setup_schema()
    assert schema["name"] == "Rotate" and schema["env_vars"] == []
