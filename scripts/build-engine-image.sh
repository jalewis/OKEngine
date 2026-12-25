#!/usr/bin/env bash
# Build the OKEngine gateway image = pinned Hermes + carried patches + engine overlay.
#
# This produces the `hermes-agent` image that a pack's docker-compose runs as its
# `gateway` service. OKEngine is an OVERLAY, not a Hermes fork, so the gateway
# image is assembled here: clone Hermes at the pin -> apply patches/ -> copy the
# engine layer into the tree -> build via Hermes' own Dockerfile (its `COPY . .`;
# in v1.0.7 the final `runtime` stage's `COPY --link --chmod=a+rX,go-w . .` before
# `docker.build_agent`) bakes everything to /opt/hermes, where config.yaml points
# the okengine-write MCP server: /opt/hermes/okengine-mcp/write_server.py. Hermes'
# .dockerignore still applies to the overlay (for example top-level *.md).
# The Dockerfile surgery below branches on the pin's Dockerfile generation.
#
# Usage:
#   bash scripts/build-engine-image.sh              # clone Hermes, build immutable release+sha tag
#   HERMES_SRC=/path/to/hermes bash scripts/build-engine-image.sh   # reuse a checkout (must be at the pin)
#   OKENGINE_IMAGE=myrepo/okengine OKENGINE_TAG=custom bash scripts/build-engine-image.sh
#   SKIP_BUILD=1 bash scripts/build-engine-image.sh # assemble the tree only (no docker build) — for inspection/CI
set -euo pipefail

ENGINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PIN="${PIN:-$(awk -F': *' '/pinned_tag:/{print $2; exit}' "$ENGINE_DIR/engine-manifest.yaml" | tr -d ' ')}"
RELEASE="${RELEASE:-$(awk -F': *' '/^engine_release:/{print $2; exit}' "$ENGINE_DIR/engine-manifest.yaml" | awk '{print $1}')}"
# Fail LOUD rather than silently building against a STALE hardcoded pin or an "unknown" version stamp
# (okengine#193 shift-left, no-silent-omission): a mis-parsed / renamed engine-manifest.yaml must STOP
# the build, not guess a literal that ships a mismatched base — the old hardcoded pin fallback would
# clone a Hermes tag versions behind current. An explicit PIN/RELEASE env still wins (resolved
# above). The pinned_sha verification below is a backstop, but it's opt-out (empty pinned_sha skips it).
[ -n "$PIN" ]     || { echo "ERROR: could not read runtime.pinned_tag from $ENGINE_DIR/engine-manifest.yaml — refusing to build against a guessed pin" >&2; exit 1; }
[ -n "$RELEASE" ] || { echo "ERROR: could not read engine_release from $ENGINE_DIR/engine-manifest.yaml — refusing to bake an 'unknown' version" >&2; exit 1; }
ENG_SHA="$(git -C "$ENGINE_DIR" rev-parse --short HEAD 2>/dev/null || echo unknown)"
# The engine overlay COPYs the WORKING TREE (below), so a dirty tree bakes uncommitted edits. Reflect
# that in the provenance label ("X-dirty") so deploy.sh's staleness gate never trusts a dirty-built
# image as clean-commit-X on a later clean checkout (invariant-audit #9 label poisoning). Mirrors the
# "X-dirty" sha deploy.sh computes, so a dirty build + clean re-deploy at X correctly rebuilds.
[ -n "$(git -C "$ENGINE_DIR" status --porcelain 2>/dev/null)" ] && ENG_SHA="${ENG_SHA}-dirty"
HERMES_REPO="${HERMES_REPO:-https://github.com/NousResearch/hermes-agent.git}"
IMAGE="${OKENGINE_IMAGE:-hermes-agent}"
# Image identity is immutable by default (#627). A release-only tag still aliases every commit
# made between releases, which recreates the same cross-deployment hazard as :latest. Include the
# exact engine revision so two packs on one host can remain pinned to different engine builds.
TAG="${OKENGINE_TAG:-okengine-$RELEASE-$ENG_SHA}"

echo "==> OKEngine gateway image build"
echo "    engine : $ENGINE_DIR"
echo "    Hermes : $HERMES_REPO @ $PIN"
echo "    image  : $IMAGE:$TAG"

# 1. Hermes source at the pin.
CLEAN_WORK=0
if [ -n "${HERMES_SRC:-}" ]; then
  WORK="$HERMES_SRC"
  echo "==> using existing Hermes checkout: $WORK"
  [ -f "$WORK/Dockerfile" ] || { echo "ERROR: $WORK has no Dockerfile — not a Hermes checkout"; exit 1; }
else
  WORK="$(mktemp -d)/hermes"
  CLEAN_WORK=1
  # Clean the temp clone on ANY exit — success, error, OR signal (okengine#139). The
  # old inline rm's only fired on the happy path + one error path, leaking ~160M per
  # failed/interrupted build. Guarded by CLEAN_WORK so a reused HERMES_SRC checkout is
  # never deleted (that branch never sets this trap anyway).
  trap '[ "${CLEAN_WORK:-0}" = 1 ] && rm -rf "$(dirname "$WORK")"' EXIT
  echo "==> cloning Hermes @ $PIN"
  git clone --depth 1 --branch "$PIN" "$HERMES_REPO" "$WORK"
fi

# 1b. Supply-chain integrity: verify the source is at the pinned commit, so a
#     moved/retagged upstream or a stale reused checkout can't slip in. The pin
#     lives in engine-manifest.yaml; clear pinned_sha there only to opt out.
PINNED_SHA="$(awk '/pinned_sha:/{print $2; exit}' "$ENGINE_DIR/engine-manifest.yaml")"
if [ -n "$PINNED_SHA" ]; then
  GOT="$(git -C "$WORK" rev-parse HEAD 2>/dev/null || true)"
  if [ "$GOT" != "$PINNED_SHA" ]; then
    echo "ERROR: Hermes source is at ${GOT:-unknown}, expected pinned commit $PINNED_SHA" >&2
    echo "       (tag $PIN must resolve to $PINNED_SHA — refusing to build a mismatched base)" >&2
    exit 1                                  # the EXIT trap removes the temp clone
  fi
  # HEAD-sha alone is not integrity: a reused HERMES_SRC checkout can sit AT the pinned commit yet
  # carry uncommitted local edits (Docker's `COPY . .` bakes the working tree, not HEAD), so a dirty
  # sibling checkout would ship as a "verified" image. Refuse a dirty tree (invariant-audit B7.4).
  # A fresh clone is clean by construction, so this only ever bites a reused checkout.
  # NB: intentionally NOT `--ignored` — that would flag every normal gitignored artifact (__pycache__,
  # *.pyc) and false-fail routine builds. Residual (B7.4 re-verify, low): a gitignored file in a
  # Hermes-only path OUTSIDE the overlay-clobbered trees can still be COPY'd unless .dockerignore
  # excludes it; ordinary modified/untracked edits — the real risk — are caught here.
  if [ -n "$(git -C "$WORK" status --porcelain 2>/dev/null)" ]; then
    echo "ERROR: Hermes source at $WORK is at the pinned commit but has UNCOMMITTED changes —" >&2
    echo "       building would bake local edits into a supposedly-verified image. Clean the tree" >&2
    echo "       (git -C '$WORK' stash) or unset HERMES_SRC to build from a fresh clone." >&2
    exit 1
  fi
  echo "==> verified Hermes @ $PINNED_SHA (working tree clean)"
else
  echo "WARNING: engine-manifest.yaml has no pinned_sha — skipping commit verification" >&2
fi

# 2. Carried patches (idempotent).
echo "==> applying carried patches"
bash "$ENGINE_DIR/patches/apply.sh" "$WORK"

# Build the engine package once for this gateway revision, bake that exact wheel
# into the immutable image context, and install it after Hermes (inside the
# Dockerfile surgery below). The gateway is therefore a wheel consumer just like
# every engine-owned sidecar without performing a mutable install at container
# startup.
python3 "$ENGINE_DIR/scripts/build_engine_wheel.py" --out "$WORK/.okengine-build"
OKENGINE_WHEEL="$(find "$WORK/.okengine-build" -maxdepth 1 -name 'okengine-*.whl' -print -quit)"
[ -n "$OKENGINE_WHEEL" ] || { echo "ERROR: OKEngine wheel build produced no artifact" >&2; exit 1; }

# --- BEGIN Dockerfile surgery --- extracted verbatim by tests/test_build_engine_image.py, which runs
# it against the pristine Dockerfile of each supported pin; keep the sentinels. Inputs: ENGINE_DIR,
# WORK, PIN, OKENGINE_WHEEL. Every step refuses (exit 1) when the upstream line it rewrites or relies
# on is absent, so a hardening step cannot silently disappear on a Hermes bump.
#
# Hermes ships two Dockerfile generations, and the surgery branches on the pin (rollback builds of
# the previous pin must keep producing the previous image):
#  - legacy (v2026.9.14 = Hermes v0.21.3): uv_source and node_source stages, `uv sync` into
#    /opt/hermes/.venv, then an editable install of the project; uv is on PATH.
#  - pm (v1.0.7): the toolchain comes from pm/lock.json (uv is PM-internal and never on PATH; Node is
#    PM's), `pm.build_env --all-extras --sealed` builds /opt/hermes/.venv on Python 3.14, and
#    `docker.build_agent` binds the source tree with a hermes-agent.pth instead of an editable
#    install. Engine wheels go in through PM's pinned uv (okengine-uv-pip.sh below).
case "$PIN" in
  v2026.*) HERMES_DOCKERFILE_GEN=legacy ;;
  v1.0.7)  HERMES_DOCKERFILE_GEN=pm ;;
  *) echo "ERROR: no verified Dockerfile surgery for Hermes tag $PIN" >&2; exit 1 ;;
esac

if [ "$HERMES_DOCKERFILE_GEN" = legacy ]; then
  # Hermes installs its already-synced project editable with `--no-deps`, but uv
  # still creates an isolated build environment and resolves setuptools from
  # PyPI.  That makes an otherwise self-contained image rebuild depend on live
  # DNS/PyPI.  Reuse the build backend already installed by the preceding
  # dependency-sync layer.  Fail loudly if upstream changes the instruction so
  # this supply-chain hardening cannot silently disappear.
  EDITABLE_INSTALL='uv pip install --no-cache-dir --no-deps -e "."'
  if ! grep -Fq "$EDITABLE_INSTALL" "$WORK/Dockerfile"; then
    echo "ERROR: Hermes Dockerfile editable-install instruction changed; cannot enforce offline build isolation" >&2
    exit 1
  fi
  SETUPTOOLS_WHEEL="$ENGINE_DIR/vendor/python-build/setuptools-82.0.1-py3-none-any.whl"
  SETUPTOOLS_SHA256="a59e362652f08dcd477c78bb6e7bd9d80a7995bc73ce773050228a348ce2e5bb"
  printf '%s  %s\n' "$SETUPTOOLS_SHA256" "$SETUPTOOLS_WHEEL" | sha256sum -c - >/dev/null
  mkdir -p "$WORK/.okengine-build"
  install -m 0644 "$SETUPTOOLS_WHEEL" "$WORK/.okengine-build/"
  sed -i 's@uv pip install --no-cache-dir --no-deps -e "\."@uv pip install --no-cache-dir --no-deps ./.okengine-build/setuptools-82.0.1-py3-none-any.whl \&\& uv pip install --no-cache-dir --no-deps --no-build-isolation -e "."@' "$WORK/Dockerfile"
  printf '\nRUN uv pip install --no-cache-dir --no-deps /opt/hermes/.okengine-build/%s\n' \
    "$(basename "$OKENGINE_WHEEL")" >> "$WORK/Dockerfile"
else
  # No editable install, so no build backend runs and the vendored setuptools has nothing to do:
  # docker.build_agent binds the source with a .pth. Refuse if that changes (an editable install
  # coming back reopens the PyPI build-isolation fetch), or if the venv is no longer the
  # --all-extras build at /opt/hermes/.venv that every RUN below and the PyYAML reasoning assume.
  PM_SOURCE_BINDING='RUN /opt/hermes/.venv/bin/python -m docker.build_agent'
  PM_VENV_BUILD='    --out /opt/hermes/.venv --no-install-project --sealed --all-extras --record-selection'
  [ "$(grep -Fxc "$PM_SOURCE_BINDING" "$WORK/Dockerfile")" = 1 ] \
    || { echo "ERROR: Hermes Dockerfile source-binding step changed; cannot place the engine install after it" >&2; exit 1; }
  if grep -Eq '^[^#]*pip install[^#]*(-e |--editable)' "$WORK/Dockerfile"; then
    echo "ERROR: Hermes Dockerfile has an editable install again; re-evaluate offline build isolation" >&2
    exit 1
  fi
  [ "$(grep -Fxc "$PM_VENV_BUILD" "$WORK/Dockerfile")" = 1 ] \
    || { echo "ERROR: Hermes Dockerfile venv build changed; cannot verify /opt/hermes/.venv and its extras" >&2; exit 1; }
  mkdir -p "$WORK/.okengine-build"
  cat > "$WORK/.okengine-build/okengine-uv-pip.sh" <<'UVPIP'
#!/bin/sh
# Generated by OKEngine's build-engine-image.sh. Installs the given wheel files into the image venv
# with PM's pinned uv (PM-internal: never on PATH), offline, cacheless and without dependencies.
set -eu
cd /opt/hermes
uv="$(python3 -c 'from pm.install import uv_launcher; print(uv_launcher("uv") or "")')"
[ -n "$uv" ] && [ -x "$uv" ] || { echo "okengine: PM's pinned uv is not staged in the image" >&2; exit 1; }
"$uv" pip install --offline --no-cache --no-deps --python /opt/hermes/.venv/bin/python "$@"
# Hermes drops the build-only venv lock after its own builds; an install after that recreates it.
rm -f /opt/hermes/.venv/.lock
UVPIP
  chmod 0755 "$WORK/.okengine-build/okengine-uv-pip.sh"
  printf '\nRUN sh /opt/hermes/.okengine-build/okengine-uv-pip.sh /opt/hermes/.okengine-build/%s\n' \
    "$(basename "$OKENGINE_WHEEL")" >> "$WORK/Dockerfile"
fi

# --- BEGIN scheduler croniter override --- extracted verbatim by tests/test_gateway_croniter_pin.py;
# keep the sentinels. cron-plus computes every next_run_at with THIS venv's croniter. croniter 6.0.0
# shifts a next fire that crosses DST by an hour (fall-back fires an hour late; spring-forward fires an
# hour early, then again on time). CI and the host lock 6.2.4 (ci/tooling/*.requirements.lock), which
# is correct.
#  - legacy: Hermes's frozen uv.lock installs 6.0.0. Install 6.2.4 over it from a vendored,
#    checksum-verified wheel (no PyPI at build time; --no-deps: 6.2.4 needs only python-dateutil,
#    which Hermes's lock already installs).
#  - pm: Hermes's own lock pins croniter 6.2.4 (a core dependency), so there is no override. Refuse
#    a lock below the vendored version instead.
# Both run the behavioral DST self-test in the image, so an image whose scheduler computes DST wrong
# does not build. Hermes and its lock stay unmodified; engine-manifest.yaml
# runtime.dependency_overrides records the deviation.
CRONITER_WHEEL="$ENGINE_DIR/vendor/python-build/croniter-6.2.4-py3-none-any.whl"
CRONITER_SHA256="8ef3d544107a5c05a150a2d78f8bf5a8eb9c5c4d93405a736b824109574e3f4d"
CRONITER_VERSION="$(basename "$CRONITER_WHEEL" | cut -d- -f2)"
if [ "$HERMES_DOCKERFILE_GEN" = legacy ]; then
  printf '%s  %s\n' "$CRONITER_SHA256" "$CRONITER_WHEEL" | sha256sum -c - >/dev/null 2>&1 \
    || { echo "ERROR: vendored croniter wheel checksum mismatch ($CRONITER_WHEEL)" >&2; exit 1; }
  mkdir -p "$WORK/.okengine-build"
  install -m 0644 "$CRONITER_WHEEL" "$WORK/.okengine-build/"
  printf '\nRUN uv pip install --offline --no-cache-dir --no-deps --python /opt/hermes/.venv/bin/python /opt/hermes/.okengine-build/%s && /opt/hermes/.venv/bin/python -I /opt/hermes/scripts/cron/croniter_dst_selftest.py\n' \
    "$(basename "$CRONITER_WHEEL")" >> "$WORK/Dockerfile"
else
  HERMES_CRONITER="$(awk '$0 == "name = \"croniter\"" { getline; if ($1 == "version") { gsub(/"/, "", $3); print $3 }; exit }' "$WORK/uv.lock" 2>/dev/null || true)"
  [ -n "$HERMES_CRONITER" ] \
    || { echo "ERROR: Hermes uv.lock pins no croniter; cannot verify the scheduler's DST arithmetic" >&2; exit 1; }
  [ "$(printf '%s\n%s\n' "$CRONITER_VERSION" "$HERMES_CRONITER" | sort -V | head -n 1)" = "$CRONITER_VERSION" ] \
    || { echo "ERROR: Hermes uv.lock pins croniter $HERMES_CRONITER, below the DST-correct $CRONITER_VERSION" >&2; exit 1; }
  printf '\nRUN /opt/hermes/.venv/bin/python -I /opt/hermes/scripts/cron/croniter_dst_selftest.py\n' >> "$WORK/Dockerfile"
fi
# --- END scheduler croniter override ---

# --- BEGIN security overrides --- extracted verbatim by tests/test_gateway_security_overrides.py;
# keep the sentinels. okengine#1092: the v2026.9.14 image carried fixed, exploited or critical flaws
# that Hermes's own pins and base image did not take. The fixed versions are FLOORS: brotlicffi
# 1.2.1.0 (KEV CVE-2026-111497), anyio 4.14.2 (CVE-2026-63374), certifi 2026.10.18
# (GHSA-6q48-6c7w-9gw2) and Node 26.12.1 (KEV CVE-2026-111497). Every check runs before anything is
# appended, so a refused input leaves the Dockerfile untouched.
#  - legacy: its frozen uv.lock installs brotlicffi 1.2.0.2, anyio 4.12.1 and certifi 2026.5.20.
#    Install the fixed versions over Hermes's from vendored, checksum-verified wheels (no PyPI at
#    build time; --no-deps: each keeps its predecessor's requirements, which the lock already
#    installs) and assert them in the same layer. Its node_source stage pins Node 26.5.1: re-pin it
#    to a fixed multi-arch index digest; refuse if upstream changed the line. Its dependency layer
#    runs `uv sync` without --no-cache and bakes ~220 MB of /root/.cache/uv, including the
#    superseded brotlicffi: run that sync with --no-cache; refuse if upstream changed the line.
#  - pm: Hermes's lock is at or above every floor (brotlicffi 1.2.1.0, anyio 4.15.1, certifi
#    2026.10.19) and PM's pm/lock.json pins Node 26.15.1, so nothing is installed over Hermes:
#    the vendored anyio and certifi wheels would DOWNGRADE it. Refuse a lock or Node pin below a
#    floor, and assert the floors in the built image. There is no `uv sync` line: PM bakes its uv
#    cache at /opt/hermes/uv-cache on purpose (the seed for opt-in installs) and it holds the lock's
#    versions, so it is left alone.
#  - both: the runtime stage never upgrades what its Debian base ships; take the updates. The final
#    layer asserts that no uv cache sits in /root/.cache/uv (the engine's own installs never write
#    one).
# Hermes and its lock stay unmodified; engine-manifest.yaml runtime.dependency_overrides records it.
if [ "$HERMES_DOCKERFILE_GEN" = legacy ]; then
  SECURITY_WHEELS="brotlicffi-1.2.1.0-cp39-abi3-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl:0a7281a39de91432e90c27ab9c4f9feb3a9cf33fda3873534c2a88270d9f60a2
anyio-4.14.2-py3-none-any.whl:9f505dda5ac9f0c8309b5e8bd445a8c2bf7246f3ce950121e45ea15bc41d1494
certifi-2026.10.18-py3-none-any.whl:73191c47aaa79da394e8fee2dbc2ec827432cab56311122c9e47abf79e390f62"
  HERMES_NODE_FROM='FROM node:26-bookworm-slim@sha256:9e6f9357d371591e32ab6f2d8a26d63bdd0d17c29eee3f4f3e7e454d9634bf73 AS node_source'
  OKENGINE_NODE_FROM='FROM node:26-bookworm-slim@sha256:0042e17d232a87a2cd485be1da7900fca4d10a4ad11b29e9285da1d2e54798c9 AS node_source'
  for entry in $SECURITY_WHEELS; do
    printf '%s  %s\n' "${entry##*:}" "$ENGINE_DIR/vendor/python-build/${entry%%:*}" | sha256sum -c - >/dev/null 2>&1 \
      || { echo "ERROR: vendored security wheel checksum mismatch (${entry%%:*})" >&2; exit 1; }
  done
  [ "$(grep -Fxc "$HERMES_NODE_FROM" "$WORK/Dockerfile")" = 1 ] \
    || { echo "ERROR: Hermes Dockerfile node_source stage changed; cannot re-pin the gateway's Node" >&2; exit 1; }
  HERMES_UV_SYNC='RUN uv sync --frozen --no-install-project '
  [ "$(grep -c "^$HERMES_UV_SYNC" "$WORK/Dockerfile")" = 1 ] \
    || { echo "ERROR: Hermes Dockerfile uv sync line changed; cannot keep the uv cache out of the gateway image" >&2; exit 1; }
  mkdir -p "$WORK/.okengine-build"
  SECURITY_INSTALL=""
  for entry in $SECURITY_WHEELS; do
    install -m 0644 "$ENGINE_DIR/vendor/python-build/${entry%%:*}" "$WORK/.okengine-build/"
    SECURITY_INSTALL="$SECURITY_INSTALL /opt/hermes/.okengine-build/${entry%%:*}"
  done
  sed -i "s#^$HERMES_NODE_FROM\$#$OKENGINE_NODE_FROM#" "$WORK/Dockerfile"
  sed -i "s#^RUN uv sync --frozen --no-install-project #RUN uv sync --no-cache --frozen --no-install-project #" "$WORK/Dockerfile"
  printf '\nRUN apt-get -o Acquire::Retries=3 update && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 -y upgrade && rm -rf /var/lib/apt/lists/*\n' >> "$WORK/Dockerfile"
  printf '\nRUN uv pip install --offline --no-cache-dir --no-deps --python /opt/hermes/.venv/bin/python%s && /opt/hermes/.venv/bin/python -I -c "from importlib.metadata import version as v; got = {p: v(p) for p in (\\"brotlicffi\\", \\"anyio\\", \\"certifi\\")}; want = {\\"brotlicffi\\": \\"1.2.1.0\\", \\"anyio\\": \\"4.14.2\\", \\"certifi\\": \\"2026.10.18\\"}; assert got == want, got; import brotlicffi, anyio, certifi"\n' \
    "$SECURITY_INSTALL" >> "$WORK/Dockerfile"
else
  SECURITY_FLOORS="brotlicffi:1.2.1.0 anyio:4.14.2 certifi:2026.10.18"
  NODE_FLOOR="26.12.1"
  for entry in $SECURITY_FLOORS; do
    locked="$(awk -v want="name = \"${entry%%:*}\"" '$0 == want { getline; if ($1 == "version") { gsub(/"/, "", $3); print $3 }; exit }' "$WORK/uv.lock" 2>/dev/null || true)"
    [ -n "$locked" ] \
      || { echo "ERROR: Hermes uv.lock pins no ${entry%%:*}; cannot verify the okengine#1092 floor" >&2; exit 1; }
    [ "$(printf '%s\n%s\n' "${entry##*:}" "$locked" | sort -V | head -n 1)" = "${entry##*:}" ] \
      || { echo "ERROR: Hermes uv.lock pins ${entry%%:*} $locked, below the okengine#1092 floor ${entry##*:}" >&2; exit 1; }
  done
  pm_node="$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["packages"]["node"]["version"])' "$WORK/pm/lock.json" 2>/dev/null || true)"
  [ -n "$pm_node" ] \
    || { echo "ERROR: Hermes pm/lock.json pins no node; cannot verify the gateway's Node floor" >&2; exit 1; }
  [ "$(printf '%s\n%s\n' "$NODE_FLOOR" "$pm_node" | sort -V | head -n 1)" = "$NODE_FLOOR" ] \
    || { echo "ERROR: Hermes pm/lock.json pins node $pm_node, below the okengine#1092 floor $NODE_FLOOR" >&2; exit 1; }
  printf '\nRUN apt-get -o Acquire::Retries=3 update && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 -y upgrade && rm -rf /var/lib/apt/lists/*\n' >> "$WORK/Dockerfile"
  # The same floors, read from the built image rather than the lock, plus PyYAML: Hermes 1.0 dropped
  # it as a direct dependency and the image gets it only through --all-extras (trace-upload ->
  # huggingface-hub; voice and stt-whisper -> faster-whisper), while the engine (okengine-mcp,
  # tools/policy_plane.py, src/okengine, scripts/cron) and cron-plus import yaml.
  cat >> "$WORK/Dockerfile" <<'FLOORS'

RUN /opt/hermes/.venv/bin/python -I -c 'import subprocess; from importlib.metadata import version; from packaging.version import Version; floors = {"brotlicffi": "1.2.1.0", "anyio": "4.14.2", "certifi": "2026.10.18", "PyYAML": "6.0", "node": "26.12.1"}; got = {p: version(p) for p in floors if p != "node"}; got["node"] = subprocess.run(["node", "--version"], check=True, capture_output=True, text=True).stdout.strip().removeprefix("v"); low = {p: got[p] for p in floors if Version(got[p]) < Version(floors[p])}; assert not low, ("below the okengine floor", low); import brotlicffi, anyio, certifi, yaml'
FLOORS
fi
printf '\nRUN test ! -e /root/.cache/uv || { echo "uv cache baked into the gateway image" >&2; exit 1; }\n' >> "$WORK/Dockerfile"
# --- END security overrides ---

# Governed MCP writes run from the vault and therefore import policy_plane from
# the installed wheel, not from the source overlay. Give both locations the
# same explicit catalog path so the wheel cannot derive a nonexistent
# site-packages/config/policy/catalog.yaml path.
printf '\nENV OKENGINE_POLICY_CATALOG=/opt/hermes/config/policy/catalog.yaml\n' >> "$WORK/Dockerfile"

if [ "$HERMES_DOCKERFILE_GEN" = pm ]; then
  # PM stages its toolchain store at HERMES_RUNTIME_DIR=/opt/hermes/tools, the directory of the
  # Python `tools` package the engine overlays schema_validator.py and policy_plane.py into, and the
  # engine wheel also ships a site-packages `tools/` portion. Assert the overlay is what the venv
  # resolves, in the final image.
  cat >> "$WORK/Dockerfile" <<'TOOLS'

RUN /opt/hermes/.venv/bin/python -I -c 'from importlib.util import find_spec; got = {m: find_spec("tools." + m).origin for m in ("schema_validator", "policy_plane")}; assert got == {m: "/opt/hermes/tools/" + m + ".py" for m in got}, got'
TOOLS
fi
# --- END Dockerfile surgery ---

# 3. Overlay the engine layer into the Hermes tree (merge — Hermes' COPY . . bakes
#    it into /opt/hermes). Keep in sync with engine-manifest.yaml engine_layer.
echo "==> overlaying engine layer"
install -m 0644 "$ENGINE_DIR/tools/schema_validator.py" "$WORK/tools/schema_validator.py"
install -m 0644 "$ENGINE_DIR/tools/policy_plane.py" "$WORK/tools/policy_plane.py"
rm -rf "$WORK/okengine-mcp" "$WORK/okengine-reader"
cp -r "$ENGINE_DIR/okengine-mcp"    "$WORK/okengine-mcp"
cp -r "$ENGINE_DIR/okengine-reader" "$WORK/okengine-reader"
# These write-path libraries are installed from the revision wheel above. Do
# not leave service-local copies that shadow the wheel according to script-dir
# import precedence and recreate baked-vs-staged resolution ambiguity.
rm -f "$WORK/okengine-mcp/scope.py" "$WORK/okengine-mcp/projection.py" \
      "$WORK/okengine-mcp/output_contract_enforce.py" "$WORK/okengine-mcp/converge.py"
mkdir -p "$WORK/scripts" "$WORK/config" "$WORK/plugins/model-providers"
cp -r "$ENGINE_DIR/scripts/." "$WORK/scripts/"
cp -r "$ENGINE_DIR/config/."  "$WORK/config/"
install -m 0644 "$ENGINE_DIR/engine-manifest.yaml" "$WORK/engine-manifest.yaml"
# Exact-pin overlay set: v0.21.3 and v1.0.7 must not bake the old custom/OpenRouter
# profiles, which would replace upstream routing and reasoning safeguards.
PLUGIN_OVERLAY_ROOT="$(bash "$ENGINE_DIR/scripts/select_hermes_plugin_overlays.sh" "$ENGINE_DIR" "$PIN")"
cp -r "$PLUGIN_OVERLAY_ROOT/model-providers/custom"     "$WORK/plugins/model-providers/"
case "$PIN" in
  v2026.9.14|v1.0.7)
    # The pin's native OpenRouter profile already contains every carried behavior
    # plus new affinity/reasoning/speed-tier safeguards (v1.0.7 adds the fork
    # cache-scope and OpenAI no-disable guards). Keep it intact, verified by hash.
    bash "$ENGINE_DIR/scripts/verify_native_openrouter.sh" "$WORK" "$PIN"
    ;;
  *)
    cp -r "$PLUGIN_OVERLAY_ROOT/model-providers/openrouter" "$WORK/plugins/model-providers/"
    ;;
esac
# web-search provider overlay: Serper (okengine#190) — a backend Hermes doesn't ship, added as a
# plugin (addition, not a fork). Auto-loads via kind: backend alongside the bundled web providers.
mkdir -p "$WORK/plugins/web"
cp -r "$PLUGIN_OVERLAY_ROOT/web/serper" "$WORK/plugins/web/serper"
if [ "$PIN" = "v1.0.7" ]; then
  # Engine-side adapters that retire carried patches 08 (opt-in web.backend: rotate) and 21
  # (Responses attribution headers via llm_request middleware; enabled in plugins.enabled).
  cp -r "$PLUGIN_OVERLAY_ROOT/web/rotate" "$WORK/plugins/web/rotate"
  cp -r "$PLUGIN_OVERLAY_ROOT/okengine-responses-attribution" "$WORK/plugins/okengine-responses-attribution"
fi
# Bake the RUNNING engine version into the image (okengine#192) so deployment_validate can compare
# it to the deployment's runtime stamp and self-heal an image-roll that skipped the re-stamp — the
# About panel then never reports a version the deployment isn't running.
printf '%s\n' "$RELEASE" > "$WORK/.okengine_release"
# Same for the HERMES pin (the #192 second half): without a baked marker the stamp's hermes_pin is
# unvalidatable, so a Hermes-bump canary roll left About claiming the OLD Hermes with nothing
# catching it (found live on the v0.18.2 canary). check_pins compares + self-heals from this.
printf '%s\n' "$PIN" > "$WORK/.hermes_pin"
# drop any __pycache__ that hitched along
find "$WORK/okengine-mcp" "$WORK/okengine-reader" "$WORK/scripts" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null || true

# Never bake a GITIGNORED artifact (okengine#511). The overlay above copies the WORKING
# TREE, but ENG_SHA's dirty check is `git status --porcelain`, which does NOT report
# ignored files. So a checkout holding generated artifacts built as "clean at commit X"
# while shipping content that is in no commit at all: config/cron-plus-jobs.json (a
# cron_pack_split.py output, .gitignore:20) was baked carrying 132 jobs, 79 of them
# pack-specific, into a domain-agnostic engine image — and a build of the SAME commit from
# a different checkout baked a 53-job version of the same path. Two images, identical clean
# provenance, different contents.
#
# Tracked-but-modified files are still baked deliberately: that is the local iteration
# path, and ENG_SHA already labels it "X-dirty". Only ignored paths are dropped, and only
# under the trees this overlay actually copied — $WORK is a Hermes checkout, and blindly
# removing every engine-ignored path could delete an unrelated Hermes file that happens to
# share a name (its own .venv, for instance).
# --- BEGIN ignored-artifact sweep (okengine#511) --- extracted verbatim by
# tests/test_build_image_excludes_ignored.py; keep the sentinels.
overlaid_prefixes='okengine-mcp/ okengine-reader/ scripts/ config/ plugins/ tools/'
dropped_ignored=0
while IFS= read -r ignored; do
  [ -n "$ignored" ] || continue
  for prefix in $overlaid_prefixes; do
    case "$ignored" in
      "$prefix"*)
        if [ -e "$WORK/$ignored" ]; then
          rm -rf -- "${WORK:?}/$ignored"
          dropped_ignored=$((dropped_ignored + 1))
          echo "    dropped gitignored artifact: $ignored"
        fi
        break
        ;;
    esac
  done
done <<EOF
$(git -C "$ENGINE_DIR" ls-files --others --ignored --exclude-standard 2>/dev/null || true)
EOF
if [ "$dropped_ignored" -gt 0 ]; then
  echo "==> dropped $dropped_ignored gitignored artifact(s) from the overlay (okengine#511)"
fi
# --- END ignored-artifact sweep ---

if [ "${SKIP_BUILD:-0}" = "1" ]; then
  echo "==> SKIP_BUILD=1 — assembled tree at $WORK (not building)"
  exit 0
fi

# 4. Build the gateway image via Hermes' own Dockerfile.
#    TAG_LATEST=1 is an explicit compatibility escape hatch only. Deployments never consume it;
#    moving :latest by default makes an unrelated pack change revision on its next recreate.
LATEST_ARGS=()
[ "${TAG_LATEST:-0}" = "1" ] && LATEST_ARGS=(-t "$IMAGE:latest")
# Stamp provenance so `deploy.sh` can tell whether an existing :latest is stale
# (built from a different engine checkout) and so an operator can see what's running.
LABELS=(
  --label "org.okengine.release=$RELEASE"
  --label "org.okengine.git_sha=$ENG_SHA"
  --label "org.okengine.hermes_pin=$PIN"
)
echo "==> docker build $IMAGE:$TAG ${LATEST_ARGS[*]:-}  (release=$RELEASE sha=$ENG_SHA hermes=$PIN)"
docker build "${LABELS[@]}" -t "$IMAGE:$TAG" "${LATEST_ARGS[@]}" "$WORK"

# temp clone is removed by the EXIT trap (okengine#139)
echo "==> done: $IMAGE:$TAG${LATEST_ARGS:+ (and :latest)}. Pack docker-compose 'gateway' runs it."
