"""Shared helpers for okengine.competitive-analytics (okengine#146).

The competitor watchlist + segment/axis definitions are PACK/OPERATOR config (WATCHLIST_PATH) —
the extension ships ZERO competitor seeds. Generic over any vault: a "segment" is a set of entity
slugs to compare on two axes; the quadrant/battle-card/acquirer-signal MATH is the public adoption
layer, the watchlist is the private edge. Acceptance: runs unchanged on any pack that supplies a
watchlist (okpack-fintech, …).
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import yaml

VAULT = Path(os.environ.get("WIKI_PATH", "/opt/vault"))
WIKI = VAULT / "wiki"
_FM = re.compile(r"\A---\s*\n(.*?)\n---", re.S)


def is_tombstoned(fm) -> bool:
    """The engine-wide spelling of "retired", identical to okf_migrate.is_tombstoned (pinned by
    test). A retired page keeps its file, so a scanner must skip it explicitly."""
    return isinstance(fm, dict) and str(fm.get("status") or "").strip().lower() == "tombstoned"


def read_frontmatter(path: Path) -> dict:
    """The page's frontmatter mapping; {} when absent, unreadable or not a mapping."""
    try:
        m = _FM.search(path.read_text(errors="replace"))
        fm = yaml.safe_load(m.group(1)) if m else {}
    except Exception:
        return {}
    return fm if isinstance(fm, dict) else {}


# Spelled out, not built from the lane name: the config-env gate (tests/extensions/test_config_env.py)
# finds each config key's runtime read by its literal variable name.
_SEGMENTS_PER_RUN_ENV = {
    "battle_card": ("BATTLE_CARD_SEGMENTS_PER_RUN",
                    "OKENGINE_COMPETITIVE_ANALYTICS_BATTLE_CARD_SEGMENTS_PER_RUN"),
    "quadrant": ("QUADRANT_SEGMENTS_PER_RUN", "OKENGINE_COMPETITIVE_ANALYTICS_QUADRANT_SEGMENTS_PER_RUN"),
}


def segments_per_run(default: int = 3, lane: str = "battle_card") -> int:
    """How many segments one run of `lane` takes on (config <lane>_segments_per_run).

    One run has a fixed iteration budget. A six-segment watchlist exhausted twelve iterations
    gathering evidence: battle cards wrote nothing two weeks running, and quadrants rewrote one
    segment a week while the others went stale for weeks. Three segments fit. A value < 1 or an
    unparsable one falls back to the default."""
    short, canonical = _SEGMENTS_PER_RUN_ENV[lane]
    raw = os.environ.get(short, os.environ.get(canonical, "")).strip()
    try:
        n = int(raw)
    except ValueError:
        return default
    return n if n >= 1 else default


def dashboard_updated(path: Path) -> str:
    """Sortable last-written stamp of a generated dashboard; '' when the page is missing,
    retired or unstamped, so those sort first (they are the most due)."""
    if not path.is_file():
        return ""
    fm = read_frontmatter(path)
    if is_tombstoned(fm):
        return ""
    for key in ("last_updated", "updated"):
        if fm.get(key):
            return str(fm[key])
    return ""


def segments_due(segments: dict, kind: str, limit: int) -> tuple[list[str], list[str]]:
    """Split watchlist segments into (due this run, deferred): missing or retired dashboards
    first, then the stalest, ties in watchlist order. `kind` names the dashboard family
    (dashboards/competitive/<kind>-<segment>.md)."""
    order = {seg: i for i, seg in enumerate(segments)}
    ranked = sorted(segments, key=lambda seg: (
        dashboard_updated(WIKI / "dashboards" / "competitive" / f"{kind}-{seg}.md"), order[seg]))
    return ranked[:limit], ranked[limit:]


def watchlist_path() -> Path:
    """WATCHLIST_PATH env (operator/pack config) wins; else the pack default under the vault.
    The extension SHIPS NO watchlist — an absent file just means 'no segments to analyse'."""
    p = os.environ.get(
        "WATCHLIST_PATH",
        os.environ.get("OKENGINE_COMPETITIVE_ANALYTICS_WATCHLIST_PATH", ""),
    ).strip()
    return Path(p) if p else (VAULT / "config" / "competitive-watchlist.yaml")


def read_watchlist() -> dict:
    p = watchlist_path()
    if not p.is_file():
        return {}
    try:
        return yaml.safe_load(p.read_text(errors="replace")) or {}
    except Exception:
        return {}


def home_entity(wl: dict) -> str:
    """The watchlist's `home` company (its entity slug), or '' when unset. Every segment is defined
    relative to it, so the quadrant and battle-card digests carry it as the reference point."""
    home = wl.get("home") if isinstance(wl, dict) else None
    return home.strip() if isinstance(home, str) else ""


def home_digest(home: str, max_activity: int = 3) -> list[str]:
    """Digest lines for the home company: its page and recent activity, or the gap when the vault
    has no page for it yet (it cannot be placed without evidence). [] without a home company."""
    if not home:
        return []
    s = entity_summary(home, max_activity=max_activity)
    if not s["found"]:
        return [f"## home company `{home}` — NO entity page yet (note the gap; don't place it)", ""]
    lines = [f"## home company `[[entities/{s['slug']}]]` ({s.get('type')}) updated={s.get('updated')}"]
    lines += [f"      · {a}" for a in s["activity"]]
    return lines + [""]


def _entity_file(slug: str) -> Path | None:
    stem = slug.split("/")[-1]
    direct = WIKI / "entities" / f"{slug}.md"
    if direct.is_file():
        return direct
    shard = WIKI / "entities" / stem[0:1] / f"{stem}.md"
    if shard.is_file():
        return shard
    edir = WIKI / "entities"
    if edir.is_dir():
        for p in edir.rglob(f"{stem}.md"):
            return p
    return None


def entity_summary(slug: str, max_activity: int = 3) -> dict:
    """Frontmatter + the first few activity bullets for a competitor entity — the data the agent
    positions on the quadrant. `found: False` when the watchlist names an entity not yet in the vault."""
    p = _entity_file(slug)
    if p is None:
        return {"slug": slug, "found": False}
    txt = p.read_text(errors="replace")
    fm: dict = {}
    m = _FM.search(txt)
    if m:
        try:
            fm = yaml.safe_load(m.group(1)) or {}
        except Exception:
            fm = {}
    body = txt[m.end():] if m else txt   # frontmatter lists (aliases, tags) are not activity
    activity = [a.strip()[:120] for a in re.findall(r"^[-*]\s+(.+)$", body, re.M)][:max_activity]
    rel = p.relative_to(WIKI / "entities").with_suffix("").as_posix()
    updated = fm.get("updated") or fm.get("last_updated")
    return {
        "slug": rel, "found": True, "type": fm.get("type"),
        "title": fm.get("title", slug), "updated": str(updated) if updated is not None else None,
        "activity": activity,
    }
