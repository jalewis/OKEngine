"""Shared helpers for the prediction wake-gate selectors (okengine#36).

Generic over any OKF vault that defines a `prediction` type (status / subject /
resolves_by). No domain knowledge. Used by the prediction wake-gate selectors
(select_prediction_candidates.py, select_predictions_for_grading.py, select_regrade_batch.py, ...).
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path

# Engine cron libs, appended so this extension's own modules keep precedence: staged one level up
# (/opt/data/scripts/ holds /opt/data/scripts/<id>/), or scripts/cron/ in a repo checkout. pred_lib
# bootstraps this itself because several selectors only put their own directory on sys.path.
_ENGINE_ROOT = Path(__file__).resolve().parent.parent
for _engine_path in (_ENGINE_ROOT, _ENGINE_ROOT.parent / "scripts" / "cron"):
    if str(_engine_path) not in sys.path:
        sys.path.append(str(_engine_path))
import probability_lib  # noqa: E402

# Prediction status vocabulary — the single source of truth for "is this prediction open/resolved?".
# OPEN_VALUES mirrors config/base-schema.yaml `tier.namespaces.predictions.open_values`; `active` is
# a CANONICAL open synonym (predictions routinely carry status:active — grading, regrade and
# forecast-review must treat it as open, not silently skip it, the pre-fix bug). RESOLVED_VALUES is
# the terminal set the grading lane writes (prompts/schema-drain.md + grade.md — note the easily-
# missed `expired-ungraded`). Env-overridable for a pack with a different vocabulary; both sets are
# pinned to base-schema + the drain prompt by tests/cron/test_pred_status_contract.py.
def _status_set(env: str, default: str) -> set:
    return {s.strip().lower() for s in os.environ.get(env, default).split(",") if s.strip()}


OPEN_VALUES = _status_set("OKENGINE_PREDICTION_OPEN_VALUES", "open,active")
RESOLVED_VALUES = _status_set("OKENGINE_PREDICTION_RESOLVED_VALUES",
                              "confirmed,refuted,partial,expired-ungraded")
# GRADED_VALUES ⊂ RESOLVED_VALUES: the terminal statuses that carry a real OUTCOME (a hit/miss).
# `expired-ungraded` is terminal but has NO gradeable result, so base-rate / output-outcome accuracy
# stats deliberately EXCLUDE it — do NOT "fix" those lanes to RESOLVED_VALUES (it would poison the
# rates with never-graded predictions). "resolved/closed" (RESOLVED_VALUES) ≠ "has an outcome" (GRADED).
GRADED_VALUES = _status_set("OKENGINE_PREDICTION_GRADED_VALUES", "confirmed,refuted,partial")
OPEN = "open"   # back-compat alias (the primary open status)
_FM = re.compile(r"\A---\s*\n(.*?)\n---", re.S)
_RESERVED = re.compile(r"^(INDEX|index)([.-]|$)")


def vault() -> Path:
    return Path(os.environ.get("WIKI_PATH", "/opt/vault"))


def selection_manifest_path(operation: str) -> Path:
    """Default selection-manifest location for a per-selected-item lane of this extension.

    The deployed runner always exports OKENGINE_SELECTION_MANIFEST (cron_pack_split stamps it
    for every per-selected-item job); this default only serves a manual or local run.
    """
    home = os.environ.get("HERMES_HOME") or str(vault() / ".hermes-data")
    return Path(home) / "cron-plus" / "selections" / f"okengine.predictions:{operation}.json"


# What JSON leaves raw but a YAML reader rejects (DEL, the C1 controls, surrogates, U+FFFE/F) or
# reads as a line break (NEL U+0085, U+2028, U+2029). Other non-ASCII stays as written: escaping it
# all would turn an astral character into a surrogate pair YAML hands back unjoined.
_YAML_UNSAFE = re.compile("[\x7f-\x9f\u2028\u2029\ud800-\udfff\ufffe\uffff]")


def frontmatter_json(value) -> str:
    """`value` as one-line JSON a YAML frontmatter line can carry (JSON is YAML flow), with agent
    text's control characters escaped so the page's frontmatter still parses (okengine#1153)."""
    return _YAML_UNSAFE.sub(lambda m: f"\\u{ord(m.group()):04x}", json.dumps(value, ensure_ascii=False))


def today_iso() -> str:
    return os.environ.get("OKENGINE_MCP_WRITE_DATE") or date.today().isoformat()


def days_ago_iso(n: int) -> str:
    return (date.fromisoformat(today_iso()) - timedelta(days=n)).isoformat()


def read_fm(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    m = _FM.match(text)
    if not m:
        return {}
    try:
        import yaml
        d = yaml.safe_load(m.group(1))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def iter_pages(v: Path, ns: str):
    """Yield content page paths under wiki/<ns> (recursive; skips reserved/generated)."""
    d = v / "wiki" / ns
    if not d.is_dir():
        return
    for p in d.rglob("*.md"):
        if p.name.startswith(("_", ".")) or _RESERVED.match(p.name) or ".bak." in p.name:
            continue
        yield p


def predictions(v: Path) -> list[tuple[Path, dict]]:
    """(path, frontmatter) for every prediction page."""
    out = []
    for p in iter_pages(v, "predictions"):
        fm = read_fm(p)
        if str(fm.get("type", "")).strip() == "prediction":
            out.append((p, fm))
    return out


def is_open(fm: dict) -> bool:
    return str(fm.get("status", "")).strip().lower() in OPEN_VALUES


def is_resolved(fm: dict) -> bool:
    return str(fm.get("status", "")).strip().lower() in RESOLVED_VALUES


def fm_date(fm: dict, *keys: str) -> str:
    """First present date field (YYYY-MM-DD), '' if none."""
    for k in keys:
        v = fm.get(k)
        if v:
            return str(v)[:10]
    return ""


def _slug(ref: str) -> str:
    """Final path segment of a ref, lowercased, .md stripped — the page's match key."""
    s = str(ref).strip().strip("/").split("/")[-1].lower()
    return s[:-3] if s.endswith(".md") else s


_DATE_IN_PATH = re.compile(r"/(\d{4})/(\d{2})/(\d{2})/")


def _date_from_path(p: Path) -> str:
    m = _DATE_IN_PATH.search(p.as_posix())
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else ""


def recent_source_slugs(v: Path, cutoff: str) -> set[str]:
    """Slugs of `source` pages dated on/after `cutoff` (YYYY-MM-DD) — the genuine
    'something happened recently' signal, unlike `last_updated` which the token-free
    importers bump on every page. Date comes from published/created/date frontmatter,
    else the YYYY/MM/DD path segments (by-date source layout)."""
    out: set[str] = set()
    for p in iter_pages(v, "sources"):
        d = fm_date(read_fm(p), "published", "created", "date", "updated") or _date_from_path(p)
        if d and d >= cutoff:
            out.add(_slug(p.name))
    return out


def entity_source_slugs(fm: dict) -> set[str]:
    """Source slugs an entity cites, from its `sources:` list (all source refs) and any
    `sources/...` entries in `related:`. Importer-only stub pages cite no sources, so this
    is what distinguishes a feed-active entity from a freshly-imported catalog stub."""
    out: set[str] = set()
    srcs = fm.get("sources")
    for ref in (srcs if isinstance(srcs, list) else [srcs] if srcs else []):
        out.add(_slug(ref))
    rel = fm.get("related")
    for ref in (rel if isinstance(rel, list) else [rel] if rel else []):
        if str(ref).strip().startswith("sources/"):
            out.add(_slug(ref))
    out.discard("")
    return out


def subject_slugs(fm: dict) -> set[str]:
    """Entity slugs a prediction's `subject` points at — the last path segment of
    each `[[entity/...]]` wikilink (or bare value), lowercased. Used to tell which
    entities already have an open prediction."""
    subj = fm.get("subject")
    vals = subj if isinstance(subj, list) else [subj]
    out = set()
    for v in vals:
        if not v:
            continue
        m = re.search(r"\[\[([^\]|#]+)", str(v))
        s = (m.group(1) if m else str(v)).strip().strip("/")
        if s:
            out.add(s.split("/")[-1].lower())
    return out


# An explicit percent sign fixes the unit even at or below one percent. The rule lives in the
# engine-level probability_lib so every extension reads a percent the same way (okengine#1119 F9).
numeric_probability = probability_lib.numeric_probability
