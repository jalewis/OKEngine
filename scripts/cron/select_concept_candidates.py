#!/usr/bin/env python3
"""Wake-gate + digest builder for the concept-backfill cron.

Walks `wiki/` for `[[concepts/X]]` wikilinks where `wiki/concepts/X.md`
does NOT exist. Ranks the missing concepts by inbound-link count.
Emits the top N (default 10) along with up to 5 citing sources per
concept so the agent has context to write the page.

Wakes the agent only when at least `MIN_INBOUND_TO_FIRE` (default 3)
inbound references exist for the top missing concept — prevents firing
on noise like one-off speculative wikilinks.

Emerging topics (okengine#1157): a story reported under several spellings
never collects three links to one slug. `emerging_topics.py` counts corpus
attention instead and writes `wiki/dashboards/.emerging-topics.json`; each
topic there with no hub page is offered first, with its newest sources as
the citing evidence, without the inbound-link gate. They hold at most
``CONCEPT_BACKFILL_MAX_EMERGING`` slots of a batch (default: half), so wikilinked
concepts keep moving, and a topic the completed ledger records as out of scope
(skipped) or a duplicate is not offered again (okengine#1165).
"""
from __future__ import annotations

import os
import re
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import okf_migrate  # noqa: E402  — same physical-path contract as the MCP writer
from evidence_redaction import redact  # noqa: E402
from selection_manifest import write_selection_manifest  # noqa: E402
from emerging_topics import NON_HUB_NAMESPACES, load_sidecar  # noqa: E402
import id_index  # noqa: E402
import id_lib  # noqa: E402

VAULT = Path(os.environ.get("WIKI_PATH", "/opt/vault"))
# Hermes caps this lane at six iterations. Qwen commonly performs one governed
# write per turn, so reserve the sixth turn for the terminal receipt.
N = int(os.environ.get("CONCEPT_BACKFILL_BATCH_SIZE", "5"))
MAX_EMERGING = int(os.environ.get("CONCEPT_BACKFILL_MAX_EMERGING", str(max(1, N // 2))))
MIN_INBOUND_TO_FIRE = int(os.environ.get("CONCEPT_BACKFILL_MIN_INBOUND", "3"))
MAX_CITING_SOURCES = int(os.environ.get("CONCEPT_BACKFILL_MAX_CITING", "5"))
MAX_CITING_BYTES = int(os.environ.get("CONCEPT_BACKFILL_MAX_CITING_BYTES", "4000"))
CONTROLLED_TARGET = os.environ.get("CONCEPT_BACKFILL_TARGET", "").strip().strip("/")
EMERGING_SIDECAR = VAULT / "wiki" / "dashboards" / ".emerging-topics.json"
SELECTION_MANIFEST = Path(os.environ.get(
    "OKENGINE_SELECTION_MANIFEST",
    str(Path(os.environ.get("HERMES_HOME", str(VAULT / ".hermes-data")))
        / "cron-plus" / "selections" / "concept-backfill.json"),
))
#: Dispositions after which an emerging topic is not offered again: the agent judged it out of
#: the concept category, or a duplicate of an existing page, and the sidecar would otherwise
#: re-offer it daily. These are exactly the terminal decisions cron-plus persists to the
#: completed ledger (``_record_terminal_items``: canonical ``duplicate`` and
#: ``rejected-out-of-scope``, stored as written, so the legacy ``skipped`` too). Retryable
#: dispositions (insufficient-evidence, deferred, failed) never reach the ledger.
DECLINED = frozenset({"skipped", "rejected-out-of-scope", "duplicate"})

#: A candidate whose words keep their capitals in at least this share of its mid-sentence uses in
#: its own evidence, over at least ``PROPER_NAME_MIN_USES`` uses, names a product, organization or
#: operation ("FortiWeb", "Microsoft IIS", "Operation Dystopia"), not a category (okengine#1204).
PROPER_NAME_SHARE = float(os.environ.get("CONCEPT_BACKFILL_PROPER_NAME_SHARE", "0.8"))
PROPER_NAME_MIN_USES = int(os.environ.get("CONCEPT_BACKFILL_PROPER_NAME_MIN_USES", "2"))
#: Evidence files read per candidate for that test (a linked concept can have hundreds of citers).
PROPER_NAME_MAX_FILES = 12
#: Short words a proper name leaves in lowercase ("MiCollab and MiVoice").
_NAME_JOINERS = frozenset({"a", "an", "and", "at", "by", "de", "for", "in", "of", "on", "or", "the", "to"})
_FRONTMATTER = re.compile(r"\A---\s*\n.*?\n---\s*(?:\n|\Z)", re.DOTALL)
_SENTENCE_END = tuple(".!?:;\"'(*-|>")

# [[concepts/something]] or [[concepts/something|alias]] — capture the slug after concepts/
WIKILINK_RE = re.compile(r"\[\[concepts/([^\]\|#]+)(?:\|[^\]]+)?(?:#[^\]]+)?\]\]")
_QUALIFICATION_FIXTURE = re.compile(
    r"(?:^|/)qwen-(?:final|qualification|readiness|page-quality)",
    re.IGNORECASE,
)


def list_existing_concepts() -> set[str]:
    """Existing concept slugs in BOTH the hierarchical (``t/example-topic``) and
    bare-stem (``example-topic``) forms, so a wikilink in either form is matched.

    Concepts are sharded by-letter (``wiki/concepts/<letter>/<slug>.md``) after
    the OKF hierarchical migration, so this MUST recurse — a flat ``glob('*.md')``
    finds only ``INDEX.md`` and reports every existing concept as "missing"
    (which would flood the concept-backfill lane)."""
    cdir = VAULT / "wiki" / "concepts"
    if not cdir.is_dir():
        return set()
    out = set()
    for p in cdir.rglob("*.md"):
        if p.name.startswith("_") or p.name == "INDEX.md":
            continue
        out.add(p.relative_to(cdir).with_suffix("").as_posix())  # t/example-topic
        out.add(p.stem)                                          # example-topic
    return out


def scan_wikilinks() -> dict[str, list[Path]]:
    """Return {concept_slug: [paths_referencing_it, ...]}."""
    refs: dict[str, set[Path]] = defaultdict(set)
    wiki_dir = VAULT / "wiki"
    if not wiki_dir.is_dir():
        return {}
    # Skip the lint reports and dashboards — they enumerate broken links
    # and would inflate counts without representing real usage.
    for p in wiki_dir.rglob("*.md"):
        if "/lint-" in p.as_posix() or "/dashboards/" in p.as_posix():
            continue
        try:
            txt = p.read_text(errors="replace")
        except OSError:
            continue
        for m in WIKILINK_RE.finditer(txt):
            slug = m.group(1).strip().rstrip("/")
            # Live qualification used to write synthetic controls into deployed
            # corpora. Historical briefs may retain prose links after fixture
            # cleanup; those must not recreate test concepts in production. An
            # explicitly scoped target is the sole exception, allowing an
            # ephemeral qualification run to prove this lane before cleanup.
            controlled = (
                bool(CONTROLLED_TARGET)
                and slug.split("/")[-1] == CONTROLLED_TARGET.split("/")[-1]
            )
            if slug and (controlled or not _QUALIFICATION_FIXTURE.search(slug)):
                refs[slug].add(p)
    return {k: sorted(v) for k, v in refs.items()}


def is_missing(reference: str, existing: set[str]) -> bool:
    """No concept page carries this reference's slug.

    A link can name the right concept under the wrong shard (``concepts/i/prompt-injection`` for
    ``concepts/p/r/prompt-injection``). The page identity is the final slug, as in
    ``canonical_concept_key``; comparing the raw reference re-offered existing pages to the agent
    every run (okengine#1165)."""
    return reference.strip("/").split("/")[-1] not in existing


def named_elsewhere() -> set[str]:
    """Slugs of pages outside the concepts namespace (an entity, a trend, a tool...). A reference
    with one of these slugs is that page's subject, not a missing concept (okengine#1204:
    ``concepts/d/l/dll-sideloading`` was offered while ``entities/d/l/dll-sideloading`` existed).
    The namespaces are emerging topics' hub namespaces (``EMERGING_HUB_NAMESPACES``, else every
    content namespace), in the vault and each walk-up sub-domain. Only file names are read:
    entity heads are too many to parse every run."""
    wiki = VAULT / "wiki"
    if not wiki.is_dir():
        return set()
    roots = [wiki] + [sub for sub in sorted(wiki.iterdir())
                      if sub.is_dir() and (sub / "schema.yaml").is_file()]
    configured = [ns.strip() for ns in os.environ.get("EMERGING_HUB_NAMESPACES", "").split(",")
                  if ns.strip()]
    out: set[str] = set()
    for root in roots:
        namespaces = configured or [
            child.name for child in sorted(root.iterdir())
            if child.is_dir() and child.name not in NON_HUB_NAMESPACES
            and not child.name.startswith((".", "_")) and not (child / "schema.yaml").is_file()]
        for namespace in namespaces:
            if namespace == "concepts" or not (root / namespace).is_dir():
                continue
            base = root / namespace
            out.update(path.stem for path in base.rglob("*.md")
                       if path.name != "INDEX.md" and not path.name.startswith(".")
                       and not any(part.startswith("_") for part in path.relative_to(base).parts))
    return out


def entity_names() -> set[str]:
    """Normalized names and aliases of live entity pages, from the persisted id-index (refreshed
    every six hours; absent → none). An entity of any type that already carries the name — a
    product filed as ``tool`` through the pack's ``product``/``software`` type aliases, a vendor as
    ``publisher``, a company as ``identity`` — is that subject's page, so the name is not a missing
    concept (okengine#1204)."""
    index = id_index.load()
    if index is None:
        return set()
    return set(index.name_to_rels) | set(index.alias_to_rels)


def names_an_entity(reference: str, names: set[str]) -> bool:
    return id_lib.normalize_key(reference.strip("/").split("/")[-1]) in names


def _name_uses(words: list[str], paths: list[Path]) -> tuple[int, int]:
    """``(capitalized, lowercase)`` mid-sentence uses of the words in the body of ``paths``.

    A use counts as capitalized when every word but a joiner carries a capital letter. Headings
    and frontmatter are skipped (headlines are title-cased whatever they name), and a use that
    starts a sentence with only its first letter capitalized says nothing either way."""
    if not words:
        return 0, 0
    pattern = re.compile(r"(?<![\w.])" + r"[\s.\-_]+".join(re.escape(word) for word in words)
                         + r"(?![\w])", re.IGNORECASE)
    capitalized = lowercase = 0
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in _FRONTMATTER.sub("", text).splitlines():
            if line.lstrip().startswith("#"):
                continue
            for match in pattern.finditer(line):
                used = match.group(0)
                parts = [part for part in re.split(r"[\s.\-_]+", used) if part]
                if all(part.islower() or part.isdigit() for part in parts):
                    lowercase += 1
                    continue
                before = line[:match.start()].rstrip()
                if (not before or before.endswith(_SENTENCE_END)) and not any(
                        ch.isupper() for ch in used[1:]):
                    continue
                if all(part.lower() in _NAME_JOINERS or part.isdigit()
                       or any(ch.isupper() for ch in part) for part in parts):
                    capitalized += 1
                else:
                    lowercase += 1
    return capitalized, lowercase


def is_proper_name(term: str, paths: list[Path]) -> bool:
    """The term's evidence writes it as a name, not as a category (see ``PROPER_NAME_SHARE``)."""
    words = [word for word in re.split(r"[\s.\-_]+", term.strip().lower()) if word]
    capitalized, lowercase = _name_uses(words, paths[:PROPER_NAME_MAX_FILES])
    return (capitalized >= PROPER_NAME_MIN_USES
            and capitalized >= PROPER_NAME_SHARE * (capitalized + lowercase))


def declined_keys(path: Path | None = None) -> set[str]:
    """Keys the completed ledger records as declined; a missing or malformed ledger declines none."""
    if path is None:
        path = SELECTION_MANIFEST.with_name(SELECTION_MANIFEST.stem + ".completed.json")
    try:
        ledger = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(ledger, dict):
        return set()
    return {key for key, record in ledger.items()
            if isinstance(record, dict) and record.get("disposition") in DECLINED}


def canonical_concept_key(reference: str) -> str:
    """Physical key for a missing logical concept reference.

    References may be bare (``concepts/foo``) or already carry the first-letter
    shard (``concepts/f/foo``).  The page identity is the final slug in either
    form; ``write_key`` then applies the live schema and any active reshard.
    """
    slug = reference.strip("/").split("/")[-1]
    return okf_migrate.write_key(VAULT, "concepts", slug, {"type": "concept"})


def emerging_candidates(existing: set[str], today=None) -> list[tuple[str, list[Path]]]:
    """Hub-less topics from a fresh emerging-topics sidecar, as ``(slug, citing source paths)``."""
    from datetime import date
    out = []
    for topic in load_sidecar(EMERGING_SIDECAR, today or date.today()):
        slug = str(topic.get("slug") or "").strip().strip("/")
        if topic.get("hub") != "missing" or not slug or slug in existing:
            continue
        if _QUALIFICATION_FIXTURE.search(slug):
            continue
        paths = [VAULT / "wiki" / f"{rel}.md" for rel in topic.get("sources") or []
                 if isinstance(rel, str)]
        paths = [path for path in paths if path.is_file()]
        if paths:
            out.append((slug, paths))
    return out


def main() -> int:
    existing = list_existing_concepts()
    elsewhere = named_elsewhere()
    entities = entity_names()
    refs = scan_wikilinks()
    missing = [(slug, paths) for slug, paths in refs.items()
               if is_missing(slug, existing) and is_missing(slug, elsewhere)
               and not names_an_entity(slug, entities)]
    missing.sort(key=lambda t: (-len(t[1]), t[0]))
    declined = declined_keys()
    emerging = [item for item in emerging_candidates(existing)
                if canonical_concept_key(item[0]) not in declined and is_missing(item[0], elsewhere)
                and not names_an_entity(item[0], entities)]
    emerging_slugs = {slug for slug, _paths in emerging}
    linked = [item for item in missing if item[0] not in emerging_slugs]
    # Emerging topics lead but hold at most MAX_EMERGING slots; the rest only fill what the
    # wikilinked queue leaves empty (okengine#1165).
    missing = emerging[:MAX_EMERGING] + linked + emerging[MAX_EMERGING:]
    if CONTROLLED_TARGET:
        missing = [
            item for item in missing
            if item[0] == CONTROLLED_TARGET
            or item[0].split("/")[-1] == CONTROLLED_TARGET.split("/")[-1]
        ]

    print("=== concept-backfill wake-gate ===")
    print(f"  vault: {VAULT}")
    print(f"  existing concept pages: {len(existing)}")
    print(f"  unique concept wikilinks total: {len(refs)}")
    print(f"  missing concept pages: {len(missing)}")
    print(f"  emerging topics without a hub: {len(emerging)}")
    if CONTROLLED_TARGET:
        print(f"  controlled target: {CONTROLLED_TARGET}")

    if not missing:
        write_selection_manifest([], SELECTION_MANIFEST)
        print("  → SKIP: every wikilinked concept has a target page")
        print(json.dumps({"wakeAgent": False}))
        return 0

    top_inbound = max((len(paths) for slug, paths in missing if slug not in emerging_slugs),
                      default=0)
    if top_inbound < MIN_INBOUND_TO_FIRE and not any(slug in emerging_slugs for slug, _p in missing):
        write_selection_manifest([], SELECTION_MANIFEST)
        print(f"  → SKIP: top missing concept has only {top_inbound} inbound refs (threshold: {MIN_INBOUND_TO_FIRE})")
        print(json.dumps({"wakeAgent": False}))
        return 0
    if top_inbound < MIN_INBOUND_TO_FIRE:
        # The run fires only because of emerging topics: a link below the threshold would not
        # have fired it, so it does not take the slots the cap leaves (okengine#1207).
        missing = [item for item in missing if item[0] in emerging_slugs]

    # Bare and already-sharded links can describe the same logical concept.
    # Deduplicate after physical-key canonicalization so the selection manifest
    # and terminal receipt never contain duplicate item keys.
    chosen = []
    selected = []
    named: list[str] = []
    seen_keys: set[str] = set()
    for item in missing:
        key = canonical_concept_key(item[0])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        # A product, organization or operation is an entity's subject, not a concept, whatever
        # the model would decide from the prompt sentence (okengine#1204).
        if is_proper_name(item[0], item[1]):
            named.append(item[0])
            continue
        chosen.append(item)
        selected.append(key)
        if len(chosen) >= N:
            break
    if named:
        print(f"  named products, organizations or operations left to the entity lanes: {', '.join(named)}")
    if not chosen:
        write_selection_manifest([], SELECTION_MANIFEST)
        print("  → SKIP: every candidate names a product, organization or operation")
        print(json.dumps({"wakeAgent": False}))
        return 0
    manifest = write_selection_manifest(selected, SELECTION_MANIFEST)

    print(f"  top missing has {top_inbound} inbound refs")
    print(f"  batch: {len(chosen)} of {len(missing)}")
    print()
    print("=== batch ===")
    print("For each missing concept below, create or converge it through "
          "`converge_concept` using the displayed canonical key, "
          "with frontmatter and a body synthesized ONLY from the bounded citing "
          "evidence embedded below. Do not read the citing files separately. Per "
          "the vault CLAUDE.md, a concept page describes a category, pattern, "
          "policy, or trend — NOT a specific organization or named actor (those "
          "are entities). Do not author computed reader panels such as `## References`, "
          "`## Backlinks`, or `## Related`; those headings are rejected by the write "
          "guard. Do not use direct file-write tools for wiki pages.\n")

    for i, (slug, paths) in enumerate(chosen, 1):
        if slug in emerging_slugs:
            print(f"## {i}. `concepts/{slug}` (emerging topic: the corpus covers it, no hub page exists)")
            print()
            print("  Write it at the canonical key below. Describe the story the cited sources cover, "
                  "and record the spellings they use as `aliases`.")
        else:
            print(f"## {i}. `concepts/{slug}` ({len(paths)} inbound refs)")
        print()
        print(f"  canonical write key: `{canonical_concept_key(slug)}`")
        print(f"  citing pages (showing up to {MAX_CITING_SOURCES}):")
        for citing in paths[:MAX_CITING_SOURCES]:
            rel = citing.relative_to(VAULT).as_posix()
            print(f"    - `{rel}`")
            try:
                source_text = citing.read_text(errors="replace")
                evidence = source_text[:MAX_CITING_BYTES]
            except OSError as exc:
                source_text = ""
                evidence = f"[unavailable: {exc}]"
            evidence, redacted = redact(evidence)
            print("```citing-evidence")
            print(evidence)
            if redacted:
                print(f"_{redacted} passage(s) matching a cron prompt-scanner pattern were removed._")
            if len(source_text.encode(errors="replace")) > MAX_CITING_BYTES:
                print(f"[truncated at {MAX_CITING_BYTES} bytes]")
            print("```")
        if len(paths) > MAX_CITING_SOURCES:
            print(f"    - ... and {len(paths) - MAX_CITING_SOURCES} more")
        print()

    receipt = {
        "api": 1,
        "lane_id": manifest["lane_id"],
        "contract_digest": manifest["contract_digest"],
        "input_digest": manifest["input_digest"],
        "items": [{
            "key": key,
            "disposition": "<accepted|skipped|rejected|failed|deferred>",
            "writes": [{"path": f"wiki/{key}.md", "sha256": None}],
            "reason": "<required unless accepted>",
        } for key in selected],
    }
    print("FINAL RESPONSE CONTRACT (MANDATORY): return ONLY this fenced receipt.")
    print("Remove placeholder writes from non-accepted items; the runner supplies hashes.")
    print("```okengine-receipt")
    print(json.dumps(receipt, indent=2))
    print("```")
    print(json.dumps({"wakeAgent": True}))
    return 0


if __name__ == "__main__":
    # DeepSeek off-peak deferral (CRON_DEFER_UTC_HOURS): during the configured peak UTC window
    # emit nothing — cron-plus wakes the agent only on non-empty stdout (scheduler.py), so this
    # bulk drain silently defers to the next off-peak fire (no model call at 2x price).
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from offpeak import offpeak_defer
    if offpeak_defer():
        sys.exit(0)
    sys.exit(main())
