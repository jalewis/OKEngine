# Deploy surfaces — where each part of the engine runs

How a change reaches a running deployment. `CLAUDE.md` keeps the short rule; this page keeps the
detail.

## Staged (no image rebuild)

Cron scripts and libraries (`scripts/cron/`, `extensions/*/`) are copied into the gateway's mounted
`/opt/data/scripts/` by `scripts/deploy-cron-scripts.sh`. Regenerated cron definitions land through
`scripts/deploy-cron-plus-jobs.sh`. The cron-plus plugin is a pinned external dependency cloned into
`<pack>/.hermes-data/plugins/cron-plus` (= `/opt/data/plugins/cron-plus`) by
`scripts/install-cron-plus.sh`, which `deploy.sh` calls. Since hermes-cron-plus v0.2.0,
`patches/cron-plus/` holds no patches, only the engine's tested mirror of the plugin's policy
modules; `install-cron-plus.sh` refuses a pin whose modules differ from it. A cron-plus change lands
upstream first, then the mirror and `dependencies.cron-plus.pinned_sha` move together.

## Baked (image rebuild, then a roll of the CI-tested images)

- **The MCP servers** (`okengine-mcp/`, including `write_server.py`) and the engine package
  (`src/okengine/`, including `write_services/`).
- **The write-path libraries** `schema_lib.py`, `id_lib.py`, `id_index.py`. `write_server.py` imports
  them from the BAKED `/opt/hermes/scripts/cron/` (its own `parent.parent/scripts/cron`), not from
  `/opt/data/scripts`. A change to one of them is stage-only for the crons but needs an image
  rebuild to reach the enforced write path; `deployment_validate.check_write_path_libs` FAILs on the
  baked-vs-staged drift (see `docs/id-index-runbook.md`). `converge.py` and `scope.py` live only in
  `okengine-mcp/`, imported from the write server's own directory and never staged, so they are
  image-only with no drift to check (deliberately not in `_WRITE_PATH_LIBS`).
- **The read-MCP image** also bakes `kb_search.py` / `tier_lib.py` into `/app/scripts` (it shells out
  to them for search and graph): stage-only for the cron fleet, but a read-MCP rebuild is needed to
  reach the served search — the same baked-vs-staged trap.
- **The carried Hermes patches.** `patches/apply.sh` applies the series for the manifest's Hermes pin
  (`engine-manifest.yaml` `runtime.carried_patches`) to the Hermes clone at image-build time
  (`build-engine-image.sh`), so a carried patch reaches the fleet only through a rebuild and a roll
  (plus `ensure-runtime.sh` to re-stamp).
- **The reader and cockpit images.**

The fleet runs the images CI tested: a release promotes them by digest and each deployment rolls
with `deploy.sh --release-digests` (`docs/release-checklist.md` 3b). Never rebuild on a host.

## Container recreate

`config.yaml` and `.env` are read at container start: force-recreate the gateway; a plain restart
is not enough.
