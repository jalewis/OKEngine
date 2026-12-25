"""Source-document fields that do not belong on an entity page.

A model handed a source's frontmatter as evidence copies it into the entity it writes. On one
live vault that left `source_feed`, `source_kind`, `published`, `authors` and the rest on at least
289 of 58,551 entity pages, each citing a source that never named the entity. The write path
(`okengine.write_services.convergence`) and the repair script (`scripts/cron/strip_entity_source_fields.py`)
share this one definition so they cannot disagree about what a leak is.
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

# Fields that label a CAPTURED DOCUMENT, never an entity: a leak whatever the value.
LABEL_KEYS = frozenset({
    "source_feed", "source_channel", "source_kind", "content_state", "content_hash",
    "capture_object", "raw",
    # The relevance gate's verdict on the SOURCE (okengine.relevance-gate flags only source pages):
    # on an entity it would mark the entity off-scope for the source's reasons.
    "off_scope", "scope_reason",
})
# Fields an entity may legitimately carry on its own (a homepage `url`, an author list): a leak only
# when the value is a cited source's own, which makes it a copy rather than a fact about the entity.
COPY_KEYS = (
    "url", "canonical_url", "publisher", "authors", "published", "fetched", "language",
    "reliability", "credibility", "signal_class", "watch_lane",
)


def leaked_fields(fm: Mapping[str, Any], source_fms: Iterable[Mapping[str, Any]]) -> list[str]:
    """The keys of an entity's frontmatter that are a source document's fields, sorted."""
    sources = list(source_fms)
    leaked = [key for key in LABEL_KEYS if key in fm]
    leaked += [
        key for key in COPY_KEYS
        if key in fm and any(
            key in source and str(source[key]).strip() == str(fm[key]).strip()
            for source in sources
        )
    ]
    return sorted(leaked)


def strip_leaked(fm: dict, source_fms: Iterable[Mapping[str, Any]]) -> list[str]:
    """Remove the leaked fields from `fm` in place; returns the keys removed."""
    dropped = leaked_fields(fm, source_fms)
    for key in dropped:
        del fm[key]
    return dropped
