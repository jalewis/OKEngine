# Target-only Hermes v1.0.7 plugin overlay set

This directory is **not** used by the current v0.21.3 image. The image builder
selects it only for exact tag `v1.0.7` (peeled commit `364f6582`) and refuses
a missing plugin. The v2026.9.14 overlay set must not be selected for this
target: its plugins are written against v0.21.3 seams. OpenRouter remains
upstream-owned and is verified separately by hash.

Four plugins ship here. Two are ports of the v0.21.3 overlays (`custom`,
`serper`); two are adapters that retire carried core patches through seams
v1.0.7 offers (`web/rotate` retires patch 08, `okengine-responses-attribution`
retires patch 21). Each runs against the real v1.0.7 classes, from a
dependency-complete checkout at the exact target commit with that checkout on
`PYTHONPATH`; missing dependencies are failures, not skips.

## custom (`plugins/model-providers/custom/`)

Rebuilt from v1.0.7's bundled custom profile (always-thinking models, the Groq
`default` effort branch, per-model reasoning-effort overrides, the relay-aware
catalog and per-call model fetch are upstream code kept unchanged). The
OKEngine delta:

- local Chat Completions temperature from `OKENGINE_LOCAL_TEMPERATURE`
  (default 0.2, clamped to 0..2; empty, `default`, `caller` or `none` leaves
  the caller's value), only on local endpoints;
- `options.num_ctx` and `think` only on an identifiable Ollama endpoint.
  Upstream v1.0.7 sends `options.num_ctx` to any endpoint once
  `model.ollama_num_ctx` is set, including llama.cpp;
- thinking off by default on Ollama (`reasoning_effort: none` plus
  `think: false`);
- **deliberate deviation:** `default_reasoning_config()` returns `None`.
  Upstream returns `medium`, which `agent/reasoning_params.unset_reasoning_default`
  would send to every local endpoint whose operator left the effort unset;
- a malformed (non-string) effort is treated as unset instead of raising.

`tests/test_custom_contract.py` keeps the v0.18-era overlay negative fixture
and adds three against the pristine bundled profile (it sends `num_ctx` to
llama.cpp, it defaults to `medium`, it raises on a malformed effort).

## serper (`plugins/web/serper/`)

Ported unchanged in behavior. It uses `plugins.web._common`
(`BaseWebSearchProvider`, `provider_env` with the secret scope, the search
envelopes), as the bundled web plugins do. A credential missing from the
scoped secret store does not fall back to the process environment. Plugin
discovery and dispatch through a `web.search_backend: serper` pin are tested
end to end.

## web-rotate (`plugins/web/rotate/`, retires patch 08)

`web.backend: rotate` (or `web.search_backend: rotate`) selects a web-search
provider that round-robins searches across every *available* search backend:
the bundled ones in a fixed order, then registered plugin backends, never
`xai` and never itself. Extraction goes to the first available
extract-capable backend; an explicit `web.extract_backend` pin still wins. The
provider is opt-in: it is unavailable unless the config names it, so it never
wins autodetect. An empty ring or a raising delegate returns the typed failure
envelope.

Private import: `tools.web_tools` (backend availability and the registered
provider list). The plugin validator reports it as a warning; there is no
public seam for it. `tests/test_plugin_validate_contract.py` pins the reviewed
private-import set so a new one fails.

Accepted limit: `web_search_tool` memoizes results per provider name, so a
repeated identical query is served from the memo and does not advance the
ring, and a keyless rescue may answer a failed search from another backend.

## okengine-responses-attribution (retires patch 21)

Two parts, both opt-in through config:

```yaml
plugins:
  enabled: [okengine-responses-attribution]
model:
  default_headers:
    X-Client-Id: "okengine/${OKENGINE_PACK}"
```

The engine template ships only the `plugins.enabled` half (ensure-runtime adds the plugin to
older configs). It leaves `model.default_headers` out: an unset `OKENGINE_PACK` stays a literal
`${OKENGINE_PACK}` in Hermes' config expansion, and the header only adds the static id to the
summary call below. A deployment that sets `OKENGINE_PACK` may add it.

`model.default_headers` sets the static client id on the client for every
wire. The `llm_request` middleware adds `X-Client-Id`
(`okengine/<pack>[/<component>]`), `X-Conversation-Id` (the bounded session id)
or `X-Oneshot: 1` to Codex Responses requests only; caller-supplied headers win
case-insensitively, and an unsafe or overlong value is replaced by its sha256.

Accepted limits, each asserted by a test:

- **fail-open:** a middleware exception is reported and the request is sent
  unmodified (`agent/turn_api_request.py:174-177`), so attribution is
  best-effort, never a gate;
- **summary call:** `agent/chat_completion_helpers._codex_summary_attempt`
  calls the client directly and skips middleware; only the static
  `default_headers` client id reaches it;
- **safe worker:** `safe_worker_enabled()` disables all middleware.

## Contracts carried from the v2026.9.14 set

- `test_openrouter_native_contract.py`: v1.0.7's OpenRouter profile stays
  native; the build verifier checks the profile and manifest hashes for the
  pin and rejects an unknown pin.
- `test_state_migration_contract.py`: a v0.21.3 state.db (schema 30) migrates
  to v1.0.7 (schema 35), and the old image can reopen it.
- `test_mcp_taskgroup_boundary_contract.py`: `MCPServerTask` now lives in
  `tools/mcp/connection.py`.
- `test_cron_plus_runner_contract.py`: the pinned cron-plus runner on v1.0.7
  no-agent jobs and the scheduler tick. The agent-job case needs patches 26
  and 23 plus a cron-plus pin that calls `run_job(run_in_process=True)`; it is
  a strict xfail until then. cron-plus imports PyYAML, which v1.0.7 core does
  not declare.
- `test_promoted_patch_branches.py`: upstream-native branch contracts,
  re-derived where v1.0.7 reshaped the code. Cases that need another group's
  patch (07, 23, 26) are strict xfails naming the dependency; retired cases
  are listed at the end of the file.
- `test_plugin_validate_contract.py`: each plugin passes
  `hermes plugins validate` and imports only the reviewed private surfaces.

Final qualification must also verify registration and routing from the
immutable image artifact; isolated class tests are not live gateway evidence.
