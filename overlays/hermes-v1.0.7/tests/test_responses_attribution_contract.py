"""Responses attribution as a v1.0.7 llm_request middleware plugin (retires carried patch 21).

Ported from patch 21's tests/agent/test_okengine_responses_attribution.py. The identities must
reach the real Responses SDK wire, through the real middleware chain, from the real plugin loader.
The accepted limits (fail-open middleware, summary calls skip middleware) are pinned here so a
change in either direction is visible.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openai import OpenAI

from agent.codex_runtime import run_codex_stream


SOURCE = Path.cwd()
PLUGIN_DIR = SOURCE / "plugins/okengine-responses-attribution"
STAGED = Path(__file__).resolve().parents[1] / "plugins/okengine-responses-attribution"
for _name in ("__init__.py", "plugin.yaml"):
    assert (PLUGIN_DIR / _name).read_bytes() == (STAGED / _name).read_bytes(), \
        f"target checkout attribution plugin {_name} differs from staged source"
_SPEC = importlib.util.spec_from_file_location("okengine_target_responses_attribution", PLUGIN_DIR / "__init__.py")
assert _SPEC is not None and _SPEC.loader is not None
ATTR = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ATTR)


def _agent(session_id="cron_selected_1"):
    return SimpleNamespace(
        session_id=session_id, provider="custom", model="qwen3-coder:30b",
        _interrupt_requested=False, _current_api_request_id="fixture-request",
        _fallback_index=0, is_subagent=False, show_commentary=False,
        interim_assistant_callback=None,
        _touch_activity=lambda _event: None,
        _fire_stream_delta=lambda _text: None,
        _fire_reasoning_delta=lambda _text: None,
        _client_log_context=lambda: "disposable fixture",
        _buffer_diagnostic_status=lambda *_args, **_kwargs: None,
    )


def _sse_response():
    event = {"type": "response.completed", "response": {
        "id": "fixture-r1", "status": "completed", "output": [], "usage": None}}
    payload = "data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=payload.encode("utf-8"))


def _wire_client(record, *, fail_first=False):
    attempts = 0

    def handle(request):
        nonlocal attempts
        attempts += 1
        record.append(request)
        if fail_first and attempts == 1:
            raise httpx.ConnectError("disposable first-attempt disconnect", request=request)
        return _sse_response()

    http_client = httpx.Client(transport=httpx.MockTransport(handle))
    return OpenAI(api_key="disposable-key", base_url="http://127.0.0.1:8845/v1",
                  max_retries=0, http_client=http_client)


def _request(prompt):
    return {"model": "qwen3-coder:30b", "instructions": "You are Hermes.",
            "input": [{"role": "user", "content": prompt}], "store": False}


def _through_middleware(agent, request, api_mode="codex_responses"):
    rewritten = ATTR.responses_attribution(request=request, api_mode=api_mode,
                                           session_id=agent.session_id)
    return request if rewritten is None else rewritten["request"]


@pytest.fixture
def loaded(tmp_path, monkeypatch):
    """Real plugin discovery from the target checkout, enabled the way a deployment enables it."""
    from hermes_cli import plugins
    from hermes_cli.plugins import PluginManager

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("plugins:\n  enabled: [okengine-responses-attribution]\n",
                                      encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    manager = PluginManager()
    manager.discover_and_load()
    monkeypatch.setattr(plugins, "get_plugin_manager", lambda: manager)
    monkeypatch.setattr(plugins, "_delivery_manager", lambda: manager, raising=False)
    return manager


def test_client_and_conversation_identity_reach_real_sdk_wire(monkeypatch):
    monkeypatch.setenv("OKENGINE_PACK", "okpack-domain-example")
    monkeypatch.setenv("OKENGINE_LLM_COMPONENT", "cron-plus")
    wire = []
    client = _wire_client(wire)
    agent = _agent()
    try:
        result = run_codex_stream(agent, _through_middleware(agent, _request("fixture prompt")), client=client)
    finally:
        client.close()
    assert result.status == "completed"
    assert len(wire) == 1
    request = wire[0]
    assert request.url.path == "/v1/responses"
    assert request.headers["X-Client-Id"] == "okengine/okpack-domain-example/cron-plus"
    assert request.headers["X-Conversation-Id"] == "cron_selected_1"
    assert "X-Oneshot" not in request.headers


def test_physical_connect_retry_keeps_identity_on_both_attempts(monkeypatch):
    monkeypatch.setenv("OKENGINE_PACK", "okpack-domain-example")
    monkeypatch.delenv("OKENGINE_LLM_COMPONENT", raising=False)
    wire = []
    client = _wire_client(wire, fail_first=True)
    agent = _agent("cron_retry_1")
    try:
        result = run_codex_stream(agent, _through_middleware(agent, _request("fixture prompt")), client=client)
    finally:
        client.close()
    assert result.status == "completed"
    assert len(wire) == 2, "the pre-stream connect retry must make exactly two physical attempts"
    assert [r.headers["X-Client-Id"] for r in wire] == ["okengine/okpack-domain-example"] * 2
    assert [r.headers["X-Conversation-Id"] for r in wire] == ["cron_retry_1"] * 2


def test_second_main_loop_request_keeps_stable_conversation_identity(monkeypatch):
    monkeypatch.setenv("OKENGINE_PACK", "okpack-domain-example")
    wire = []
    client = _wire_client(wire)
    agent = _agent("cron_two_requests_1")
    try:
        run_codex_stream(agent, _through_middleware(agent, _request("fixture first")), client=client)
        run_codex_stream(agent, _through_middleware(agent, _request("fixture second")), client=client)
    finally:
        client.close()
    assert len(wire) == 2
    assert {r.headers["X-Conversation-Id"] for r in wire} == {"cron_two_requests_1"}


def test_explicit_case_variant_caller_headers_keep_precedence(monkeypatch):
    monkeypatch.setenv("OKENGINE_PACK", "ignored-pack")
    request = {"extra_headers": {
        "x-client-id": "caller/client", "X-CONVERSATION-ID": "caller-conversation",
        "X-Other": "preserved"}}
    attributed = ATTR.attributed_request(request, "cron_selected_1")
    assert attributed["extra_headers"] == request["extra_headers"]
    assert request["extra_headers"] == {
        "x-client-id": "caller/client", "X-CONVERSATION-ID": "caller-conversation",
        "X-Other": "preserved"}, "the caller's mapping must remain untouched"


def test_missing_session_uses_oneshot_without_inventing_conversation(monkeypatch):
    monkeypatch.delenv("OKENGINE_PACK", raising=False)
    attributed = ATTR.attributed_request({}, None)
    assert attributed["extra_headers"] == {"X-Client-Id": "okengine/unknown", "X-Oneshot": "1"}
    explicit = ATTR.attributed_request({"extra_headers": {"X-Conversation-Id": "caller-id"}}, None)
    assert "X-Oneshot" not in explicit["extra_headers"]
    oneshot = ATTR.attributed_request({"extra_headers": {"x-oneshot": "1"}}, "")
    assert oneshot["extra_headers"] == {"x-oneshot": "1", "X-Client-Id": "okengine/unknown"}


def test_long_or_control_identity_is_bounded_stable_and_header_safe(monkeypatch):
    monkeypatch.setenv("OKENGINE_PACK", "long-" + "x" * 140)
    long_session = "cron_" + "a" * 140
    first = ATTR.attributed_request({}, long_session)["extra_headers"]
    second = ATTR.attributed_request({}, long_session)["extra_headers"]
    assert first == second
    assert len(first["X-Client-Id"]) <= 96
    assert len(first["X-Conversation-Id"]) <= 96
    assert ATTR.bounded_token("bad\r\nheader")[:7] == "sha256:"
    assert "\n" not in ATTR.bounded_token("bad\r\nheader")
    monkeypatch.setenv("OKENGINE_PACK", "bad pack")
    monkeypatch.setenv("OKENGINE_LLM_COMPONENT", "bad\ncomponent")
    assert ATTR.client_id() == "okengine/unknown"


def test_malformed_extra_headers_raise_inside_the_callback():
    with pytest.raises(ValueError, match="extra_headers must be a mapping"):
        ATTR.attributed_request({"extra_headers": "not a mapping"}, "cron_selected_1")


@pytest.mark.parametrize("api_mode", ["chat_completions", "anthropic_messages", None])
def test_non_responses_wires_are_left_alone(api_mode):
    assert ATTR.responses_attribution(request={"model": "m"}, api_mode=api_mode, session_id="s") is None
    assert ATTR.responses_attribution(request=None, api_mode="codex_responses", session_id="s") is None


def test_real_loader_registers_middleware_and_chain_attributes_responses(loaded, monkeypatch):
    from hermes_cli.middleware import apply_llm_request_middleware

    monkeypatch.setenv("OKENGINE_PACK", "okpack-domain-example")
    monkeypatch.delenv("OKENGINE_LLM_COMPONENT", raising=False)
    assert loaded._plugins["okengine-responses-attribution"].enabled is True
    result = apply_llm_request_middleware(_request("fixture"), api_mode="codex_responses",
                                          session_id="chain-session")
    assert result.payload["extra_headers"] == {
        "X-Client-Id": "okengine/okpack-domain-example", "X-Conversation-Id": "chain-session"}
    assert result.trace == [{"source": "okengine-responses-attribution", "reason": "attribution headers"}]
    untouched = apply_llm_request_middleware(_request("fixture"), api_mode="chat_completions",
                                             session_id="chain-session")
    assert "extra_headers" not in untouched.payload


def test_plugin_is_inert_until_enabled(tmp_path, monkeypatch):
    from hermes_cli.plugins import PluginManager

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    manager = PluginManager()
    manager.discover_and_load()
    loaded = manager._plugins.get("okengine-responses-attribution")
    assert loaded is not None and loaded.enabled is False
    assert not manager.has_middleware("llm_request")


def test_accepted_limit_middleware_failure_is_fail_open(loaded, caplog):
    """Patch 21 refused a malformed extra_headers before any request; Hermes middleware sends it."""
    from hermes_cli.middleware import apply_llm_request_middleware

    request = {**_request("fixture"), "extra_headers": "not a mapping"}
    result = apply_llm_request_middleware(request, api_mode="codex_responses", session_id="s")
    assert result.payload == request, "a failing middleware leaves the request unmodified"
    assert result.trace == []


def _codex_agent(monkeypatch):
    from tests.agent import test_run_agent_codex_responses as helpers

    monkeypatch.setattr("agent.retry_utils.jittered_backoff", lambda *a, **k: 0.0)
    agent = helpers._build_agent(monkeypatch)
    agent._disable_streaming = True
    return agent, helpers


def test_end_to_end_main_loop_request_carries_identity(loaded, monkeypatch):
    monkeypatch.setenv("OKENGINE_PACK", "okpack-domain-example")
    monkeypatch.delenv("OKENGINE_LLM_COMPONENT", raising=False)
    agent, helpers = _codex_agent(monkeypatch)
    assert agent.api_mode == "codex_responses"
    captured = []

    def _capture(api_kwargs):
        captured.append(api_kwargs)
        return helpers._codex_message_response("OK")

    monkeypatch.setattr(agent, "_interruptible_api_call", _capture)
    result = agent.run_conversation("Say OK")
    assert result["completed"] is True
    headers = captured[0]["extra_headers"]
    assert headers["X-Client-Id"] == "okengine/okpack-domain-example"
    assert headers["X-Conversation-Id"] == ATTR.bounded_token(agent.session_id)


def test_accepted_limit_iteration_summary_skips_middleware(loaded, monkeypatch):
    """The summary path builds and sends its own request: no conversation id, by upstream design."""
    from agent.chat_completion_helpers import _codex_summary_attempt

    agent, helpers = _codex_agent(monkeypatch)
    captured = []

    def _capture(api_kwargs):
        captured.append(api_kwargs)
        return helpers._codex_message_response("summary")

    monkeypatch.setattr(agent, "_interruptible_api_call", _capture)
    assert _codex_summary_attempt(agent, [{"role": "user", "content": "x"}], "summary-request")(0) == "summary"
    assert "X-Conversation-Id" not in (captured[0].get("extra_headers") or {})


def test_static_client_id_from_config_is_client_level_on_plain_custom_route(tmp_path, monkeypatch):
    """``model.default_headers`` reaches the client of a plain ``provider: custom`` agent, so the
    requests that skip middleware still carry the deployment's client id."""
    import run_agent
    from tests.agent import test_run_agent_codex_responses as helpers

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "model:\n  default_headers:\n    X-Client-Id: okengine/okpack-domain-example\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    helpers._patch_agent_bootstrap(monkeypatch)
    agent = run_agent.AIAgent(model="qwen3-coder:30b", provider="custom", base_url="http://127.0.0.1:8845/v1",
                              api_key="disposable-key", quiet_mode=True, max_iterations=2,
                              skip_context_files=True, skip_memory=True)
    assert agent._client_kwargs["default_headers"]["X-Client-Id"] == "okengine/okpack-domain-example"
    wire = []
    client = OpenAI(api_key="disposable-key", base_url="http://127.0.0.1:8845/v1", max_retries=0,
                    default_headers=agent._client_kwargs["default_headers"],
                    http_client=httpx.Client(transport=httpx.MockTransport(
                        lambda request: wire.append(request) or _sse_response())))
    try:
        run_codex_stream(_agent(), _request("summary without middleware"), client=client)
    finally:
        client.close()
    assert wire[0].headers["X-Client-Id"] == "okengine/okpack-domain-example"


_SAFE_WORKER_PROBE = r"""
import json, sys
from agent.safe_worker_policy import _bind_safe_worker_policy, _bind_worker_config
config = {"plugins": {"enabled": ["okengine-responses-attribution"]}}
if sys.argv[1] == "safe":
    _bind_safe_worker_policy(safe_mode=True, ignore_user_config=False, config=config)
else:
    _bind_worker_config(config)
from hermes_cli.plugins import discover_plugins, has_middleware
from hermes_cli.middleware import apply_llm_request_middleware
discover_plugins(force=True)
request = {"model": "fixture", "input": []}
result = apply_llm_request_middleware(request, api_mode="codex_responses", session_id="s")
print(json.dumps({"has": has_middleware("llm_request"), "headers": result.payload.get("extra_headers")}))
"""


@pytest.mark.parametrize(("mode", "expected"), [
    ("ordinary", {"has": True, "headers": {"X-Client-Id": "okengine/unknown", "X-Conversation-Id": "s"}}),
    ("safe", {"has": False, "headers": None}),
])
def test_accepted_limit_safe_worker_runs_no_middleware(tmp_path, mode, expected):
    """A safe (troubleshooting) worker never discovers plugins, so it sends no attribution; an
    ordinary managed worker bound to the same config does."""
    import json
    import os
    import subprocess
    import sys

    env = dict(os.environ, HERMES_HOME=str(tmp_path / "home"), PYTHONDONTWRITEBYTECODE="1")
    for name in ("OKENGINE_PACK", "OKENGINE_LLM_COMPONENT"):
        env.pop(name, None)
    proc = subprocess.run([sys.executable, "-c", _SAFE_WORKER_PROBE, mode], cwd=os.getcwd(), env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    assert proc.returncode == 0, proc.stderr[-1200:]
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == expected
