#!/usr/bin/env python3
"""emerging_topics.py — find stories the corpus is covering that the wiki has no hub for (okengine#1157).

Concept pages used to appear only after other pages linked to the same ``[[concepts/<slug>]]`` three
times (``select_concept_candidates.py``). A story reported under several spellings never reaches
that threshold. On one live vault, 105 sources covered "agentic offensive frameworks", including a
national CERT advisory, and no hub page existed until an operator asked.

This lane counts corpus attention instead of links:

1. Candidate terms come from source titles in the window. A term is a 1-3 word n-gram, or a single
   acronym or CamelCase name. Stopwords, dates, numbers and generic headline verbs are dropped, and
   a trailing plural ``s`` is stemmed.
2. Each candidate is counted in source titles and bodies as **distinct publishers**, never pages,
   over the recent window (7 days), the full window (30 days) and the 90 days before it.
3. A term **surges** when its recent publisher rate is ``SURGE_RATIO`` times its rate earlier in the
   window. It is **sustained** when many publishers carry it across the window. Both signals also
   require **novelty**: a term that was as common in the 90 days before the window ("http",
   "cvss") is background vocabulary, not a story.
4. Each flagged term is checked against the hub namespaces (concepts and entities by default).
   * ``missing``: no hub page.
   * ``thin``: a hub exists, but its body is under ``THIN_HUB_CHARS`` characters.
   * Terms with a substantial hub, or contained in a hub's slug or alias, are dropped.
5. A term must contain at least one **rare word**: a word in under ``RARE_TOKEN_PCT`` percent of
   background sources. Runs of everyday words ("public sector", "cloud provider") are not stories,
   however often they appear. Rarity is measured against the vault's own corpus, so the rule
   carries no domain vocabulary.

Output, regenerated whole each run:
  * ``wiki/dashboards/emerging-topics.md``: the ranked table, for humans.
  * ``wiki/dashboards/.emerging-topics.json``: the same rows, for machines.
    ``select_concept_candidates.py`` offers ``missing`` topics to concept-backfill without waiting
    for three inbound links, and the brief-coverage check reads the list as well.

Pure ``no_agent`` script: emits ``wakeAgent=false`` always. ``--as-of YYYY-MM-DD`` replays a past day.

Env: WIKI_PATH (/opt/vault) · EMERGING_AS_OF (ISO date, for replay; default today)
     EMERGING_RECENT_DAYS (7) · EMERGING_WINDOW_DAYS (30) · EMERGING_BACKGROUND_DAYS (90)
     EMERGING_SURGE_MIN_PUBLISHERS (4) · EMERGING_SURGE_RATIO (3) · EMERGING_SURGE_NOVELTY (2)
     EMERGING_SUSTAINED_MIN_PUBLISHERS (12) · EMERGING_SUSTAINED_NOVELTY (3)
     EMERGING_MIN_TITLES (2) · EMERGING_THIN_HUB_CHARS (400) · EMERGING_TOP_N (20)
     EMERGING_RARE_TOKEN_PCT (1.2) · EMERGING_HUB_WORD_MAX (3) · EMERGING_HUB_NAMESPACES (comma list; default: every wiki
     namespace except reporting and derived ones, such as sources, briefings and dashboards)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

sys.path.append(str(Path(__file__).resolve().parent))  # staged sibling libs
import generated_page  # noqa: E402 — keeps a regenerated page's id (okengine#933)

VAULT = Path(os.environ.get("WIKI_PATH", "/opt/vault"))
WIKI = VAULT / "wiki"
DASHBOARD = WIKI / "dashboards" / "emerging-topics.md"
SIDECAR = WIKI / "dashboards" / ".emerging-topics.json"


def _env_number(name: str, default, kind):
    """A tunable from the environment; a malformed value falls back to the default with a warning.

    Other lanes import this module (concept-backfill, page-quality-enrich, brief-coverage), so a
    bad ``EMERGING_*`` value must not raise at import and take them down too (okengine#1168)."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return kind(raw)
    except ValueError:
        print(f"emerging-topics: ignoring malformed {name}={raw!r}; using {default}", file=sys.stderr)
        return default


def _int(name: str, default: int) -> int:
    return _env_number(name, default, int)


def _float(name: str, default: float) -> float:
    return _env_number(name, default, float)


RECENT_DAYS = _int("EMERGING_RECENT_DAYS", 7)
WINDOW_DAYS = _int("EMERGING_WINDOW_DAYS", 30)
BACKGROUND_DAYS = _int("EMERGING_BACKGROUND_DAYS", 90)
SURGE_MIN = _int("EMERGING_SURGE_MIN_PUBLISHERS", 4)
SURGE_RATIO = _float("EMERGING_SURGE_RATIO", 3.0)
SURGE_NOVELTY = _float("EMERGING_SURGE_NOVELTY", 2.0)
SUSTAINED_MIN = _int("EMERGING_SUSTAINED_MIN_PUBLISHERS", 12)
SUSTAINED_NOVELTY = _float("EMERGING_SUSTAINED_NOVELTY", 3.0)
MIN_TITLES = _int("EMERGING_MIN_TITLES", 2)
THIN_HUB_CHARS = _int("EMERGING_THIN_HUB_CHARS", 400)
TOP_N = _int("EMERGING_TOP_N", 20)
RARE_TOKEN_PCT = _float("EMERGING_RARE_TOKEN_PCT", 1.2)
#: A rare word of a term names a hub when at most this many hub pages carry it (okengine#1166).
HUB_WORD_MAX = _int("EMERGING_HUB_WORD_MAX", 3)
#: Namespaces that hold reporting or derived views, never a topic's hub page.
NON_HUB_NAMESPACES = frozenset({"sources", "briefings", "dashboards", "raw", "operational",
                                "diagnostics", "lint", "observations"})
MAX_EVIDENCE = 5
HEAD_BYTES = 6000

STOPWORDS = frozenset("""
a an the and or of to in on for with by from at as is are was were be been it its this that these
those how what why who new over after into via about up out not no can could will may more than vs
your our their you we they he she his her them us under amid against says said report reports
update week weekly daily news
""".split())
# Headline verbs and nouns that carry no story on their own ("hackers exploit flaw").
GENERIC = frozenset("""
warns warn use uses used using breach breaches breached confirms confirm exploited exploit exploits
exploiting attack attacks attacked hackers hacker target targets targeted targeting hit hits
hitting flaw flaws vulnerability vulnerabilities patch patches patched fix fixes fixed critical
security cyber threat threats actor actors group groups gang gangs campaign campaigns servers
server data users organizations orgs global million billion thousands hundreds research
researchers
""".split())
MONTHS = frozenset("""
january february march april may june july august september october november december jan feb mar
apr jun jul aug sep sept oct nov dec
""".split())
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+-]*[A-Za-z0-9]|[A-Za-z0-9]")
_CAMEL_RE = re.compile(r"[a-z][A-Z]")
_PARTITION_RE = re.compile(r"\d{4}(?:/\d{2})?")
_FM_RE = re.compile(r"\A---\s*\n(.*?\n)---\s*(?:\n|\Z)", re.DOTALL)
# libyaml's loader when the interpreter has it: the pure-Python one was half of collecting 21k
# sources on the largest deployment (okengine#1203). Both are safe loaders.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def stem(word: str) -> str:
    """Fold a plain plural (``frameworks`` → ``framework``) so spellings count together."""
    if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "is", "us")):
        return word[:-1]
    return word


def tokens(text: str) -> list[str]:
    return [stem(word.lower()) for word in _TOKEN_RE.findall(text)]


def _dull(word: str) -> bool:
    return word in STOPWORDS or word in MONTHS or word.isdigit() or len(word) < 2


def title_terms(title: str) -> set[str]:
    """Candidate story terms in one headline."""
    raw = _TOKEN_RE.findall(title)
    low = [stem(word.lower()) for word in raw]
    out: set[str] = set()
    for original, word in zip(raw, low):
        if _dull(word) or word in GENERIC:
            continue
        acronym = original.isupper() and len(original) >= 3 and not original.isdigit()
        if acronym or _CAMEL_RE.search(original):
            out.add(word)
    for size in (2, 3):
        for start in range(len(low) - size + 1):
            gram = low[start:start + size]
            if _dull(gram[0]) or _dull(gram[-1]):
                continue
            if any(_dull(word) and word not in STOPWORDS for word in gram):
                continue
            if gram[0] in GENERIC or gram[-1] in GENERIC:
                continue
            out.add(" ".join(gram))
    return out


def parse_frontmatter(text: str) -> dict:
    match = _FM_RE.match(text)
    if not match:
        return {}
    try:
        meta = yaml.load(match.group(1), Loader=_YAML_LOADER)  # nosec B506 - SafeLoader/CSafeLoader
    except yaml.YAMLError:
        return {}
    return meta if isinstance(meta, dict) else {}


def _as_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _path_date(parts: tuple[str, ...]) -> date | None:
    """``YYYY/MM/DD`` directory partition, when the source sits in one and it is a real date."""
    for index in range(len(parts) - 2):
        year, month, day = parts[index:index + 3]
        if len(year) == 4 and year.isdigit() and month.isdigit() and day.isdigit():
            try:
                return date(int(year), int(month), int(day))
            except ValueError:
                return None
    return None


def _prunable(rel_parts: tuple[str, ...], oldest: date) -> bool:
    """A ``YYYY`` or ``YYYY/MM`` partition directory that ends before ``oldest`` holds nothing new.

    The first part must be a four-digit year: a misfiled two-digit directory (``sources/06/``) is
    scanned, not pruned as the year 6 (okengine#1168)."""
    if not _PARTITION_RE.fullmatch("/".join(rel_parts)):
        return False
    year = int(rel_parts[0])
    if len(rel_parts) == 1:
        return year < oldest.year
    month = int(rel_parts[1])
    return (year, month) < (oldest.year, oldest.month)


def _publisher(meta: dict, rel: str) -> str:
    publisher = str(meta.get("publisher") or "").strip().lower()
    if publisher:
        return publisher
    host = re.sub(r"^[a-z]+://([^/]+).*$", r"\1", str(meta.get("url") or "").strip().lower())
    return host or f"unknown:{rel}"


def _bases(namespace: str) -> list[Path]:
    """``wiki/<ns>`` plus each walk-up sub-domain's ``wiki/<sub>/<ns>`` (okengine#178)."""
    out = [WIKI / namespace]
    if WIKI.is_dir():
        for sub in sorted(WIKI.iterdir()):
            if sub.is_dir() and (sub / "schema.yaml").is_file():
                out.append(sub / namespace)
    return out


def hub_namespaces() -> list[str]:
    configured = os.environ.get("EMERGING_HUB_NAMESPACES", "")
    if configured.strip():
        return [ns.strip() for ns in configured.split(",") if ns.strip()]
    if not WIKI.is_dir():
        return []
    return sorted(
        child.name for child in WIKI.iterdir()
        if child.is_dir() and child.name not in NON_HUB_NAMESPACES
        and not child.name.startswith((".", "_")) and not (child / "schema.yaml").is_file()
    )


def _page_files(base: Path):
    for path in base.rglob("*.md"):
        if path.name == "INDEX.md" or path.name.startswith(".") \
                or any(part.startswith("_") for part in path.relative_to(base).parts):
            continue
        yield path


def collect_sources(as_of: date, extra_days: int = 0) -> list[dict]:
    """Every source dated within the window plus background, with its age, publisher and text.

    ``extra_days`` widens the scan backwards so one pass can score several earlier days."""
    oldest = as_of - timedelta(days=WINDOW_DAYS + BACKGROUND_DAYS + extra_days)
    out = []
    for base in _bases("sources"):
        if not base.is_dir():
            continue
        for root, dirs, files in os.walk(base):
            rel_root = Path(root).relative_to(base).parts
            dirs[:] = sorted(d for d in dirs
                             if not d.startswith("_") and not _prunable(rel_root + (d,), oldest))
            for name in sorted(files):
                # A dot-name (``..md``) has no stem: ``with_suffix("")`` raises on Python 3.13
                # (okengine#1168), and it is never a source page.
                if not name.endswith(".md") or name == "INDEX.md" or name.startswith("."):
                    continue
                path = Path(root) / name
                try:
                    with path.open(encoding="utf-8", errors="replace") as handle:
                        head = handle.read(HEAD_BYTES)
                except OSError:
                    continue
                meta = parse_frontmatter(head)
                day = _path_date(rel_root) or _as_date(meta.get("published") or meta.get("created"))
                if day is None or day <= oldest or day > as_of:
                    continue
                rel = path.relative_to(WIKI).with_suffix("").as_posix()
                out.append({
                    "age": (as_of - day).days,
                    "date": day.isoformat(),
                    "publisher": _publisher(meta, rel),
                    "title": str(meta.get("title") or ""),
                    "text": " " + " ".join(tokens(head)) + " ",
                    "rel": rel,
                })
    return out


def hub_index() -> tuple[dict[str, Path], set[str], dict[str, set[Path]]]:
    """``(exact, covered, word_hubs)``: hub pages by normalized name, every 1-3 word run inside a
    hub name, and for each word the hub pages whose name carries it (kept only up to
    ``HUB_WORD_MAX + 1`` pages: a word on more hubs than that names none of them).

    Names are slugs, plus concept titles and aliases (concepts are few; entity heads are not read).
    """
    exact: dict[str, Path] = {}
    covered: set[str] = set()
    word_hubs: dict[str, set[Path]] = {}

    def add(name: str, path: Path) -> None:
        # A slug's hyphens may separate words (``akira-ransomware``) or belong to one token
        # (``cve-2026-142748``); index both readings.
        for words in (tokens(name), tokens(name.replace("-", " "))):
            if not words:
                continue
            exact.setdefault(" ".join(words), path)
            for word in words:
                pages = word_hubs.setdefault(word, set())
                if len(pages) <= HUB_WORD_MAX:
                    pages.add(path)
            for size in (1, 2, 3):
                for start in range(len(words) - size + 1):
                    covered.add(" ".join(words[start:start + size]))

    for namespace in hub_namespaces():
        for base in _bases(namespace):
            if not base.is_dir():
                continue
            for path in _page_files(base):
                add(path.stem, path)
                if namespace != "concepts":
                    continue
                try:
                    meta = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace")[:HEAD_BYTES])
                except OSError:
                    continue
                aliases = meta.get("aliases") or []
                names = [meta.get("title"), *(aliases if isinstance(aliases, list) else [aliases])]
                for name in names:
                    if name:
                        add(str(name), path)
    return exact, covered, word_hubs


def body_chars(path: Path) -> int:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    match = _FM_RE.match(text)
    body = text[match.end():] if match else text
    return len(re.sub(r"\s+", "", body))


def _hub_claims(path: Path, word: str, evidence: set[str]) -> bool:
    """The hub page lists ``word`` as its name or an alias, or cites one of the term's sources."""
    try:
        meta = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace")[:HEAD_BYTES])
    except OSError:
        return False
    aliases = meta.get("aliases") or []
    names = [meta.get("name"), meta.get("title"), *(aliases if isinstance(aliases, list) else [aliases])]
    if any(name and tokens(str(name)) == [word] for name in names):
        return True
    cited = meta.get("sources") or []
    cited = cited if isinstance(cited, list) else [cited]
    return any(isinstance(rel, str) and Path(rel).name.removesuffix(".md") in evidence for rel in cited)


def hub_status(term: str, exact: dict[str, Path], covered: set[str],
               is_rare=lambda _word: True, word_hubs: dict[str, set[Path]] | None = None,
               evidence=()) -> tuple[str, Path | None]:
    """``hub`` / ``thin`` for a page named after the term, ``covered`` when the term is about a hub
    or sits inside a hub's name, else ``missing``.

    A term that extends a distinctive hub name ("artex intrusion", around the ``artex`` page) is that
    hub's story, and the hub's own row carries it. A common word does not make a hub of a longer
    term: "microsoft iis" is its own story even though a ``microsoft`` page exists.

    Rare words that only a few hub names carry (``HUB_WORD_MAX``) also name the story's hub when
    that hub carries every rare word of a term with two or more of them, or when the hub lists the
    word as its name or alias, or cites one of the term's ``evidence`` sources ("micollab and
    mivoice" beside the ``mitel-micollab`` product page) (okengine#1166). A term with one rare word
    needs that claim (okengine#1207). A rare word shared by many hubs ("iis", "agentic") names none
    of them.
    """
    path = exact.get(term)
    if path is not None:
        return ("thin" if body_chars(path) < THIN_HUB_CHARS else "hub"), path
    words = term.split()
    for size in range(len(words) - 1, 0, -1):
        for start in range(len(words) - size + 1):
            run = words[start:start + size]
            if " ".join(run) in exact and all(is_rare(word) for word in run):
                return "covered", None
    if term in covered:
        return "covered", None
    rare = [word for word in words if not _dull(word) and is_rare(word)]
    hubs = {word: (word_hubs or {}).get(word, set()) for word in rare}
    distinctive = {word: pages for word, pages in hubs.items() if len(pages) <= HUB_WORD_MAX}
    # Two or more rare words that the same few hubs carry name that hub. A single rare word does
    # not: "fake blockchain" is not the story of a "Blockchain C2 Infrastructure" concept, so a
    # one-rare-word term needs the hub to claim the word or cite the term's sources (okengine#1207).
    if len(rare) > 1 and all(word in distinctive for word in rare):
        shared = set.intersection(*distinctive.values())
        if shared:
            return "covered", min(shared)
    names = {Path(rel).name for rel in evidence}
    for word, pages in sorted(distinctive.items()):
        for path in sorted(pages):
            if _hub_claims(path, word, names):
                return "covered", path
    return "missing", None


def score(as_of: date, sources: list[dict] | None = None) -> list[dict]:
    """Every flagged story term as of ``as_of``, with its hub status (``hub``, ``thin``,
    ``covered`` or ``missing``), before stories are merged. ``sources`` may be passed in to score
    several days from one corpus scan; it must cover the window and background before ``as_of``."""
    if sources is None:
        sources = collect_sources(as_of)
    sources = [dict(source, age=(as_of - date.fromisoformat(source["date"])).days)
               for source in sources]
    sources = [source for source in sources
               if 0 <= source["age"] < WINDOW_DAYS + BACKGROUND_DAYS]
    title_counts: dict[str, int] = defaultdict(int)
    for source in sources:
        if source["age"] < WINDOW_DAYS:
            for term in title_terms(source["title"]):
                title_counts[term] += 1
    candidates = [term for term, count in title_counts.items() if count >= MIN_TITLES]

    recent, earlier, background = (defaultdict(set) for _ in range(3))
    background_df: dict[str, int] = defaultdict(int)
    background_docs = 0
    evidence: dict[str, list[tuple[str, str]]] = defaultdict(list)
    wanted = set(candidates)
    for source in sources:
        text = source["text"]
        if source["age"] < RECENT_DAYS:
            bucket = recent
        elif source["age"] < WINDOW_DAYS:
            bucket = earlier
        else:
            bucket = background
            background_docs += 1
            for word in set(text.split()):
                background_df[word] += 1
        # A term occurs in a source exactly when it is one of the source's 1-3 word runs: text is
        # space-joined tokens and a term never spans more than three. Testing each run against the
        # candidate set replaces a substring scan of every candidate over every source, which took
        # 234 s of a 257 s scoring on the largest deployment (okengine#1203).
        for term in _runs(text.split()) & wanted:
            bucket[term].add(source["publisher"])
            if bucket is not background:
                evidence[term].append((source["date"], source["rel"]))

    def is_rare(word: str) -> bool:
        return _has_rare_word(word, background_df, background_docs)

    exact, covered, word_hubs = hub_index()
    rows = []
    for term in candidates:
        window = recent[term] | earlier[term]  # never empty: the term came from a window title
        recent_rate = len(recent[term]) / RECENT_DAYS
        earlier_rate = (len(earlier[term]) + 1) / max(1, WINDOW_DAYS - RECENT_DAYS)
        ratio = recent_rate / earlier_rate
        novelty = (len(window) / WINDOW_DAYS) / ((len(background[term]) + 1) / max(1, BACKGROUND_DAYS))
        signals = []
        if len(recent[term]) >= SURGE_MIN and ratio >= SURGE_RATIO and novelty >= SURGE_NOVELTY:
            signals.append("surge")
        if len(window) >= SUSTAINED_MIN and novelty >= SUSTAINED_NOVELTY:
            signals.append("sustained")
        if not signals or not _has_rare_word(term, background_df, background_docs):
            continue
        status, hub_path = hub_status(term, exact, covered, is_rare, word_hubs,
                                      [rel for _day, rel in evidence[term]])
        rows.append({
            "term": term,
            "slug": re.sub(r"[^a-z0-9]+", "-", term).strip("-"),
            "signals": signals,
            "hub": status,
            "hub_path": hub_path.relative_to(WIKI).with_suffix("").as_posix() if hub_path else None,
            "publishers_recent": len(recent[term]),
            "publishers_window": len(window),
            "publishers_background": len(background[term]),
            "surge_ratio": round(ratio, 1),
            "novelty": round(novelty, 1),
            "publishers": sorted(window),
            "sources": [rel for _day, rel in sorted(set(evidence[term]), reverse=True)[:MAX_EVIDENCE]],
            "rare_words": sum(is_rare(word) for word in term.split()),
        })
    return rows


def _runs(words: list[str], longest: int = 3) -> set[str]:
    """Every run of 1 to ``longest`` consecutive words, space-joined."""
    return {" ".join(gram) for size in range(longest)
            for gram in zip(*(words[offset:] for offset in range(size + 1)))}


def _finish(rows: list[dict], key) -> list[dict]:
    merged = _merge_stories(rows)
    for row in merged:
        row.pop("rare_words", None)
    return sorted(merged, key=key)


def detect(as_of: date, sources: list[dict] | None = None) -> list[dict]:
    """Stories with no hub page or a thin one, most-covered first (the dashboard and sidecar)."""
    rows = [row for row in score(as_of, sources) if row["hub"] in ("missing", "thin")]
    return _finish(rows, lambda row: (-row["publishers_window"], -row["publishers_recent"],
                                      row["term"]))[:TOP_N]


def top_stories(as_of: date, limit: int, sources: list[dict] | None = None) -> list[dict]:
    """The period's biggest stories whatever their hub status, most recent attention first.

    A term that merely sits inside a hub's name (``covered`` with no ``hub_path``) is left out:
    the hub's own term carries that story when it is flagged. A term resolved to a hub through a
    rare word (``covered`` with a ``hub_path``) may have no such row, so it stays, and brief
    coverage checks it against that hub (okengine#1207)."""
    rows = [row for row in score(as_of, sources)
            if row["hub"] in ("hub", "thin", "missing") or row["hub_path"]]
    return _finish(rows, lambda row: (-row["publishers_recent"], -row["publishers_window"],
                                      row["term"]))[:limit]


def _has_rare_word(term: str, background_df: dict[str, int], background_docs: int) -> bool:
    """At least one word of ``term`` is in under ``RARE_TOKEN_PCT`` percent of background sources."""
    if background_docs == 0:
        return True
    return any(100 * background_df.get(word, 0) / background_docs < RARE_TOKEN_PCT
               for word in term.split())


def _merge_stories(rows: list[dict]) -> list[dict]:
    """Keep one term per story.

    Two flagged terms are one story when they share a word and most of the second's publishers
    also carry the first ("offensive framework reach" beside "agentic offensive framework"). The
    term kept has the most rare words, then the most publishers, then the fewest characters.
    """
    kept: list[dict] = []
    for row in sorted(rows, key=lambda r: (-r["rare_words"], -r["publishers_window"],
                                           len(r["term"]), r["term"])):
        mine, words = set(row["publishers"]), set(row["term"].split())
        same_story = any(
            words & set(other["term"].split())
            and len(mine & set(other["publishers"])) >= 0.7 * len(mine)
            for other in kept
        )
        if not same_story:
            kept.append(row)
    return kept


def render(rows: list[dict], as_of: date) -> str:
    lines = [
        "---",
        "type: dashboard",
        "title: Emerging topics",
        f"updated: {as_of.isoformat()}",
        "generated_by: emerging_topics.py",
        "---",
        "",
        "# Emerging topics",
        "",
        f"Stories the corpus covers that have **no hub page** or only a **thin** one, as of "
        f"{as_of.isoformat()}. Publishers are counted distinct, over the last {RECENT_DAYS} and "
        f"{WINDOW_DAYS} days, against the {BACKGROUND_DAYS} days before. Missing topics are offered "
        "to concept-backfill. Thin hubs need enrichment.",
        "",
    ]
    if not rows:
        lines += ["No surging or sustained topic lacks a hub.", ""]
        return "\n".join(lines)
    lines += [
        "| topic | hub | signal | publishers 7d | publishers 30d | prior 90d | newest sources |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        hub = f"thin: [[{row['hub_path']}]]" if row["hub"] == "thin" else "missing"
        links = ", ".join(f"[[{rel}]]" for rel in row["sources"][:3])
        lines.append(
            f"| {row['term']} | {hub} | {' + '.join(row['signals'])} | {row['publishers_recent']} | "
            f"{row['publishers_window']} | {row['publishers_background']} | {links} |"
        )
    lines.append("")
    return "\n".join(lines)


def write_sidecar(rows: list[dict], as_of: date, path: Path = SIDECAR) -> None:
    payload = {
        "api": 1,
        "as_of": as_of.isoformat(),
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "topics": rows,
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_sidecar(path: Path, today: date, max_age_days: int = 3) -> list[dict]:
    """Topics from a fresh sidecar, or ``[]`` when it is absent, malformed or stale."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict) or payload.get("api") != 1:
        return []
    as_of = _as_date(payload.get("as_of"))
    if as_of is None or (today - as_of).days > max_age_days:
        return []
    topics = payload.get("topics")
    return [topic for topic in topics if isinstance(topic, dict)] if isinstance(topics, list) else []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Flag stories the corpus covers without a hub page.")
    parser.add_argument("--as-of", help="replay as of this ISO date (default: EMERGING_AS_OF or today)")
    args = parser.parse_args(argv)
    as_of = (_as_date(args.as_of or os.environ.get("EMERGING_AS_OF") or date.today().isoformat())
             or date.today())
    began = time.monotonic()
    sources = collect_sources(as_of)
    collected = time.monotonic()
    rows = detect(as_of, sources)
    scored = time.monotonic()
    DASHBOARD.parent.mkdir(parents=True, exist_ok=True)
    generated_page.write(DASHBOARD, render(rows, as_of))
    write_sidecar(rows, as_of)
    missing = sum(row["hub"] == "missing" for row in rows)
    print(f"emerging-topics: {len(rows)} topic(s) as of {as_of} "
          f"({missing} without a hub, {len(rows) - missing} thin) -> dashboards/emerging-topics.md")
    # One run is one corpus scan plus one date's scoring and cannot checkpoint, so the cron def
    # declares its timeout; these times show how close a deployment runs to it (okengine#1169).
    print(f"  timing: collect {collected - began:.1f}s ({len(sources)} sources), "
          f"score {scored - collected:.1f}s")
    for row in rows:
        print(f"  - {row['term']}: {row['hub']}, {'+'.join(row['signals'])}, "
              f"{row['publishers_window']} publishers/{WINDOW_DAYS}d")
    print(json.dumps({"wakeAgent": False}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
