"""Page-lifecycle identity checks for the corpus integrity audit (okengine#1163).

A page's lifecycle fields say where its subject now lives: `superseded_by` and `redirect_to` name
a successor, and `tombstone_reason` says why the page was retired. Two shapes break that contract,
and neither is visible to the entity-only tombstone-successor check (okengine#101):

- **Self-superseding.** `superseded_by` or `redirect_to` names the page itself, by path or by id.
  On a tombstone this hides the subject: readers follow the redirect back to a page they refuse to
  serve, and no live copy exists. The pre-okengine#663 partition-dup drain produced this by
  merging a tombstoned copy into its live twin, so the survivor inherited `status: tombstoned`
  and the loser's redirect to the survivor's own seat.
- **Half-tombstoned.** A page that is not tombstoned carries `tombstone_reason` or `redirect_to`,
  or names a `superseded_by` successor while its status says nothing was superseded. The same
  merge left these on survivors that kept their live status.

A null or empty field is absent: a write path that cannot drop a key clears it to null.

Two entity-identity shapes (okengine#1162) are invisible to the alias-fragmentation index, which
joins pages only on a shared identity token:

- **Generic-suffix twins.** Two live entities of one type whose names differ only by a generic
  trailing word ("Acme" and "Acme AI"). A base name with two or more suffixed variants is
  ambiguous ("Nova backdoor" and "Nova loader" may be different families) and is not paired, nor
  is a base that is itself a generic word ("AI" and "AI Agent"). The engine's words are
  domain-neutral; a pack adds its own under `identity_audit.generic_name_suffixes` in its schema.
- **Cross-type aliases.** An alias on one entity that is the primary name of a live entity of
  another type, so the alias index routes mentions of one subject to the other (a tool aliased
  with the name of the actor that uses it). An alias equal to the page's own name is a shared
  name, not a misroute, and is not flagged.

One cross-namespace shape (okengine#1204):

- **Concepts named like an entity.** A live concept page whose name or slug is the primary name
  or an alias of a live entity. A concept describes a category; a product, organization,
  operation or technique with its own entity page is that page's subject, and the concept splits
  it in two (`concepts/d/l/dll-sideloading` beside `entities/d/l/dll-sideloading`). Counts are
  broken down by the entity's schema-canonical type, so a pack's `type_aliases` (`product` and
  `software` filed as `tool`, `vendor` as `publisher`) are reported under the type they resolve to.
"""

from __future__ import annotations

import re

# A status that legitimately names a successor: the record was replaced, not retired in error.
SUCCESSOR_STATUSES = frozenset({"tombstoned", "superseded", "retired"})
# Fields that only a retired page carries.
RETIREMENT_FIELDS = ("tombstone_reason", "redirect_to")
# Domain-neutral trailing words that do not change what an entity is (okengine#1162).
DEFAULT_NAME_SUFFIXES = frozenset({
    "ai", "agent", "framework", "group", "labs", "platform", "project", "team", "tool",
    "toolkit"})
# Fields that hold an entity's alternative names.
ALIAS_FIELDS = ("aliases", "alias", "aka", "also_known_as")
_NON_ALNUM = re.compile(r"[^0-9a-z]+")


def name_key(value: object) -> str:
    """A name folded for comparison: case, punctuation and spacing ignored."""
    return _NON_ALNUM.sub(" ", str(value).lower()).strip()


def name_suffixes(schema: object) -> frozenset:
    """The engine's generic suffixes plus the single words a pack declares under
    `identity_audit.generic_name_suffixes`. Anything else declared there is ignored."""
    block = schema.get("identity_audit") if isinstance(schema, dict) else None
    declared = block.get("generic_name_suffixes") if isinstance(block, dict) else None
    extra = {name_key(word) for word in declared or [] if isinstance(word, str)}
    return DEFAULT_NAME_SUFFIXES | {word for word in extra if word and " " not in word}


def _names(value: object) -> list[str]:
    values = value if isinstance(value, list) else [value]
    return [v for v in values if isinstance(v, str) and name_key(v)]


def lifecycle_ref(value: object) -> str:
    """A lifecycle reference as a wiki-relative key: `[[x]]`, `wiki/x.md` and `x` are one key."""
    text = str(value or "").strip().strip("[]").split("|")[0].strip()
    return text.removeprefix("wiki/").removesuffix(".md").strip("/")


def present(value: object) -> bool:
    return value not in (None, "", [], {}) and bool(str(value).strip())


class IdentityAudit:
    """Accumulates per-page lifecycle findings during the audit's single corpus walk."""

    def __init__(self, max_examples: int, suffixes: frozenset = DEFAULT_NAME_SUFFIXES):
        self.max_examples = max_examples
        self.suffixes = suffixes
        # live entity key -> (canonical type, folded primary name, [(alias, folded alias)])
        self.entities: dict[str, tuple[str, str, list[tuple[str, str]]]] = {}
        self.self_superseding = 0
        self.self_superseding_tombstones = 0
        self.self_superseding_examples: list[str] = []
        self.half_tombstoned = 0
        self.half_tombstoned_examples: list[str] = []
        # live concept key -> (folded name, folded slug)
        self.concepts: dict[str, tuple[str, str]] = {}

    def _example(self, bucket: list[str], text: str) -> None:
        if len(bucket) < self.max_examples:
            bucket.append(text)

    def observe(self, key: str, fm: dict) -> None:
        """Record one page. `key` is its wiki-relative path without `.md`."""
        status = str(fm.get("status") or "").strip().lower()
        own = {key}
        if present(fm.get("id")):
            own.add(str(fm["id"]).strip())
        successors = [lifecycle_ref(fm.get(field)) for field in ("superseded_by", "redirect_to")
                      if present(fm.get(field))]
        if any(target in own for target in successors):
            self.self_superseding += 1
            tombstoned = status == "tombstoned"
            self.self_superseding_tombstones += tombstoned
            self._example(self.self_superseding_examples,
                          f"{key}{' (tombstoned: subject hidden)' if tombstoned else ''}")
        if status == "tombstoned":
            return
        stray = [field for field in RETIREMENT_FIELDS if present(fm.get(field))]
        if present(fm.get("superseded_by")) and status not in SUCCESSOR_STATUSES:
            stray.append("superseded_by")
        if stray:
            self.half_tombstoned += 1
            self._example(self.half_tombstoned_examples,
                          f"{key} [{status or 'no status'}] → {', '.join(stray)}")

    def observe_entity(self, key: str, fm: dict, entity_type: str, tombstoned: bool) -> None:
        """Record one entity page with its schema-canonical type. A tombstone is its resolution,
        and an untyped page has no type to compare, so neither is recorded."""
        if tombstoned or not entity_type:
            return
        primary = name_key(fm.get("name") or fm.get("title") or key.rsplit("/", 1)[-1])
        aliases: dict[str, str] = {}
        for field in ALIAS_FIELDS:
            for alias in _names(fm.get(field)):
                aliases.setdefault(name_key(alias), alias)   # one alias listed in two fields
        self.entities[key] = (entity_type, primary, [(a, k) for k, a in aliases.items()])

    def observe_concept(self, key: str, fm: dict, tombstoned: bool) -> None:
        """Record one concept page; a tombstone has already given its subject up."""
        if tombstoned:
            return
        slug = name_key(key.split("/")[-1])
        self.concepts[key] = (name_key(fm.get("name") or fm.get("title") or "") or slug, slug)

    def _concepts_named_like_entities(self) -> tuple[list[str], dict[str, int]]:
        names: dict[str, tuple[str, str]] = {}
        for key, (etype, primary, aliases) in sorted(self.entities.items()):
            for folded in [primary] + [folded for _alias, folded in aliases]:
                names.setdefault(folded, (etype, key))
        found: list[str] = []
        by_type: dict[str, int] = {}
        for key, folded in sorted(self.concepts.items()):
            hit = names.get(folded[0]) or names.get(folded[1])
            if hit:
                found.append(f"{key} → {hit[1]} ({hit[0]})")
                by_type[hit[0]] = by_type.get(hit[0], 0) + 1
        return found, dict(sorted(by_type.items()))

    def _suffix_twins(self) -> list[str]:
        by_type: dict[str, dict[str, str]] = {}
        for key, (etype, primary, _aliases) in sorted(self.entities.items()):
            by_type.setdefault(etype, {}).setdefault(primary, key)
        twins = []
        for etype, names in sorted(by_type.items()):
            variants: dict[str, list[str]] = {}
            for name, key in names.items():
                base, _, last = name.rpartition(" ")
                if base and last in self.suffixes and base in names and base not in self.suffixes:
                    variants.setdefault(base, []).append(key)
            twins += [f"{names[base]} ↔ {keys[0]} ({etype})"
                      for base, keys in sorted(variants.items()) if len(keys) == 1]
        return twins

    def _cross_type_aliases(self) -> list[str]:
        primaries: dict[str, list[tuple[str, str]]] = {}
        for key, (etype, primary, _aliases) in sorted(self.entities.items()):
            primaries.setdefault(primary, []).append((etype, key))
        found = []
        for key, (etype, primary, aliases) in sorted(self.entities.items()):
            for alias, folded in aliases:
                if folded == primary:
                    continue
                for other_type, other in primaries.get(folded, []):
                    if other_type != etype:
                        found.append(f"{key} ({etype}) alias '{alias}' → {other} ({other_type})")
        return found

    def result(self) -> dict:
        twins = self._suffix_twins()
        cross = self._cross_type_aliases()
        named, named_types = self._concepts_named_like_entities()
        return {
            "concept_entity_name_pages": len(named),
            "concept_entity_name_by_type": named_types,
            "concept_entity_name_examples": named[:self.max_examples],
            "suffix_twin_pairs": len(twins),
            "suffix_twin_examples": twins[:self.max_examples],
            "cross_type_alias_pages": len({line.split(" (", 1)[0] for line in cross}),
            "cross_type_alias_examples": cross[:self.max_examples],
            "self_superseding_pages": self.self_superseding,
            "self_superseding_tombstones": self.self_superseding_tombstones,
            "self_superseding_examples": list(self.self_superseding_examples),
            "half_tombstoned_pages": self.half_tombstoned,
            "half_tombstoned_examples": list(self.half_tombstoned_examples),
        }
