"""Every OKEngine v1.0.7 overlay plugin passes Hermes' own plugin validator, and its private core
imports are exactly the reviewed set.

``hermes plugins validate`` is the upstream acceptance check for a plugin directory (manifest
fields, declared middleware/hooks matching registrations, security scan, no core override). Its
private-import rule is a warning: a private import can break on any release, so a new one must be
reviewed here instead of arriving silently.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


OVERLAY = Path(__file__).resolve().parents[1] / "plugins"

# Reviewed private imports per plugin (the validator's "file:line module.name" findings, line
# numbers stripped). Bundled plugins import the same plugins.web._common helpers.
REVIEWED_PRIVATE_IMPORTS = {
    "web/serper": {
        "__init__.py plugins.web.serper.provider.SerperWebSearchProvider",
        *(f"provider.py plugins.web._common.{name}" for name in (
            "BaseWebSearchProvider", "provider_env", "run_search", "search_fail", "search_ok",
            "setup_schema", "title_hit")),
    },
    # tools.web_tools: the rotation cohort reads Hermes' backend availability and dispatch
    # helpers (_is_backend_available, _registered_web_provider, ...); no public seam exists.
    "web/rotate": {
        "__init__.py plugins.web.rotate.provider.RotatingWebSearchProvider",
        "provider.py tools.web_tools",
    },
    # The first two are the bundled custom profile's own imports.
    "model-providers/custom": {
        "__init__.py agent.reasoning_effort.OPENAI_COMPAT_WIRE_EFFORTS",
        "__init__.py utils.base_url_host_matches",
        "__init__.py agent.model_metadata.is_local_endpoint",
    },
    "okengine-responses-attribution": set(),
}


def _validate(relative: str, tmp_path: Path) -> dict:
    env = dict(os.environ, HERMES_HOME=str(tmp_path / "home"), PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [sys.executable, "-m", "hermes_cli.main", "plugins", "validate", "--json", str(OVERLAY / relative)],
        cwd=Path.cwd(), env=env, capture_output=True, text=True, timeout=120, check=False)
    assert proc.stdout.strip(), f"validator printed nothing for {relative}: {proc.stderr[-800:]}"
    return json.loads(proc.stdout)


@pytest.mark.parametrize("relative", sorted(REVIEWED_PRIVATE_IMPORTS))
def test_overlay_plugin_passes_hermes_validator(relative, tmp_path):
    report = _validate(relative, tmp_path)
    failed = [f"{check['name']}: {check['detail']}" for check in report["checks"] if not check["ok"]]
    assert report["ok"] is True and failed == [], f"{relative} fails hermes plugins validate: {failed}"
    assert report["isolation"]["verdict"] == "host"


@pytest.mark.parametrize("relative", sorted(REVIEWED_PRIVATE_IMPORTS))
def test_overlay_plugin_private_imports_are_the_reviewed_set(relative):
    from hermes_cli.plugin_validate_private_imports import private_import_findings

    actual = {" ".join((finding.split(":", 1)[0], finding.split(" ", 1)[1]))
              for finding in private_import_findings(OVERLAY / relative)}
    assert actual == REVIEWED_PRIVATE_IMPORTS[relative], (
        f"{relative}: unreviewed private imports {sorted(actual - REVIEWED_PRIVATE_IMPORTS[relative])}, "
        f"no longer present {sorted(REVIEWED_PRIVATE_IMPORTS[relative] - actual)}")
