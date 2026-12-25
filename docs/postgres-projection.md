# PostgreSQL structured-query projection

OKEngine compiles a large Markdown vault into a standard PostgreSQL read model. It provides
structured analysis repeatedly walks and parses the corpus, or when a result must prove complete
coverage. Markdown remains canonical and all normal write paths are unchanged.

## Enable it

`deploy.sh` enables the projection by default and generates distinct random writer/reader secrets
in the deployment `.env`. Existing deployments receive an engine-managed Compose overlay under
the ignored `.hermes-data/` runtime tree; new deployments contain the services directly. To set
credentials manually:

```dotenv
OKENGINE_PROJECTION_WRITER_PASSWORD=replace-with-a-long-random-value
OKENGINE_PROJECTION_READER_PASSWORD=replace-with-a-different-long-random-value
OKENGINE_PROJECTION_READER_DSN=postgresql://okengine_reader:URL_ENCODED_READER_PASSWORD@postgres:5432/okengine
```

Then deploy normally; PostgreSQL and the projector start with the rest of the stack:

```bash
bash /path/to/okengine/scripts/deploy.sh
docker compose logs -f okengine-projection
```

The projector validates UTF-8 database initialization, applies the idempotent DDL, creates or
rotates the SELECT-only `okengine_reader` role, and reconciles the entire vault at startup.
After each successful reconciliation and sampled digest check, the next scan is due in
`OKENGINE_PROJECTION_INTERVAL_SECONDS` (default 3600). In between, the service polls the
corpus epoch and applies journal changes without postponing that scan. Tune its interval, maximum query age, and deletion guards with the corresponding
`OKENGINE_PROJECTION_*` environment variables documented in the Compose template.

An epoch writes only what differs (okengine#1119). A page row that a scan carried forward
unchanged is skipped. "Unchanged" means the same path, the same content digest and the same file
mtime, with a stored `indexed_at` no older than that mtime. Freshly parsed rows are always
written. Pages that left the vault are deleted by path. Link rows are resolved against the whole
corpus and then diffed: rows are inserted, updated or deleted as needed, never replaced
wholesale. A scheduled reconcile of an unchanged vault therefore still records a successful
`projection_runs` epoch but rewrites no page or link tuple. One consequence: `pages.epoch` and
`pages.indexed_at` record the epoch and as-of time that last *wrote* the row, not the latest
epoch. The whole epoch stays one transaction, so readers see the previous epoch or the new one,
never a mix.

The percentage and absolute removal limits must both be exceeded before a rebuild is refused. This
allows legitimate deletion in small vaults while stopping an unmounted or misdirected vault from
emptying a mature projection.

## Operate and verify

```bash
# One rebuild
docker compose run --rm okengine-projection --once

# Freshness, count parity, last-run state, and sampled digest parity
docker compose run --rm okengine-projection --health

# Scratch-schema rebuild and deterministic row/link comparison
docker compose run --rm okengine-projection --verify
```

The service logs scheduled `projection_health` results. Keep an independent hourly
`--health` probe to detect a stopped service and schedule `--verify` weekly. Alert on a nonzero exit.

## Query tools

The read MCP exposes `projection_status`, `count_pages`, `find_projected_pages`,
`get_projected_page_meta`, and `find_projected_links`.

Completeness-sensitive calls refuse to answer when no successful epoch exists or the latest epoch
is over age. Successful list responses contain matched and returned counts, truncation, filters,
searched object classes, epoch, and age.

Use qmd `search` for lexical candidate discovery and `get_page` for canonical prose. Use projection
tools for exact filters, joins, counts, and completeness-sensitive analysis. Page queries support
bounded `published_*` and `updated_*` date predicates plus allowlisted `path`, `updated_desc`, and
`published_desc` ordering, so recurring analysis lanes do not need a full vault scan to construct a
recent working set. Agents never receive arbitrary SQL.

## Disaster recovery and backup

The named `projection-data` volume is disposable and intentionally outside the vault backup. To
recover it, stop the projection services, resolve its exact named volume with `docker compose` or
`docker volume ls`, remove only that volume, and restart the services. Never target a broad Docker
or filesystem path. The weekly `--verify` run continuously proves this recovery path.

## Troubleshooting

- **`server_encoding is SQL_ASCII`**: replace only the disposable projection volume and let the
  supplied `POSTGRES_INITDB_ARGS` initialize it as UTF-8.
- **Typed tools say the projection is stale**: inspect projector logs and run `--health`. Stale data
  is withheld deliberately.
- **A rebuild refuses mass deletion**: verify the vault mount and namespace configuration before
  temporarily changing both guards for an intentional removal.
- **Many unresolved links**: inspect resolution distribution first. Exact, ID, alias, slug,
  ambiguous, and unresolved are deliberately distinct facts.

## Writer concurrency and vault ownership

All projection mutations acquire a PostgreSQL transaction-scoped advisory lock before
bootstrap DDL, checkpoint reads, or canonical scanning. Reconciliation and journal refresh
therefore cannot interleave their page UPSERTs, stale-row deletion, and link replacement.
Scratch verification uses the same lock so its live comparison is stable. Ordinary SELECT
consumers do not acquire this lock. Acquisition has a five-minute lock timeout; cancellation
or failure rolls back and releases the lock, and the service reports the failed operation.

The projector runs as the same `HERMES_UID:HERMES_GID` as vault readers and writers and
retains its read-only vault mount. Deploy generates an owner overlay for existing native
and compatibility Compose snapshots; operator overlays remain visible. An unreadable page
or directory makes reconciliation, journal refresh, and health fail before deletion or a
successful epoch. Missing journal paths are deletion evidence only after an explicit stat
confirms absence; other filesystem errors remain recorded as unknown population.
Typed consumers also reject legacy successful epochs whose recorded scan had unreadable
paths. Fix ownership/readability and perform a complete reconciliation before certifying
population completeness.

`deploy.sh` records its verified host engine checkout as `ENGINE_DIR` and its exact revision
as `OKENGINE_SOURCE_SHA` in the deployment's owner-only `.env`, preserving other settings.
This corrects obsolete or absent contexts for later bare Compose builds. `ENGINE_DIR` is a
host build path; it is not a container import root. To inspect a context against an expected
qualified revision, use `python scripts/engine_source_guard.py /path/to/engine --expected-sha
<full-sha>`. The build context must be the canonical checkout root; a subdirectory cannot
inherit its parent's revision. Linked worktrees and canonical path aliases are supported.
A different revision or a missing checkout fails; updating the persisted context
uses the supported deploy procedure after qualification.
