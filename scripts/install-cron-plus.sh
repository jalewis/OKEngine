#!/usr/bin/env bash
# Install the cron-plus scheduler plugin into a pack's runtime so the gateway can
# run the cron fleet. cron-plus is a REQUIRED EXTERNAL dependency (pinned in
# engine-manifest.yaml `dependencies.cron-plus`), NOT vendored in this repo — this
# clones it at the pinned commit into <pack>/.hermes-data/plugins/cron-plus, which
# the gateway sees at /opt/data/plugins/cron-plus. The seeded config.yaml already
# lists `cron-plus` under plugins.enabled.
#
# Run BEFORE `docker compose up` (so the plugin is present when the gateway starts
# with cron-plus enabled). `deploy.sh` calls this automatically. Idempotent.
#
# Usage:
#   bash $ENGINE_DIR/scripts/install-cron-plus.sh [pack-dir]
#   CRON_PACK_DIR=/path/to/pack bash .../install-cron-plus.sh
set -euo pipefail

ENGINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PACK="$(cd "${1:-${CRON_PACK_DIR:-$PWD}}" && pwd)"
MANIFEST="$ENGINE_DIR/engine-manifest.yaml"

# Pull the upstream URL + pinned SHA from the manifest's dependencies.cron-plus.
URL="$(awk '/^  cron-plus:/{f=1} f&&/upstream:/{print $2; exit}' "$MANIFEST")"
SHA="$(awk '/^  cron-plus:/{f=1} f&&/pinned_sha:/{print $2; exit}' "$MANIFEST")"
URL="${URL:-https://github.com/jalewis/hermes-cron-plus.git}"
if [ -z "$SHA" ]; then
    echo "ERROR: could not read dependencies.cron-plus.pinned_sha from $MANIFEST" >&2
    exit 1
fi

DEST="$PACK/.hermes-data/plugins/cron-plus"
echo "  cron-plus: $URL @ ${SHA:0:12}"

# The managed clone lives under the pack's .hermes-data, which deploy.sh chowns to HERMES_UID (so
# the container's uid-1003 scheduler can write it). When that uid != the operator running the deploy,
# every `git -C "$DEST"` here aborts with "detected dubious ownership in repository" and bricks the
# deploy at step 2 — and git's own hint (chown the tree, or add a --global safe.directory) is a trap:
# chowning it away from HERMES_UID breaks the container. Scope safe.directory to THIS repo instead —
# no chown, container ownership preserved (invariant-audit B7.1).
gitd() { git -C "$DEST" -c safe.directory="$DEST" "$@"; }

# Verify the pin BEFORE the managed clone moves to it (okengine#1069): build the candidate tree in a
# scratch directory, run the mirror and lock checks there, and switch the managed clone only when both
# pass. A refused pin then leaves the clone at its previous HEAD with its tree untouched. Fetching the
# pin's objects into an existing clone changes neither its HEAD nor its files.
SCRATCH="$(mktemp -d)"
trap 'rm -rf "$SCRATCH"' EXIT
CANDIDATE="$SCRATCH/tree"
if [ -d "$DEST/.git" ]; then
    if [ "$(gitd rev-parse HEAD 2>/dev/null)" != "$SHA" ]; then
        gitd fetch --quiet --depth 1 origin "$SHA" 2>/dev/null || gitd fetch --quiet origin
    fi
    # Checkout semantics, not `git archive` (okengine#1076): archive applies export-subst and
    # export-ignore, so a pin could verify one tree here and install another below. read-tree into a
    # scratch index + checkout-index writes the files a checkout of the pin writes, and touches
    # neither the managed clone's index nor its working tree. The scratch tree is also the WORK TREE
    # of that checkout, so .gitattributes (ident, eol, working-tree-encoding) resolve from the pin's
    # index and the scratch tree, never from a .gitattributes left in the managed clone's old work
    # tree (okengine#1080): with --prefix, an old attribute file could verify one tree here and the
    # checkout below install another.
    mkdir "$CANDIDATE"
    GIT_INDEX_FILE="$SCRATCH/index" gitd read-tree "$SHA"
    GIT_INDEX_FILE="$SCRATCH/index" gitd --work-tree="$CANDIDATE" checkout-index --all
else
    git clone --quiet "$URL" "$CANDIDATE"
    git -C "$CANDIDATE" checkout --quiet "$SHA"
fi

# The changes OKEngine once carried as patches live upstream since hermes-cron-plus v0.2.0, so the
# pinned tree is installed as-is. The engine keeps a mirror of the plugin's policy modules in
# patches/cron-plus/*.py, where they are unit- and mutation-tested; the pinned upstream file must be
# byte-identical to that mirror, or the engine has tested code that this deploy would not run. Fail
# loudly: a silent mismatch would put untested scheduler behavior in front of the whole cron fleet.
mirror_drift=0
for mirror in "$ENGINE_DIR"/patches/cron-plus/*.py; do
    name="$(basename "$mirror")"
    if ! cmp -s "$mirror" "$CANDIDATE/$name"; then
        echo "ERROR: cron-plus pin ${SHA:0:12} $name differs from the engine's tested copy patches/cron-plus/$name" >&2
        mirror_drift=1
    fi
done
if [ "$mirror_drift" -ne 0 ]; then
    echo "       land the change in hermes-cron-plus and the engine mirror together, then move the pin" >&2
    exit 1
fi
# The deploy writes the live job store under the scheduler's lock (scripts/cron_plus_store.py
# LOCK_NAME, next to jobs.json); the pinned scheduler must take that same sidecar lock (okengine#850).
# Import the pinned jobs.py and read the paths it resolves, rather than matching its source text: a
# pin that keeps the expected line and rebinds JOBS_LOCK_FILE later would pass a text check
# (okengine#1068). HERMES_HOME points at a throwaway directory and -B writes no __pycache__, so the
# import touches no real state.
# Each failure names its own cause (okengine#1077): a host without python3, an engine store module
# that does not load, and a pin whose jobs.py does not import are not a pin that locks the wrong file.
# The script's own codes start at 10, clear of Python's 1 (an uncaught exception) and 2 (usage).
# The exit status alone is not the verdict (okengine#1080): the pinned jobs.py runs inside this
# interpreter, so a `SystemExit(0)` or `os._exit(0)` at its import would end the check with status 0
# before the lock is compared, and a `SystemExit(12)` would read as the engine's store failing. The
# script records how far it got in a verdict file, and the install proceeds only on `ok` with status 0.
if ! command -v python3 >/dev/null 2>&1; then
    echo "ERROR: python3 is not on PATH; it is required to verify that cron-plus pin ${SHA:0:12} locks the job store" >&2
    exit 1
fi
lock_home="$SCRATCH/hermes-home"
mkdir "$lock_home"
lock_verdict_file="$SCRATCH/lock-verdict"
lock_rc=0
HERMES_HOME="$lock_home" python3 -I -B - "$CANDIDATE" "$ENGINE_DIR/scripts/cron_plus_store.py" \
    "$lock_verdict_file" <<'PY' || lock_rc=$?
import importlib.util
import sys

dest, store_path, verdict_path = sys.argv[1], sys.argv[2], sys.argv[3]


def verdict(value, code=None):
    with open(verdict_path, "w", encoding="utf-8") as fh:
        fh.write(value)
    if code is not None:
        sys.exit(code)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


try:
    store = load("cron_plus_store", store_path)
    lock_name = store.LOCK_NAME
except Exception as exc:
    print(f"cannot load the engine's {store_path}: {type(exc).__name__}: {exc}", file=sys.stderr)
    verdict("12", 12)
verdict("pin")  # from here on the pin's own code runs
sys.path.insert(0, dest)
try:
    jobs = load("jobs", dest + "/jobs.py")
    lock, jobs_file = jobs.JOBS_LOCK_FILE, jobs.JOBS_FILE
except BaseException as exc:  # noqa: BLE001 - SystemExit at import too: the lock is unconfirmed
    print(f"cannot import the pinned jobs.py to read its lock: {type(exc).__name__}: {exc}",
          file=sys.stderr)
    verdict("11", 11)
expected = jobs_file.parent / lock_name
if lock != expected:
    print(f"the pinned jobs.py locks {lock}, not {expected}", file=sys.stderr)
    verdict("10", 10)
verdict("ok", 0)
PY
lock_verdict="$(cat "$lock_verdict_file" 2>/dev/null || true)"
case "$lock_rc:$lock_verdict" in
    0:ok) ;;
    10:10) echo "ERROR: cron-plus pin ${SHA:0:12} does not lock the job store through jobs.json.lock" >&2
        exit 1 ;;
    11:11) echo "ERROR: cannot verify cron-plus pin ${SHA:0:12}: its jobs.py does not import, so its job-store lock is unknown" >&2
        exit 1 ;;
    12:12) echo "ERROR: cannot verify cron-plus pin ${SHA:0:12}: the engine's scripts/cron_plus_store.py does not load" >&2
        exit 1 ;;
    *:pin) echo "ERROR: cannot verify cron-plus pin ${SHA:0:12}: its jobs.py ended the lock check before the lock was compared (python3 exited $lock_rc)" >&2
       exit 1 ;;
    *) echo "ERROR: the job-store lock check for cron-plus pin ${SHA:0:12} failed before reading the pin (python3 exited $lock_rc)" >&2
       exit 1 ;;
esac
echo "  verified the pinned policy modules match the engine's tested copies"

if [ -d "$DEST/.git" ]; then
    # The plugin dir is an engine-MANAGED clone. Before hermes-cron-plus v0.2.0 the engine patched it
    # in place and copied overlay modules in, so a host's clone still carries those edits and untracked
    # files, which the new pin now tracks. Always restore the exact pin: surface what is discarded,
    # clean untracked content FIRST (a checkout refuses to overwrite an untracked file the target
    # commit tracks), then force the tracked tree to the pin.
    if [ -n "$(gitd status --porcelain 2>/dev/null)" ]; then
        echo "  ⚠ discarding LOCAL/generated modification(s) in the managed cron-plus clone before restoring the pin:" >&2
        gitd status --porcelain 2>/dev/null | sed 's/^/        /' >&2
    fi
    gitd clean -fdq
    gitd checkout --quiet --force "$SHA"
    gitd clean -fdq
    echo "  restored pinned cron-plus tree"
else
    mkdir -p "$(dirname "$DEST")"
    rm -rf "$DEST"
    mv "$CANDIDATE" "$DEST"
    echo "  cloned to $DEST"
fi

# Sanity: the CLI the cron helpers invoke must be present.
if [ ! -f "$DEST/cli.py" ]; then
    echo "  ⚠ $DEST/cli.py not found — the pinned cron-plus layout may have changed" >&2
fi

# Confirm the seeded config enables it (the template does; warn if a hand-edited
# config dropped it).
CFG="$PACK/.hermes-data/config.yaml"
if [ -f "$CFG" ] && ! grep -qE 'cron-plus' "$CFG"; then
    echo "  ⚠ $CFG does not list cron-plus under plugins.enabled — add it, else the fleet won't schedule" >&2
fi
echo "  done."
