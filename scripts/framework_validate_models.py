"""Cron schedule and model-profile validation services."""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml
from yaml import YAMLError

from scripts.framework_validate_report import Report
from scripts.cron.deepseek_policy import (
    active_config_paths, env_model_values, model_values as _model_values,
    legacy_deepseek_model as _legacy_deepseek_model,
)


class ModelChecks:
    def __init__(self, *, model_profiles):
        self.model_profiles = model_profiles

    def _cron_expr(self, d: dict) -> str:
        """Resolve a cron def's schedule expression across the supported shapes:
        {"schedule": {"expr": "..."}} | {"schedule": "..."} | {"expr": "..."}.
        Returns "" when no usable expression is present."""
        sched = d.get("schedule")
        if isinstance(sched, dict):
            return str(sched.get("expr") or "").strip()
        if isinstance(sched, str):
            return sched.strip()
        return str(d.get("expr") or "").strip()

    def _fixed_cron_hours(self, expr: str) -> list[int]:
        """Expand fixed/list/range/step hour fields; bare every-hour is not fixed."""
        match = re.match(r"^\S+\s+(\S+)\s", str(expr or ""))
        if not match:
            return []
        hours: set[int] = set()
        for token in match.group(1).split(","):
            token = token.strip()
            if token == "*":
                continue
            step, base = 1, token
            if "/" in token:
                base, _, raw_step = token.partition("/")
                if not (raw_step.isdigit() and int(raw_step) >= 1):
                    continue
                step = int(raw_step)
            if base == "*":
                low, high = 0, 23
            elif "-" in base:
                raw_low, _, raw_high = base.partition("-")
                if not (raw_low.isdigit() and raw_high.isdigit()):
                    continue
                low, high = int(raw_low), int(raw_high)
            elif base.isdigit():
                low = high = int(base)
            else:
                continue
            hours.update(range(low, high + 1, step))
        return sorted(hour for hour in hours if 0 <= hour <= 23)

    def _dst_schedule_problem(self, expr: str) -> str | None:
        """Return the spring-forward loss hazard for a fixed-hour cron, if any."""
        hours = self._fixed_cron_hours(expr)
        if 2 not in hours:
            return None
        if 3 in hours:
            return "02:xx and 03:xx collapse to one run during DST spring-forward"
        if len(hours) <= 4:
            return "low-frequency 02:xx run is skipped during DST spring-forward"
        return None

    def check_model_profiles(self, pack: Path, r: Report) -> None:
        """Validate the optional model-profiles registry (okengine#151) and that every `@<profile>`
        reference the operator wrote (pack domain crons + extension-models.json) resolves — fail
        BEFORE deploy, where an undefined reference would otherwise abort the fold."""
        self.check_deepseek_model_policy(pack, r)
        mp = self.model_profiles()
        f = pack / ".okengine" / "model-profiles.yaml"
        try:
            profiles = mp.load_profiles(pack)
        except Exception as e:  # malformed YAML / wrong shape
            r.fail(".okengine/model-profiles.yaml", str(e)[:140])
            return
        if not f.is_file():
            # No registry is fine — but an `@`-ref with no registry can never resolve, so flag it.
            refs = self._collect_model_refs(pack, mp)
            if refs:
                r.fail(
                    "model profiles",
                    f"{sorted(refs)} referenced but .okengine/model-profiles.yaml "
                    "is absent — define the profiles or use literal model names",
                )
            else:
                r.info(
                    "model profiles",
                    "none declared (lanes use literal models / the config default)",
                )
            return
        shape_errs = mp.validate_profiles(profiles)
        if shape_errs:
            for e in shape_errs:
                r.fail("model profiles", e)
            return
        refs = self._collect_model_refs(pack, mp)
        missing = sorted(n for n in refs if n not in profiles)
        if missing:
            r.fail(
                "model profiles",
                f"undefined profile reference(s): {missing} (defined: {sorted(profiles)})",
            )
        else:
            r.ok("model profiles", f"{len(profiles)} profile(s); {len(refs)} reference(s) resolve")
        self._check_profile_context_sizes(pack, profiles, r)

    def _check_profile_context_sizes(self, pack: Path, profiles: dict, r: Report) -> None:
        """Hermes 1.0 retired carried patch 06 (okengine#1164): a profile's `ollama_num_ctx` is no
        longer applied per lane, only `model.ollama_num_ctx` in config.yaml is. A profile value
        that differs from it would be silently ignored, so it fails here instead."""
        sized = {name: spec["ollama_num_ctx"] for name, spec in profiles.items()
                 if isinstance(spec, dict) and spec.get("ollama_num_ctx") is not None}
        if not sized:
            return
        cfg = pack / ".hermes-data" / "config.yaml"
        try:
            doc = yaml.safe_load(cfg.read_text(encoding="utf-8")) if cfg.is_file() else None
        except (OSError, YAMLError):  # bare names: Cosmic Ray cannot mutate a dotted exception
            doc = None
        model = doc.get("model") if isinstance(doc, dict) else None
        global_ctx = model.get("ollama_num_ctx") if isinstance(model, dict) else None
        if doc is None:
            r.warn("model profiles", f"profiles {sorted(sized)} set ollama_num_ctx but "
                   ".hermes-data/config.yaml is absent or unreadable — the per-lane value "
                   "cannot be compared with model.ollama_num_ctx")
            return
        divergent = sorted(name for name, ctx in sized.items() if ctx != global_ctx)
        if divergent:
            r.fail("model profiles", f"profiles {divergent} set ollama_num_ctx "
                   f"{[sized[n] for n in divergent]} but model.ollama_num_ctx is {global_ctx!r}: "
                   "Hermes 1.0 applies only the global value (patch 06 retired, okengine#1164); "
                   "set model.ollama_num_ctx or drop the per-profile value")

    def check_deepseek_model_policy(self, pack: Path, r: Report) -> None:
        """Reject active legacy DeepSeek selections before migration or deployment.

        Exact scalar matching is deliberate: profile names, comments, prose, and dated/qualified
        third-party IDs are not active model selections and must not become false positives.
        """
        findings: list[tuple[Path, set[str]]] = []
        unreadable = False
        for relative in active_config_paths(pack):
            path = pack / relative
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8")
                if path.name == ".env":
                    values = [value for _key, value in env_model_values(text)]
                else:
                    document = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
                    if relative in (Path(".okengine/cron-models.json"),
                                    Path(".okengine/extension-models.json")):
                        values = document.values() if isinstance(document, dict) else []
                    else:
                        values = list(_model_values(document))
            except (OSError, ValueError, YAMLError):
                unreadable = True
                r.fail("DeepSeek model policy", f"{relative}: cannot inspect active configuration")
                continue
            legacy = {model for value in values
                      if (model := _legacy_deepseek_model(value))}
            if legacy:
                findings.append((path, legacy))
        if not findings and not unreadable:
            r.ok("DeepSeek model policy", "active selections use current model IDs")
            return
        for path, models in findings:
            r.fail(
                "DeepSeek model policy",
                f"{path.relative_to(pack)} selects legacy model(s) {sorted(models)}; "
                "use deepseek-flash (native) or deepseek/deepseek-v4.1-flash (OpenRouter)",
            )

    def _collect_model_refs(self, pack: Path, mp) -> set[str]:
        """Profile names referenced (`@name`) across the pack's operator-facing model hooks: domain
        cron defs and the extension-models override map."""
        refs: set[str] = set()
        dc = pack / "crons" / "domain-crons.json"
        if dc.is_file():
            try:
                for d in json.loads(dc.read_text(encoding="utf-8")) or []:
                    if isinstance(d, dict) and mp.is_ref(d.get("model")):
                        refs.add(mp.ref_name(d["model"]))
            except (ValueError, OSError):
                pass  # shape errors reported by check_crons
        em = pack / ".okengine" / "extension-models.json"
        if em.is_file():
            try:
                for v in (json.loads(em.read_text(encoding="utf-8")) or {}).values():
                    if mp.is_ref(v):
                        refs.add(mp.ref_name(v))
            except (ValueError, OSError):
                pass
        return refs
