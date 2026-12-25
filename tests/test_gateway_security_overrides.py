"""The gateway image takes the security fixes the pinned Hermes does not (okengine#1092).

``build-engine-image.sh`` carries a sentinel block that, before anything is appended to Hermes's
Dockerfile, verifies three vendored wheels (brotlicffi, anyio, certifi) and the exact upstream
``node_source`` line; it then re-pins Node, takes Debian's updates and installs the wheels over
Hermes's pins with a same-layer version assertion. These tests run the block as the build runs it,
with negative fixtures for a tampered wheel and a changed upstream Node line.

The block also keeps uv's download cache out of the image: Hermes's dependency layer ran ``uv sync``
without ``--no-cache`` and baked ~220 MB of ``/root/.cache/uv``, including the superseded
brotlicffi 1.2.0.2 that every image scan then reported as the KEV. The sync runs with
``--no-cache`` and the final layer asserts no cache remains.

For Hermes v1.0.7 (okengine#1164) the fixed versions are FLOORS: its lock is at or above every one
(installing the vendored anyio or certifi would downgrade it) and Node comes from PM's pm/lock.json.
The block installs nothing, refuses a lock or Node pin below a floor, and asserts the floors (plus
PyYAML, no longer a direct Hermes dependency) in the built image.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
SH = REPO / "scripts" / "build-engine-image.sh"
BEGIN = "# --- BEGIN security overrides ---"
END = "# --- END security overrides ---"
FIXED = {"brotlicffi": "1.2.1.0", "anyio": "4.14.2", "certifi": "2026.10.18"}
HERMES_LOCK = {"brotlicffi": "1.2.0.2", "anyio": "4.12.1", "certifi": "2026.5.20"}

needs_bash = pytest.mark.skipif(not shutil.which("bash") or not shutil.which("sha256sum"),
                                reason="bash/sha256sum not available")


def _block() -> str:
    text = SH.read_text(encoding="utf-8")
    assert BEGIN in text and END in text, "build-engine-image.sh lost the gateway security overrides"
    return text[text.index(BEGIN):text.index(END) + len(END)]


def _wheels() -> dict[str, tuple[str, str]]:
    """{package: (wheel file name, sha256)} as the block pins them."""
    m = re.search(r'SECURITY_WHEELS="([^"]+)"', _block())
    assert m, "the block must list its vendored wheels"
    out = {}
    for entry in m.group(1).split():
        name, digest = entry.rsplit(":", 1)
        out[name.split("-", 1)[0]] = (name, digest)
    return out


def _node_lines() -> tuple[str, str]:
    block = _block()
    old = re.search(r"HERMES_NODE_FROM='([^']+)'", block)
    new = re.search(r"OKENGINE_NODE_FROM='([^']+)'", block)
    assert old and new
    return old.group(1), new.group(1)


def test_every_fixed_version_is_vendored_with_its_pinned_digest():
    wheels = _wheels()
    assert set(wheels) == set(FIXED)
    for package, (name, digest) in wheels.items():
        wheel = REPO / "vendor" / "python-build" / name
        assert wheel.is_file(), f"{wheel} is not vendored"
        assert hashlib.sha256(wheel.read_bytes()).hexdigest() == digest, name
        with zipfile.ZipFile(wheel) as zf:
            meta = zf.read(f"{package}-{FIXED[package]}.dist-info/METADATA").decode()
        assert f"\nVersion: {FIXED[package]}\n" in meta, name


def test_the_same_layer_assertion_names_the_fixed_versions():
    block = _block()
    for package, version in FIXED.items():
        assert f'\\\\"{package}\\\\": \\\\"{version}\\\\"' in block, package


def _overrides(pin: str) -> dict:
    manifest = yaml.safe_load((REPO / "engine-manifest.yaml").read_text(encoding="utf-8"))
    return manifest["runtime"]["dependency_overrides"][pin]


def test_the_manifest_records_each_override():
    overrides = _overrides("v2026.9.14")
    for package, (name, _digest) in _wheels().items():
        assert overrides[package]["version"] == FIXED[package]
        assert overrides[package]["hermes_lock"] == HERMES_LOCK[package]
        assert overrides[package]["wheel"] == f"vendor/python-build/{name}"
        assert "1092" in overrides[package]["reason"]


def test_the_node_re_pin_is_a_digest_and_changes_the_line():
    old, new = _node_lines()
    for line in (old, new):
        assert re.fullmatch(r"FROM node:26-bookworm-slim@sha256:[0-9a-f]{64} AS node_source", line), line
    assert old != new


def test_the_block_runs_before_the_build_and_after_the_engine_wheel():
    text = SH.read_text(encoding="utf-8")
    block = text.index(BEGIN)
    assert text.index("scripts/build_engine_wheel.py") < block
    assert block < text.index('if [ "${SKIP_BUILD:-0}" = "1" ]'), \
        "SKIP_BUILD (CI's assembled-tree inspection) must see the overrides"


def _run_block(engine: Path, work: Path, gen: str = "legacy") -> subprocess.CompletedProcess:
    script = "set -euo pipefail\n" + _block() + "\n"
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                          env={"PATH": os.environ["PATH"], "ENGINE_DIR": str(engine),
                               "WORK": str(work), "HERMES_DOCKERFILE_GEN": gen})


HERMES_UV_SYNC = ("RUN uv sync --frozen --no-install-project --extra all --extra messaging "
                  "--extra otlp --extra anthropic")


def _work(tmp_path: Path, node_line: str, uv_sync: str = HERMES_UV_SYNC) -> Path:
    work = tmp_path / "hermes"
    work.mkdir()
    (work / "Dockerfile").write_text(
        f"FROM scratch AS a\n{node_line}\nFROM debian:13.4\nRUN touch ./README.md\n{uv_sync}\n",
        encoding="utf-8")
    return work


@needs_bash
def test_the_block_re_pins_node_upgrades_debian_and_installs_the_wheels(tmp_path):
    old, new = _node_lines()
    work = _work(tmp_path, old)
    proc = _run_block(REPO, work)
    assert proc.returncode == 0, proc.stderr
    dockerfile = (work / "Dockerfile").read_text()
    assert old not in dockerfile and dockerfile.count(new) == 1
    runs = [line for line in dockerfile.splitlines() if line.startswith("RUN")]
    appended = runs[2:]
    assert len(appended) == 3, runs
    assert "apt-get -o Acquire::Retries=3 -y upgrade" in appended[0]
    for name, _digest in _wheels().values():
        assert (work / ".okengine-build" / name).is_file()
        assert f"/opt/hermes/.okengine-build/{name}" in appended[1]
    assert "--offline --no-cache-dir --no-deps --python /opt/hermes/.venv/bin/python" in appended[1]
    assert 'assert got == want, got' in appended[1]


@needs_bash
def test_a_tampered_wheel_stops_the_build_and_appends_nothing(tmp_path):
    engine = tmp_path / "engine"
    (engine / "vendor" / "python-build").mkdir(parents=True)
    for name, _digest in _wheels().values():
        shutil.copy(REPO / "vendor" / "python-build" / name, engine / "vendor" / "python-build" / name)
    name = _wheels()["anyio"][0]
    target = engine / "vendor" / "python-build" / name
    target.write_bytes(target.read_bytes() + b"\0")
    old, _new = _node_lines()
    work = _work(tmp_path, old)
    before = (work / "Dockerfile").read_text()
    proc = _run_block(engine, work)
    assert proc.returncode != 0
    assert f"security wheel checksum mismatch ({name})" in proc.stderr
    assert (work / "Dockerfile").read_text() == before, "nothing may be appended or re-pinned"
    assert not (work / ".okengine-build").exists()


@needs_bash
def test_a_changed_upstream_node_line_stops_the_build(tmp_path):
    work = _work(tmp_path, "FROM node:26-bookworm-slim@sha256:" + "0" * 64 + " AS node_source")
    before = (work / "Dockerfile").read_text()
    proc = _run_block(REPO, work)
    assert proc.returncode != 0
    assert "node_source stage changed" in proc.stderr
    assert (work / "Dockerfile").read_text() == before


@needs_bash
def test_the_dependency_sync_runs_without_the_uv_cache(tmp_path):
    old, _new = _node_lines()
    work = _work(tmp_path, old)
    proc = _run_block(REPO, work)
    assert proc.returncode == 0, proc.stderr
    lines = (work / "Dockerfile").read_text().splitlines()
    syncs = [line for line in lines if line.startswith("RUN uv sync")]
    assert syncs == [HERMES_UV_SYNC.replace("RUN uv sync ", "RUN uv sync --no-cache ", 1)], syncs
    # Every other option of Hermes's line is kept as it was.
    assert syncs[0].endswith(HERMES_UV_SYNC[len("RUN uv sync"):])


@needs_bash
def test_the_final_layer_refuses_an_image_that_still_holds_a_uv_cache(tmp_path):
    old, _new = _node_lines()
    work = _work(tmp_path, old)
    assert _run_block(REPO, work).returncode == 0
    last = [line for line in (work / "Dockerfile").read_text().splitlines() if line.startswith("RUN")][-1]
    assert last.startswith("RUN ") and "/root/.cache/uv" in last, last
    check = last[len("RUN "):].replace("/root/.cache/uv", str(tmp_path / "root-cache-uv"))
    assert subprocess.run(["sh", "-c", check], capture_output=True).returncode == 0
    (tmp_path / "root-cache-uv" / "archive-v0").mkdir(parents=True)
    baked = subprocess.run(["sh", "-c", check], capture_output=True, text=True)
    assert baked.returncode != 0, "an image that still holds the uv cache must fail its build"
    assert "uv cache baked into the gateway image" in baked.stderr


@needs_bash
@pytest.mark.parametrize("uv_sync", [
    "RUN uv sync --locked --no-install-project --extra all",
    "RUN uv sync --frozen --extra all",
    "",
])
def test_a_changed_upstream_uv_sync_line_stops_the_build(tmp_path, uv_sync):
    old, _new = _node_lines()
    work = _work(tmp_path, old, uv_sync)
    before = (work / "Dockerfile").read_text()
    proc = _run_block(REPO, work)
    assert proc.returncode != 0
    assert "uv sync line changed" in proc.stderr
    assert (work / "Dockerfile").read_text() == before, "nothing may be appended or rewritten"
    assert not (work / ".okengine-build").exists()


@needs_bash
def test_a_duplicated_upstream_uv_sync_line_stops_the_build(tmp_path):
    old, _new = _node_lines()
    work = _work(tmp_path, old, HERMES_UV_SYNC + "\n" + HERMES_UV_SYNC)
    proc = _run_block(REPO, work)
    assert proc.returncode != 0 and "uv sync line changed" in proc.stderr


# --- Hermes v1.0.7: floors, not overrides (okengine#1164) -------------------------------------------

V107 = REPO / "tests" / "fixtures" / "hermes_dockerfiles" / "v1.0.7"
NODE_FLOOR = "26.12.1"
PM_FLOORS = {**FIXED, "PyYAML": "6.0", "node": NODE_FLOOR}


def _pm_work(tmp_path: Path, lock: str | None = None, pm_lock: str | None = None) -> Path:
    work = tmp_path / "hermes"
    (work / "pm").mkdir(parents=True)
    (work / "Dockerfile").write_text("FROM python_deps AS runtime\n", encoding="utf-8")
    (work / "uv.lock").write_text(lock if lock is not None else (V107 / "uv.lock").read_text(),
                                  encoding="utf-8")
    (work / "pm" / "lock.json").write_text(
        pm_lock if pm_lock is not None else (V107 / "pm" / "lock.json").read_text(), encoding="utf-8")
    return work


def _floor_run(work: Path) -> str:
    runs = [line for line in (work / "Dockerfile").read_text().splitlines()
            if line.startswith("RUN /opt/hermes/.venv/bin/python -I -c 'import subprocess;")]
    assert len(runs) == 1, runs
    return runs[0]


def test_the_v107_manifest_floors_are_the_1092_fixes_and_never_a_downgrade():
    floors = _overrides("v1.0.7")
    for package, version in FIXED.items():
        assert floors[package]["floor"] == version and "wheel" not in floors[package], package
    assert floors["node"]["floor"] == NODE_FLOOR
    for package, entry in floors.items():
        lock, floor = entry["hermes_lock"], entry["floor"]
        assert tuple(map(int, str(lock).split("."))) >= tuple(map(int, str(floor).split("."))), package


@needs_bash
def test_the_pm_block_installs_nothing_over_hermes_and_asserts_the_floors(tmp_path):
    work = _pm_work(tmp_path)
    proc = _run_block(REPO, work, "pm")
    assert proc.returncode == 0, proc.stderr
    runs = [line for line in (work / "Dockerfile").read_text().splitlines() if line.startswith("RUN")]
    assert len(runs) == 3, runs
    assert "apt-get -o Acquire::Retries=3 -y upgrade" in runs[0]
    assert runs[1] == _floor_run(work)
    assert "/root/.cache/uv" in runs[2]
    assert not (work / ".okengine-build").exists(), "no vendored wheel may be installed over 1.0's lock"
    assert ".okengine-build" not in (work / "Dockerfile").read_text()
    floors = dict(re.findall(r'"([A-Za-z]+)": "([0-9.]+)"', _floor_run(work).split("floors = ", 1)[1]
                             .split("}", 1)[0]))
    assert floors == PM_FLOORS


def _fake_env(tmp_path: Path, versions: dict[str, str], node: str) -> dict:
    """A fake image at the external boundary: dist-info + modules for each package, and a `node`."""
    site = tmp_path / "site"
    for package, version in versions.items():
        info = site / f"{package}-{version}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {package}\nVersion: {version}\n")
        module = {"PyYAML": "yaml"}.get(package, package)
        (site / f"{module}.py").write_text("")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "node").write_text(f"#!/bin/sh\necho v{node}\n")
    (bindir / "node").chmod(0o755)
    return {"PATH": f"{bindir}:{os.environ['PATH']}", "PYTHONPATH": str(site)}


def _run_floor_check(tmp_path: Path, versions: dict[str, str], node: str):
    work = _pm_work(tmp_path)
    assert _run_block(REPO, work, "pm").returncode == 0
    code = _floor_run(work).split(" -I -c '", 1)[1].rstrip("'")
    # Not -I: the fake site directory must shadow the test interpreter's own packages.
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                          env=_fake_env(tmp_path, versions, node))


AT_FLOOR = {"brotlicffi": "1.2.1.0", "anyio": "4.15.1", "certifi": "2026.10.19", "PyYAML": "6.0.3"}


def test_the_in_image_floor_check_passes_hermes_107s_versions(tmp_path):
    proc = _run_floor_check(tmp_path, AT_FLOOR, "26.15.1")
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("package, version", [
    ("brotlicffi", "1.2.0.2"), ("anyio", "4.12.1"), ("certifi", "2026.5.20"), ("PyYAML", "5.4.1"),
    ("node", "26.5.1"),
])
def test_the_in_image_floor_check_refuses_a_version_below_a_floor(tmp_path, package, version):
    """Negative fixtures: the built image itself carries a version below a floor."""
    versions = {**AT_FLOOR, **({package: version} if package != "node" else {})}
    proc = _run_floor_check(tmp_path, versions, version if package == "node" else "26.15.1")
    assert proc.returncode != 0
    assert "below the okengine floor" in proc.stderr and package in proc.stderr


@needs_bash
@pytest.mark.parametrize("package, version", [
    ("brotlicffi", "1.2.0.2"), ("anyio", "4.12.1"), ("certifi", "2026.5.20"),
])
def test_the_pm_block_refuses_a_lock_below_a_floor(tmp_path, package, version):
    """Negative fixtures: Hermes's lock regresses below an okengine#1092 fix."""
    lock = re.sub(rf'(name = "{package}"\nversion = )"[^"]+"', rf'\1"{version}"',
                  (V107 / "uv.lock").read_text())
    work = _pm_work(tmp_path, lock)
    before = (work / "Dockerfile").read_text()
    proc = _run_block(REPO, work, "pm")
    assert proc.returncode != 0
    assert f"pins {package} {version}, below the okengine#1092 floor {FIXED[package]}" in proc.stderr
    assert (work / "Dockerfile").read_text() == before, "nothing may be appended"


@needs_bash
def test_the_pm_block_refuses_a_lock_missing_a_floored_package(tmp_path):
    lock = (V107 / "uv.lock").read_text().replace('name = "certifi"', 'name = "certifi-renamed"')
    work = _pm_work(tmp_path, lock)
    proc = _run_block(REPO, work, "pm")
    assert proc.returncode != 0 and "pins no certifi" in proc.stderr


@needs_bash
@pytest.mark.parametrize("pm_lock, message", [
    ('{"packages": {"node": {"version": "26.5.1"}}}', "pins node 26.5.1, below the okengine#1092 floor"),
    ('{"packages": {"node": {"version": "26.12.0"}}}', "pins node 26.12.0, below the okengine#1092 floor"),
    ('{"packages": {}}', "pins no node"),
    ("not json", "pins no node"),
])
def test_the_pm_block_refuses_a_node_pin_below_the_floor(tmp_path, pm_lock, message):
    work = _pm_work(tmp_path, pm_lock=pm_lock)
    before = (work / "Dockerfile").read_text()
    proc = _run_block(REPO, work, "pm")
    assert proc.returncode != 0
    assert message in proc.stderr
    assert (work / "Dockerfile").read_text() == before
