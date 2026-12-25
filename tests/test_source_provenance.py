"""okengine.source_provenance: what counts as a source-document field on an entity page."""
from __future__ import annotations

from okengine.source_provenance import COPY_KEYS, LABEL_KEYS, leaked_fields, strip_leaked

SOURCE = {"url": "https://news.example/a", "publisher": "Example News", "authors": ["A. Writer"],
          "published": "2026-11-14", "language": "en", "reliability": "B"}


def test_labels_leak_whatever_their_value_and_with_no_source_at_all():
    fm = {"name": "Acme", **{key: "x" for key in LABEL_KEYS}}
    assert leaked_fields(fm, []) == sorted(LABEL_KEYS)


def test_a_copied_field_leaks_only_when_a_cited_source_has_that_value():
    fm = {"name": "Acme", "url": SOURCE["url"], "publisher": "Example News", "authors": ["A. Writer"]}
    assert leaked_fields(fm, [SOURCE]) == ["authors", "publisher", "url"]
    assert leaked_fields(fm, []) == []


def test_an_entitys_own_value_is_not_a_leak():
    fm = {"name": "Acme", "url": "https://acme.example/", "publisher": "Acme", "language": "en"}
    assert leaked_fields(fm, [SOURCE]) == ["language"]   # equal to the source's, so a copy


def test_values_compare_as_text_so_a_date_object_equals_its_string():
    import datetime
    fm = {"published": "2026-11-14"}
    assert leaked_fields(fm, [{"published": datetime.date(2026, 11, 14)}]) == ["published"]
    assert leaked_fields({"published": " 2026-11-14 "}, [SOURCE]) == ["published"]


def test_a_source_lacking_the_key_never_matches():
    assert leaked_fields({"url": "u"}, [{"title": "t"}, {}]) == []


def test_strip_leaked_removes_in_place_and_reports():
    fm = {"name": "Acme", "source_feed": "f", "url": SOURCE["url"], "tags": ["a"]}
    assert strip_leaked(fm, [SOURCE]) == ["source_feed", "url"]
    assert fm == {"name": "Acme", "tags": ["a"]}
    assert strip_leaked(fm, [SOURCE]) == []


def test_the_two_key_sets_do_not_overlap():
    assert not set(COPY_KEYS) & LABEL_KEYS


def test_the_relevance_gates_source_verdict_is_a_label():
    assert {"off_scope", "scope_reason"} <= LABEL_KEYS
    assert leaked_fields({"off_scope": False, "scope_reason": "x"}, []) == ["off_scope", "scope_reason"]
