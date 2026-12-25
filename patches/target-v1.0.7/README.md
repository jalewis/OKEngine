# Hermes v1.0.7 carried patch set

Target: Hermes **v1.0.7** (tag `v1.0.7`, commit `364f6582025d4c9c85690e1030924699f175b02d`). Tracking: okengine#1164. The series supersedes [`../target-v2026.9.14/`](../target-v2026.9.14/) (Hermes v0.21.3) and is validated against it (`base_inventory`): every carried ID 01–25 has a final disposition, and 26 is introduced for this target.

Approach (operator decision, okengine#1164 note 49617): **hybrid**. Carry a patch where Hermes 1.0 offers no enforced seam, and retire to an engine-side adapter (plugin, config, validate rule) where a supported extension point holds the behavior. cron-plus agent jobs run in the runner's own process (`run_job(run_in_process=True)`, C1 option a, note 49612).

## Application

`patches/apply.sh` applies the artifacts **in filename order**, one at a time with `git apply --check --whitespace=error`, and a re-run on a patched tree is a no-op (`done: 0 applied, 19 already-present`). The series is sequential: several artifacts edit the same `cron/scheduler.py` functions, so an artifact is only valid on top of the ones before it. Dependencies the order satisfies: 18 imports 14's write telemetry; 23 extends 13/14's capture block around `_run_agent_with_watchdog`; 12 precedes 23 in `tools/mcp/handlers.py`; 26's opt-in is needed only by tests of 03, 13, 14 and 23 (through `tests/cron/okengine_cron_harness.py`).

Budget: 18 + 1 artifacts (maximum 24), 30 existing upstream files touched (maximum 35; v0.21.3 used 35). Measured with `scripts/audit/patch_inventory.py` against the pinned checkout.

## Carried patches

| ID | Artifact | Purpose | Risk |
|---|---|---|---|
| 01 | `01-file-operations-vault-guard.patch` | Enforce OKF write authorization and reserved/tombstone invariants in native file operations. | high |
| 02 | `02-doubled-write-path.patch` | Reject doubled wiki path segments caused by confused working directories. | low |
| 03 | `03-script-failure-report-only.patch` | Strip every tool from the agent woken to report a failed data-collection script. | medium |
| 07 | `07-api-server-default-runtime.patch` | Select the interactive API model and runtime independently from the gateway (cron/bulk) default. | medium |
| 09 | `09-22-cron-mcp-scope.patch` | Initialize only the MCP servers a cron lane's resolved enabled_toolsets names; never widen an explicit list. | high |
| 10 | `10-read-only-file-toolset.patch` | Expose file reads without a parallel native write path. | medium |
| 11 | `11-http-status-retry-policy.patch` | Apply status-specific total-attempt and fallback behavior for local inference pools (agent.http_status_policy). | high |
| 12 | `12-mcp-resource-uri-guidance.patch` | Clarify MCP resource URI constraints in schemas and errors. | low |
| 13 | `13-cron-completed-tool-handlers.patch` | Publish the number of tool handlers that returned during a cron fire as job['_okengine_executed_tool_calls']. | high |
| 14 | `14-cron-executed-writes.patch` | Publish canonical executed OKEngine write receipts as job['_okengine_executed_writes']. | medium |
| 15 | `15-server-type-auth-cache.patch` | Scope the local server-type verdict cache (memory and disk) to the credential that observed it; do not cache a busy pool's 5xx as undetected. | medium |
| 17 | `17-qwen-coder-responses-api.patch` | Route custom-provider Qwen Coder models through the Responses transport. | high |
| 18 | `18-cron-max-iterations.patch` | Honor a bounded per-job maximum agent iteration count, reserve the last calls of a write-requiring run for its write tools, and never rewrite an existing SOUL.md. | high |
| 19 | `19-cron-receipt-hint.patch` | Require explicit terminal receipts for selected-item jobs. | medium |
| 20 | `20-cron-evidence-scan-context.patch` | Distinguish runtime evidence text from operator prompt overrides. | medium |
| 22 | `09-22-cron-mcp-scope.patch` | Block a cron fire before agent spend when an MCP server the lane names has no live session offering tools. | high |
| 23 | `23-mcp-registry-recovery.patch` | Make an unrecovered loss of an advertised MCP tool, or a terminal okengine-read/okengine-write transport failure, a failed cron run (failed run_job result plus a usage_audit error row). | high |
| 25 | `25-mcp-cron-plus-runner-child.patch` | Keep cron-plus runner processes out of the stdio MCP child-PID delta so MCP connect cleanup cannot kill them. | low |
| 26 | `26-cron-run-in-process.patch` | Let the cron-plus runner execute an agent job's turn in its own process. | medium |

## Retired

| ID | Replaced by | Evidence |
|---|---|---|
| 04 | operator decision | `okengine#1164 note 49617` |
| 05 | test-only native-equivalence evidence | `05-native-delegate-session-retirement-test.patch` |
| 06 | engine-side adapter | `scripts/framework_validate_models.py`, `tests/cron/test_model_profiles.py` |
| 08 | engine-side adapter | `overlays/hermes-v1.0.7/plugins/web/rotate/provider.py`, `overlays/hermes-v1.0.7/plugins/web/rotate/__init__.py`, `overlays/hermes-v1.0.7/plugins/web/rotate/plugin.yaml`, `overlays/hermes-v1.0.7/tests/test_rotate_contract.py`, `overlays/hermes-v1.0.7/tests/test_plugin_validate_contract.py` |
| 16 | operator decision | `okengine#1164 note 49479` |
| 21 | engine-side adapter | `overlays/hermes-v1.0.7/plugins/okengine-responses-attribution/__init__.py`, `overlays/hermes-v1.0.7/plugins/okengine-responses-attribution/plugin.yaml`, `overlays/hermes-v1.0.7/tests/test_responses_attribution_contract.py`, `overlays/hermes-v1.0.7/tests/test_plugin_validate_contract.py` |
| 24 | engine-side adapter | `config/config.yaml.template`, `scripts/cron/deployment_checks.py`, `tests/cron/test_deployment_checks_edges.py` |

Each retirement's reasoning is in the row's `rationale` in [`inventory.json`](inventory.json). Rows whose purpose, retirement criteria or risk changed from the v0.21.3 series declare each change with a reason in `ownership_changes`.

## Engine-side adapters that retirements depend on

- **06** — `framework validate` FAILs a model profile whose `ollama_num_ctx` differs from the global `model.ollama_num_ctx` (only the global value applies on 1.0).
- **08, 21** — `overlays/hermes-v1.0.7/plugins/web/rotate` and `plugins/okengine-responses-attribution` (enabled by the template and ensure-runtime).
- **24** — `tools.tool_search.enabled: "off"` in the template; deployment validation FAILs it on Hermes 1.x, where the tool-search bridge is the only path the old bypass protected.
- **01 follow-up** — `connections` is disabled (template, ensure-runtime, validate FAIL): connector downloads publish files with host-side `os.link` and never pass the file-operations guard.

## Verification and open items

Per-group reports (negative fixtures for every guard, upstream baselines) are in the okengine#1164 notes. Not verified at source level: live MCP/model behavior, a `system` input item on the pool's llama.cpp `/v1/responses` (17), the pool reading `X-Conversation-Id`/`X-Oneshot` (21), and the image build itself. Those are canary checks.
