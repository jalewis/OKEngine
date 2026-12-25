"""Hermes image assembly must use a complete plugin generation for its exact pin."""

import subprocess

import pytest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SELECTOR = ROOT / "scripts/select_hermes_plugin_overlays.sh"
BUILD = ROOT / "scripts/build-engine-image.sh"
NATIVE_VERIFY = ROOT / "scripts/verify_native_openrouter.sh"
REQUIRED = ("model-providers/custom", "model-providers/openrouter", "web/serper")
TARGET_REQUIRED = ("model-providers/custom", "web/serper")


def _select(engine: Path, tag: str):
    return subprocess.run(["bash", str(SELECTOR), str(engine), tag],
                          text=True, capture_output=True, check=False)


def _fixture_set(engine: Path, rel_root: str, required=REQUIRED):
    for rel in required:
        plugin = engine / rel_root / rel
        plugin.mkdir(parents=True)
        (plugin / "__init__.py").write_text("", encoding="utf-8")
        (plugin / "plugin.yaml").write_text("name: fixture\n", encoding="utf-8")


def test_production_pin_uses_only_current_plugin_set():
    result = _select(ROOT, "v2026.7.7.2")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(ROOT / "plugins")


def test_target_pin_refuses_partial_target_set_until_all_ports_exist(tmp_path):
    rel_root = "overlays/hermes-v2026.9.14/plugins"
    _fixture_set(tmp_path, rel_root, TARGET_REQUIRED)
    (tmp_path / rel_root / "model-providers/custom/plugin.yaml").unlink()
    result = _select(tmp_path, "v2026.9.14")
    assert result.returncode != 0
    assert "incomplete v2026.9.14 plugin overlay set" in result.stderr


def test_target_pin_uses_target_set_without_replacing_native_openrouter(tmp_path):
    rel_root = "overlays/hermes-v2026.9.14/plugins"
    _fixture_set(tmp_path, rel_root, TARGET_REQUIRED)
    _fixture_set(tmp_path, "plugins")
    result = _select(tmp_path, "v2026.9.14")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(tmp_path / rel_root)


def test_selector_rejects_missing_manifest_file_and_unknown_pin(tmp_path):
    _fixture_set(tmp_path, "plugins")
    (tmp_path / "plugins/web/serper/plugin.yaml").unlink()
    missing = _select(tmp_path, "v2026.7.7.2")
    assert missing.returncode != 0
    assert "web/serper" in missing.stderr
    unknown = _select(tmp_path, "v2026.9.15")
    assert unknown.returncode != 0
    assert "no verified plugin overlay set" in unknown.stderr


def test_image_builder_calls_selector_before_copying_profiles():
    source = BUILD.read_text(encoding="utf-8")
    selector = source.index("select_hermes_plugin_overlays.sh")
    custom_copy = source.index('cp -r "$PLUGIN_OVERLAY_ROOT/model-providers/custom"')
    assert selector < custom_copy
    assert 'cp -r "$PLUGIN_OVERLAY_ROOT/model-providers/openrouter"' in source
    assert 'verify_native_openrouter.sh" "$WORK" "$PIN"' in source
    assert 'cp -r "$PLUGIN_OVERLAY_ROOT/web/serper"' in source


def test_native_openrouter_verifier_rejects_missing_and_tampered_source(tmp_path):
    missing = subprocess.run(["bash", str(NATIVE_VERIFY), str(tmp_path)],
                             text=True, capture_output=True, check=False)
    assert missing.returncode != 0
    assert "provider is missing" in missing.stderr
    provider = tmp_path / "plugins/model-providers/openrouter"
    provider.mkdir(parents=True)
    (provider / "__init__.py").write_text("# replaced upstream profile\n", encoding="utf-8")
    (provider / "plugin.yaml").write_text("name: openrouter\n", encoding="utf-8")
    tampered = subprocess.run(["bash", str(NATIVE_VERIFY), str(tmp_path)],
                              text=True, capture_output=True, check=False)
    assert tampered.returncode != 0
    assert "provider drifted or was replaced" in tampered.stderr


V107_OPENROUTER = ROOT / "tests/fixtures/hermes_dockerfiles/v1.0.7/openrouter"


def _native(root: Path, source: Path = V107_OPENROUTER) -> Path:
    provider = root / "plugins/model-providers/openrouter"
    provider.mkdir(parents=True)
    (provider / "__init__.py").write_bytes((source / "__init__.py.fixture").read_bytes())
    (provider / "plugin.yaml").write_bytes((source / "plugin.yaml.fixture").read_bytes())
    return provider


def _verify(root: Path, *tag: str):
    return subprocess.run(["bash", str(NATIVE_VERIFY), str(root), *tag],
                          text=True, capture_output=True, check=False)


V107_REQUIRED = ("model-providers/custom", "web/serper", "web/rotate", "okengine-responses-attribution")


@pytest.mark.parametrize("missing", ["web/rotate", "okengine-responses-attribution"])
def test_v107_set_without_a_patch_retiring_adapter_is_refused(tmp_path, missing):
    """The rotate and attribution plugins retire carried patches 08 and 21: an image without them
    would silently lose that behavior, so the selector refuses the set."""
    rel_root = "overlays/hermes-v1.0.7/plugins"
    _fixture_set(tmp_path, rel_root, tuple(r for r in V107_REQUIRED if r != missing))
    result = _select(tmp_path, "v1.0.7")
    assert result.returncode == 1 and f"incomplete v1.0.7 plugin overlay set: {missing}" in result.stderr


def test_the_real_v107_set_is_complete_and_the_build_bakes_both_adapters():
    assert _select(ROOT, "v1.0.7").returncode == 0
    source = BUILD.read_text(encoding="utf-8")
    assert '"$PLUGIN_OVERLAY_ROOT/web/rotate"' in source
    assert '"$PLUGIN_OVERLAY_ROOT/okengine-responses-attribution"' in source


def test_v107_pin_selects_its_own_set_and_keeps_native_openrouter(tmp_path):
    """okengine#1164: v1.0.7 bakes custom + serper from its own set; OpenRouter stays native."""
    rel_root = "overlays/hermes-v1.0.7/plugins"
    _fixture_set(tmp_path, rel_root, V107_REQUIRED)
    result = _select(tmp_path, "v1.0.7")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(tmp_path / rel_root)
    source = BUILD.read_text(encoding="utf-8")
    native = source[source.index('case "$PIN" in\n  v2026.9.14|v1.0.7)'):]
    assert native.index("verify_native_openrouter.sh") < native.index("model-providers/openrouter")


def test_native_openrouter_verifier_accepts_the_reviewed_v107_profile(tmp_path):
    _native(tmp_path)
    result = _verify(tmp_path, "v1.0.7")
    assert result.returncode == 0, result.stderr
    assert "native v1.0.7 OpenRouter provider verified" in result.stdout


def test_native_openrouter_verifier_keys_hashes_by_pin(tmp_path):
    """Negative fixtures: the v1.0.7 profile is drift for v2026.9.14 (also the one-argument form the
    v0.21.3 target gate uses), an edited v1.0.7 profile is drift, and an unknown pin is refused."""
    _native(tmp_path)
    for tag in (("v2026.9.14",), ()):
        old = _verify(tmp_path, *tag)
        assert old.returncode != 0 and "v2026.9.14 OpenRouter provider drifted" in old.stderr
    unknown = _verify(tmp_path, "v1.1.0")
    assert unknown.returncode != 0 and "no verified native OpenRouter provider" in unknown.stderr
    edited = tmp_path / "edited"
    profile = _native(edited)
    (profile / "__init__.py").write_bytes((profile / "__init__.py").read_bytes() + b"\n# edit\n")
    drift = _verify(edited, "v1.0.7")
    assert drift.returncode != 0 and "v1.0.7 OpenRouter provider drifted" in drift.stderr
    (profile / "__init__.py").write_bytes((V107_OPENROUTER / "__init__.py.fixture").read_bytes())
    (profile / "plugin.yaml").write_text("name: replaced\n", encoding="utf-8")
    manifest = _verify(edited, "v1.0.7")
    assert manifest.returncode != 0 and "v1.0.7 OpenRouter manifest drifted" in manifest.stderr
    usage = _verify(tmp_path, "v1.0.7", "extra")
    assert usage.returncode == 2
