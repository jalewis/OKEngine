"""confidentiality_lib: which pages generated listings must never show."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "cron"))
import confidentiality_lib as C  # noqa: E402


@pytest.mark.parametrize("value, restricted", [
    (None, False), ("", False), ("public", False), ("Public", False), ("'public'", False),
    ("internal-not-public", True), ("confidential", True), ("  internal  ", True), (True, True),
])
def test_anything_but_public_is_restricted(value, restricted):
    assert C.is_restricted({"confidentiality": value}) is restricted
    assert C.is_restricted({}) is False and C.is_restricted(None) is False


@pytest.mark.parametrize("text, restricted", [
    ("---\ntype: deal\nconfidentiality: internal-not-public\n---\nbody\n", True),
    ("---\ntype: deal\nconfidentiality: \"public\"\n---\nbody\n", False),
    ("---\ntype: deal\n---\nconfidentiality: internal-not-public\n", False),   # body, not frontmatter
    ("---\ntype: deal\n  confidentiality: internal\n---\nbody\n", True),       # malformed: fails closed
    ("---\ntype: deal\nmeta:\n  confidentiality: internal\n---\nbody\n", False),  # nested, not top-level
    ("no frontmatter at all\n", False),
])
def test_page_is_restricted_reads_only_the_frontmatter(tmp_path, text, restricted):
    page = tmp_path / "p.md"
    page.write_text(text)
    assert C.page_is_restricted(page) is restricted


def test_an_unreadable_page_is_not_restricted_by_this_check(tmp_path):
    assert C.page_is_restricted(tmp_path / "missing.md") is False
    (tmp_path / "bad.md").write_bytes(b"---\nconfidentiality: internal\xff\n---\n")
    assert C.page_is_restricted(tmp_path / "bad.md") is True     # undecodable bytes are replaced


MALFORMED = "---\ntype: note\ntitle: Deal: Acme acquires Beta\nconfidentiality: internal-not-public\n---\nbody\n"


def test_a_confidential_page_whose_yaml_does_not_parse_is_still_restricted(tmp_path):
    """Re-verification v0.15.26 C1: an unquoted colon in a hand-filed title broke the YAML, the
    page read as public, and the index listed it with its title."""
    page = tmp_path / "deal.md"
    page.write_text(MALFORMED)
    assert C.page_is_restricted(page) is True


@pytest.mark.parametrize("line, restricted", [
    ("confidentiality: null", False), ("confidentiality: ~", False), ("confidentiality: false", False),
    ("confidentiality:\n  - internal", True), ("confidentiality: public  # reviewed", False),
])
def test_parsed_values_follow_the_yaml_reading_packs_use(tmp_path, line, restricted):
    page = tmp_path / "p.md"
    page.write_text(f"---\ntype: note\n{line}\n---\nbody\n")
    assert C.page_is_restricted(page) is restricted



def test_an_impossible_date_falls_back_to_the_text_match_instead_of_crashing(tmp_path):
    page = tmp_path / "p.md"
    page.write_text("---\ntype: note\ndate: 2026-02-30\nconfidentiality: internal\n---\nbody\n")
    assert C.page_is_restricted(page) is True
    page.write_text("---\ntype: note\ndate: 2026-02-30\n---\nbody\n")
    assert C.page_is_restricted(page) is False


def test_a_callers_parsed_frontmatter_is_trusted_without_reading_the_page(tmp_path):
    missing = tmp_path / "never-written.md"
    assert C.page_is_restricted(missing, {"confidentiality": "internal"}) is True
    assert C.page_is_restricted(missing, {"title": "x"}) is False
    page = tmp_path / "p.md"
    page.write_text("---\ntype: note\nconfidentiality: internal\n---\nbody\n")
    assert C.page_is_restricted(page, {}) is True and C.page_is_restricted(page, None) is True


def test_yaml_runs_only_when_the_block_mentions_confidentiality(tmp_path, monkeypatch):
    """Re-verification v0.15.26 N1: a full parse per page per ancestor level made the index-tree
    build ~4x slower. A page that never mentions the field is decided without a parse."""
    calls = []
    monkeypatch.setattr(C.yaml, "safe_load", lambda text: calls.append(text) or {})
    page = tmp_path / "p.md"
    page.write_text("---\ntype: vendor\ntitle: Acme\n---\nbody\n")
    assert C.page_is_restricted(page) is False and calls == []


def test_pathological_yaml_falls_back_instead_of_crashing_the_listing(tmp_path, monkeypatch):
    def deep(_text):
        raise RecursionError("too deep")
    monkeypatch.setattr(C.yaml, "safe_load", deep)
    page = tmp_path / "p.md"
    page.write_text("---\nconfidentiality: internal\nnested: [[[[[\n---\nbody\n")
    assert C.page_is_restricted(page) is True


T = "title: Deal: Acme acquires Beta\n"     # an unquoted colon: the YAML does not parse


@pytest.mark.parametrize("block", [
    T + '"confidentiality": internal\n',
    T + "'confidentiality': internal\n",
    T + "confidentiality : internal\n",
    T + "confidentiality:\n  internal\n",
    T + "confidentiality:\n",
    "{type: note, confidentiality: internal, title: a: b}\n",
    T + "? confidentiality\n: internal\n",
    T + "confidentiality: public\nconfidentiality: internal\n",
])
def test_any_other_mention_fails_closed_when_the_yaml_does_not_parse(tmp_path, block):
    """Re-verification v0.15.26 (re-check of !1412 fix a): the text fallback matched only a bare
    column-0 key, so each of these confidential pages read as public and was listed by title."""
    page = tmp_path / "p.md"
    page.write_text("---\ntype: note\n" + block + "---\nbody\n" if not block.startswith("{")
                    else "---\n" + block + "---\nbody\n")
    assert C.page_is_restricted(page) is True


def test_a_clean_public_line_still_reads_public_when_the_yaml_does_not_parse(tmp_path):
    page = tmp_path / "p.md"
    page.write_text("---\ntype: note\n" + T + "confidentiality: public\n---\nbody\n")
    assert C.page_is_restricted(page) is False


@pytest.mark.parametrize("text", [
    "\ufeff---\ntype: note\nconfidentiality: internal\n---\nbody\n",
    "\ufeff---\ntype: note\n" + T + "confidentiality: internal\n---\nbody\n",
])
def test_a_byte_order_mark_does_not_hide_the_frontmatter(tmp_path, text):
    """Re-verification v0.15.26: a BOM-prefixed page did not match the block and read as public."""
    page = tmp_path / "p.md"
    page.write_text(text, encoding="utf-8")
    assert C.page_is_restricted(page) is True


@pytest.mark.parametrize("dup, restricted", [
    ("confidentiality: internal\nconfidentiality: public\n", True),   # YAML keeps the public one
    ("confidentiality: public\nconfidentiality: public  # reviewed\n", False),
    ("confidentiality: null\nconfidentiality: ~\n", False),
    ("'confidentiality': internal\nconfidentiality: public\n", True),
])
def test_a_duplicate_key_with_any_non_public_value_is_restricted(tmp_path, dup, restricted):
    page = tmp_path / "p.md"
    page.write_text("---\ntype: note\n" + dup + "---\nbody\n")
    assert C.page_is_restricted(page) is restricted


def test_a_duplicate_value_that_only_parses_in_context_still_counts(tmp_path):
    """An alias (`*v`) parses inside the document but not alone; read raw, it fails closed."""
    page = tmp_path / "p.md"
    page.write_text("---\ntype: note\nx: &v public\nconfidentiality: public\nconfidentiality: *v\n---\n")
    assert C.page_is_restricted(page) is True


def test_a_callers_public_frontmatter_still_counts_an_earlier_duplicate(tmp_path):
    """Re-verification v0.15.26 (re-check): every listing passes its own parsed `fm`, where YAML
    already kept the LAST duplicate, so the duplicate-key rule never reached them and the page was
    listed. A public `fm` now re-reads the page; a missing key or a non-public value does not."""
    page = tmp_path / "p.md"
    page.write_text("---\ntype: note\nconfidentiality: internal\nconfidentiality: public\n---\n")
    assert C.page_is_restricted(page, {"type": "note", "confidentiality": "public"}) is True
    page.write_text("---\ntype: note\nconfidentiality: public\n---\n")
    assert C.page_is_restricted(page, {"type": "note", "confidentiality": "public"}) is False
    missing = tmp_path / "never-written.md"
    assert C.page_is_restricted(missing, {"type": "note", "confidentiality": "public"}) is False
