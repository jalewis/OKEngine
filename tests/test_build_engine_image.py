"""Regression guard for okengine#139: build-engine-image.sh must clean its temp Hermes
clone via an EXIT trap (fires on any exit), not inline rm's that only ran on the
happy/error paths and leaked ~160M per failed/interrupted build."""
import re
from pathlib import Path

import pytest

SH = Path(__file__).resolve().parent.parent / "scripts" / "build-engine-image.sh"


def test_temp_clone_cleaned_via_exit_trap():
    txt = SH.read_text(encoding="utf-8")
    # an EXIT trap performs the cleanup (rm of the mktemp parent), guarded by CLEAN_WORK
    assert re.search(r"trap '\[ \"\$\{CLEAN_WORK:-0\}\" = 1 \] && rm -rf \"\$\(dirname \"\$WORK\"\)\"' EXIT", txt), \
        "no EXIT trap that removes the temp clone"
    # the old inline-only cleanup (success/error path) is gone
    assert txt.count('rm -rf "$(dirname "$WORK")"') == 1, \
        "expected exactly one cleanup (the trap); inline rm's should be removed"


import os
import shutil
import subprocess


def test_missing_pin_fails_loud_not_stale_default(tmp_path):
    """okengine#193 shift-left (no-silent-omission): a manifest that can't yield pinned_tag must FAIL
    the build, not silently fall back to a stale hardcoded pin. The old `${PIN:-v2026.6.19}` would
    clone a Hermes two versions behind current and ship a mismatched base."""
    (tmp_path / "scripts").mkdir()
    shutil.copy(SH, tmp_path / "scripts" / "build-engine-image.sh")
    # a manifest WITHOUT pinned_tag (engine_release present so the failure is unambiguously the pin)
    (tmp_path / "engine-manifest.yaml").write_text(
        "engine_release: v9.9.9\nruntime:\n  # pinned_tag intentionally absent\n", encoding="utf-8")
    r = subprocess.run(
        ["bash", str(tmp_path / "scripts" / "build-engine-image.sh")],
        capture_output=True, text=True,
        env={"PATH": os.environ.get("PATH", ""), "SKIP_BUILD": "1"})
    assert r.returncode != 0, f"expected failure, got 0:\n{r.stdout}\n{r.stderr}"
    assert "pinned_tag" in r.stderr, r.stderr


def test_no_stale_hardcoded_pin_fallback():
    """The stale-literal fallbacks (`${PIN:-v2026.6.19}`, `${RELEASE:-unknown}`) are gone — a bad
    manifest must fail, not guess. PIN/RELEASE stay env-overridable."""
    txt = SH.read_text(encoding="utf-8")
    assert "v2026.6.19" not in txt, "stale hardcoded pin fallback must be removed"
    assert "RELEASE:-unknown" not in txt, "'unknown' version fallback must be removed"
    assert '[ -n "$PIN" ]' in txt and '[ -n "$RELEASE" ]' in txt, "must fail loud on an empty PIN/RELEASE"


def test_editable_install_does_not_require_pypi_build_isolation():
    """A gateway rebuild must not contact PyPI merely to rediscover the build
    backend already installed by Hermes' dependency-sync layer."""
    txt = SH.read_text(encoding="utf-8")
    assert "--no-build-isolation -e" in txt
    assert "setuptools-82.0.1-py3-none-any.whl" in txt
    assert "a59e362652f08dcd477c78bb6e7bd9d80a7995bc73ce773050228a348ce2e5bb" in txt
    assert 'grep -Fq "$EDITABLE_INSTALL"' in txt, \
        "upstream Dockerfile drift must fail instead of silently losing the hardening"


# --- okengine#1164: the Dockerfile surgery, run against each supported pin's pristine Dockerfile ----
#
# The sentinel region is executed exactly as the build runs it (set -euo pipefail), against a copy of
# the pinned Hermes Dockerfile (tests/fixtures/hermes_dockerfiles/<pin>/, plus the trimmed uv.lock
# and pm/lock.json lines the surgery reads). No image is built.

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "hermes_dockerfiles"
SURGERY_BEGIN = "# --- BEGIN Dockerfile surgery ---"
SURGERY_END = "# --- END Dockerfile surgery ---"
WHEEL = "okengine-0.0.0-py3-none-any.whl"
ENGINE = SH.parent.parent
POLICY_ENV = "ENV OKENGINE_POLICY_CATALOG=/opt/hermes/config/policy/catalog.yaml"
PM_SOURCE_BINDING = "RUN /opt/hermes/.venv/bin/python -m docker.build_agent"


def _surgery() -> str:
    text = SH.read_text(encoding="utf-8")
    assert SURGERY_BEGIN in text and SURGERY_END in text, "the Dockerfile surgery sentinels are gone"
    return text[text.index(SURGERY_BEGIN):text.index(SURGERY_END) + len(SURGERY_END)]


def _hermes(tmp_path: Path, pin: str) -> Path:
    work = tmp_path / "hermes"
    shutil.copytree(FIXTURES / pin, work)
    (work / ".okengine-build").mkdir()
    (work / ".okengine-build" / WHEEL).write_bytes(b"wheel")
    return work


def _run_surgery(work: Path, pin: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + _surgery() + "\n"], capture_output=True, text=True,
        timeout=60, env={"PATH": os.environ["PATH"], "ENGINE_DIR": str(ENGINE), "WORK": str(work),
                         "PIN": pin, "OKENGINE_WHEEL": str(work / ".okengine-build" / WHEEL)})


def _appended(work: Path, pin: str) -> list[str]:
    """The non-blank lines the surgery appended after the pristine Dockerfile."""
    pristine = (FIXTURES / pin / "Dockerfile").read_text(encoding="utf-8")
    result = (work / "Dockerfile").read_text(encoding="utf-8")
    assert result.startswith(pristine), "the pm surgery must only append to Hermes's Dockerfile"
    return [line for line in result[len(pristine):].splitlines() if line.strip()]


def test_the_wheel_is_built_before_the_surgery_that_installs_it():
    text = SH.read_text(encoding="utf-8")
    assert text.index("scripts/build_engine_wheel.py") < text.index(SURGERY_BEGIN)
    assert text.index(SURGERY_END) < text.index('if [ "${SKIP_BUILD:-0}" = "1" ]'), \
        "SKIP_BUILD (CI's assembled-tree inspection) must see the surgery"


def test_the_pm_surgery_appends_exactly_the_engine_layers_to_the_v107_dockerfile(tmp_path):
    work = _hermes(tmp_path, "v1.0.7")
    proc = _run_surgery(work, "v1.0.7")
    assert proc.returncode == 0, proc.stderr
    appended = _appended(work, "v1.0.7")
    assert appended[0] == ("RUN sh /opt/hermes/.okengine-build/okengine-uv-pip.sh "
                           f"/opt/hermes/.okengine-build/{WHEEL}")
    assert appended[1] == "RUN /opt/hermes/.venv/bin/python -I /opt/hermes/scripts/cron/croniter_dst_selftest.py"
    assert "apt-get -o Acquire::Retries=3 -y upgrade" in appended[2]
    assert appended[3].startswith("RUN /opt/hermes/.venv/bin/python -I -c 'import subprocess;")
    assert "/root/.cache/uv" in appended[4]
    assert appended[5] == POLICY_ENV
    assert "find_spec(\"tools.\" + m).origin" in appended[6]
    assert len(appended) == 7, appended
    # uv is PM-internal in 1.0: nothing may assume it on PATH, and no vendored wheel is installed
    # over Hermes's lock (anyio and certifi would be downgrades).
    assert not [line for line in appended if line.startswith("RUN uv ")]
    assert sorted(p.name for p in (work / ".okengine-build").iterdir()) == sorted(
        [WHEEL, "okengine-uv-pip.sh"])


def test_the_pm_engine_layers_land_in_the_final_runtime_stage_after_source_binding(tmp_path):
    work = _hermes(tmp_path, "v1.0.7")
    assert _run_surgery(work, "v1.0.7").returncode == 0
    lines = (work / "Dockerfile").read_text(encoding="utf-8").splitlines()
    stages = [n for n, line in enumerate(lines) if line.startswith("FROM ")]
    assert lines[stages[-1]] == "FROM python_deps AS runtime"
    binding = lines.index(PM_SOURCE_BINDING)
    install = next(n for n, line in enumerate(lines) if "okengine-uv-pip.sh" in line)
    assert stages[-1] < binding < install
    assert lines.index("COPY --link --chmod=a+rX,go-w . .") < binding


def test_the_pm_install_helper_uses_pms_uv_offline_into_the_image_venv(tmp_path):
    work = _hermes(tmp_path, "v1.0.7")
    assert _run_surgery(work, "v1.0.7").returncode == 0
    helper = work / ".okengine-build" / "okengine-uv-pip.sh"
    assert os.access(helper, os.X_OK)
    assert subprocess.run(["sh", "-n", str(helper)], capture_output=True).returncode == 0
    text = helper.read_text(encoding="utf-8")
    assert "from pm.install import uv_launcher" in text
    assert ('"$uv" pip install --offline --no-cache --no-deps '
            '--python /opt/hermes/.venv/bin/python "$@"') in text
    assert "rm -f /opt/hermes/.venv/.lock" in text


def test_the_legacy_surgery_still_produces_the_v0213_image(tmp_path):
    """Rollback builds of v2026.9.14 keep every legacy rewrite."""
    work = _hermes(tmp_path, "v2026.9.14")
    proc = _run_surgery(work, "v2026.9.14")
    assert proc.returncode == 0, proc.stderr
    result = (work / "Dockerfile").read_text(encoding="utf-8")
    assert ("uv pip install --no-cache-dir --no-deps ./.okengine-build/setuptools-82.0.1-py3-none-any.whl"
            ' && uv pip install --no-cache-dir --no-deps --no-build-isolation -e "."') in result
    assert "RUN uv sync --no-cache --frozen --no-install-project " in result
    assert "@sha256:0042e17d232a87a2cd485be1da7900fca4d10a4ad11b29e9285da1d2e54798c9 AS node_source" in result
    assert f"RUN uv pip install --no-cache-dir --no-deps /opt/hermes/.okengine-build/{WHEEL}" in result
    assert result.rstrip().endswith(POLICY_ENV)
    assert "okengine-uv-pip.sh" not in result and "find_spec" not in result
    assert not (work / ".okengine-build" / "okengine-uv-pip.sh").exists()


def test_an_unverified_pin_is_refused_before_anything_is_rewritten(tmp_path):
    work = _hermes(tmp_path, "v1.0.7")
    before = (work / "Dockerfile").read_text(encoding="utf-8")
    proc = _run_surgery(work, "v1.1.0")
    assert proc.returncode != 0
    assert "no verified Dockerfile surgery for Hermes tag v1.1.0" in proc.stderr
    assert (work / "Dockerfile").read_text(encoding="utf-8") == before


def _drop_line(text: str, line: str) -> str:
    assert line in text.splitlines(), line
    return "\n".join(x for x in text.splitlines() if x != line) + "\n"


@pytest.mark.parametrize("edit, message", [
    (lambda t: _drop_line(t, PM_SOURCE_BINDING), "source-binding step changed"),
    (lambda t: t.replace(PM_SOURCE_BINDING, PM_SOURCE_BINDING + "\n" + PM_SOURCE_BINDING),
     "source-binding step changed"),
    (lambda t: t.replace(PM_SOURCE_BINDING,
                         'RUN uv pip install --no-cache-dir --no-deps -e "."\n' + PM_SOURCE_BINDING),
     "editable install again"),
    (lambda t: t.replace("--sealed --all-extras --record-selection", "--sealed --extra cron"),
     "venv build changed"),
    (lambda t: t.replace("--out /opt/hermes/.venv ", "--out /opt/hermes/venv "), "venv build changed"),
])
def test_the_pm_surgery_refuses_a_changed_upstream_line(tmp_path, edit, message):
    """Negative fixtures: each line the pm surgery relies on, removed or changed."""
    work = _hermes(tmp_path, "v1.0.7")
    dockerfile = work / "Dockerfile"
    dockerfile.write_text(edit(dockerfile.read_text(encoding="utf-8")), encoding="utf-8")
    before = dockerfile.read_text(encoding="utf-8")
    proc = _run_surgery(work, "v1.0.7")
    assert proc.returncode != 0
    assert message in proc.stderr
    assert dockerfile.read_text(encoding="utf-8") == before, "nothing may be appended"


def test_the_legacy_surgery_refuses_a_missing_editable_install(tmp_path):
    work = _hermes(tmp_path, "v2026.9.14")
    dockerfile = work / "Dockerfile"
    dockerfile.write_text(_drop_line(dockerfile.read_text(encoding="utf-8"),
                                     'RUN uv pip install --no-cache-dir --no-deps -e "."'),
                          encoding="utf-8")
    proc = _run_surgery(work, "v2026.9.14")
    assert proc.returncode != 0
    assert "editable-install instruction changed" in proc.stderr
