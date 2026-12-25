"""okengine.dedupe:same-story — duplicate SOURCE pages (one article, several slugs) merge
into the fullest copy; losers tombstone; inbound refs rewrite.

The real case (okcti 2026-07-14): one Hacker News item fetched by TWO packs' feed lanes
(raw/indicators/... and raw/detections/..., identical raw basename), ingested twice with
different slugs — one with an agent-mangled URL path segment (/2026/05/ vs /2026/07/).
Every per-story count downstream double-counted it.

Exact-match grouping only: shared raw basename, normalized URL, or host+slug+date.
Similar titles alone must NOT merge (different outlets covering one event are distinct
sources)."""
import importlib.util
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "extensions" / "okengine.dedupe" / "same_story_dedupe.py"


def _load():
    sys.modules.pop("same_story_dedupe", None)
    spec = importlib.util.spec_from_file_location("same_story_dedupe", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write(wiki: Path, rel: str, fm: dict, body: str = "body") -> None:
    p = wiki / f"{rel}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body + "\n",
                 encoding="utf-8")


def _fm(wiki: Path, rel: str) -> dict:
    t = (wiki / f"{rel}.md").read_text(encoding="utf-8")
    return yaml.safe_load(t[3:t.find("\n---", 3)]) or {}


# ---------------------------------------------------------------- unit


def test_group_keys_raw_url_hpd():
    m = _load()
    # shared raw basename despite different raw/ subtrees
    a = m.group_keys({"raw": "raw/indicators/2026-07-11-hack.md",
                      "url": "https://thehackernews.com/2026/07/hack.html",
                      "published": "2026-07-11"})
    b = m.group_keys({"raw": "raw/detections/2026-07-11-hack.md",
                      "url": "https://www.thehackernews.com/2026/05/hack.html",  # mangled month
                      "published": "2026-07-11"})
    assert set(a) & set(b), "shared raw basename OR host+slug+date must overlap"
    assert any(k.startswith("raw:") for k in a)
    assert any(k.startswith("hpd:") for k in a)          # host|slug|date key present
    # url normalization: keep meaningful queries, strip www and trailing slash
    assert m._norm_url("https://www.x.com/a/?q=1") == m._norm_url("http://x.com/a?q=1")


def test_redirect_unwrap_and_stub_path_rejected():
    m = _load()
    # Aggregator google-redirect: the real target is unwrapped from ?url=, so two links to
    # the same article via google redirect group together — and DON'T collapse to google.com/url
    g = "https://www.google.com/url?rct=j&sa=t&url=https://cybersecuritynews.com/rogueplanet-zero-day.html"
    direct = "https://cybersecuritynews.com/rogueplanet-zero-day.html"
    assert m._norm_url(g) == m._norm_url(direct)
    assert "google.com" not in (m._norm_url(g) or "")
    # a redirect whose real target has a STORY slug is usable; a bare redirector is NOT a key
    assert m._norm_url("https://www.google.com/url?sa=t&url=https://x.com/") is None    # target has no slug
    assert m._norm_url("https://example.com/search") is None                           # stub path
    assert m._norm_url("https://example.com/") is None                                 # empty path
    # two UNRELATED google-redirect articles must NOT share a url key (the 2026-07-14 blob bug)
    u1 = m._norm_url("https://www.google.com/url?url=https://a.com/oracle-ebs-flaw")
    u2 = m._norm_url("https://www.google.com/url?url=https://b.com/jenkins-rce")
    assert u1 != u2


def test_arxiv_ids_not_collapsed_by_extension_strip():
    m = _load()
    # two DIFFERENT arXiv papers, same date — the hpd key must keep the full dotted id
    # (2606.21349 vs 2606.22827), not truncate at the first '.' to a shared '2606'
    a = m.group_keys({"url": "https://arxiv.org/abs/2606.21349", "published": "2026-06-23"})
    b = m.group_keys({"url": "https://arxiv.org/abs/2606.22827", "published": "2026-06-23"})
    assert not (set(a) & set(b)), "distinct arXiv papers must not share any key"


def test_two_pages_need_two_signal_types_to_merge():
    """One shared signal is not a merge — agents mis-stamp raw:, and a single fuzzy key
    can collide. Only >=2 distinct types (raw/url/hpd) is a safe automatic merge."""
    m = _load()
    # mis-stamped raw: same raw basename, no url on either -> ONE type -> must NOT merge
    a = {"raw": "detections/2026-05-26-insights.md"}
    b = {"raw": "detections/2026-05-26-insights.md"}
    ta = {k.split(":", 1)[0] for k in set(m.group_keys(a)) & set(m.group_keys(b))}
    assert ta == {"raw"} and len(ta) < 2
    # genuine dup: same raw basename AND same story slug (url/hpd) -> TWO types -> merges
    c = {"raw": "x/2026-07-11-hack.md", "url": "https://thn.com/2026/07/hack.html",
         "published": "2026-07-11"}
    d = {"raw": "y/2026-07-11-hack.md", "url": "https://thn.com/2026/05/hack.html",  # mangled month
         "published": "2026-07-11"}
    tc = {k.split(":", 1)[0] for k in set(m.group_keys(c)) & set(m.group_keys(d))}
    assert len(tc) >= 2, tc          # raw + hpd


def test_merge_unions_lists_and_fills_scalars():
    m = _load()
    win = {"type": "source", "sources": ["A"], "tags": ["x"], "title": "Long"}
    lose = {"type": "source", "sources": ["B"], "tags": ["x", "y"], "vendor": "Acme"}
    out = m.merge_fm(win, lose)
    assert sorted(out["sources"]) == ["A", "B"]
    assert sorted(out["tags"]) == ["x", "y"]             # de-duped union
    assert out["vendor"] == "Acme"                       # missing scalar filled
    assert out["title"] == "Long"                        # present scalar NOT overwritten


def test_malformed_input_and_url_boundaries():
    m = _load()
    assert m._split("plain body") == ({}, "plain body")
    malformed = "---\nkey: [\n---\nbody"
    assert m._split(malformed) == ({}, malformed)
    assert m._raw_basenames("one.md,, two.md") == ["one", "two"]
    assert m._raw_basenames([""]) == []
    invalid = "http://["
    assert m._unwrap_redirect(invalid) == invalid
    assert m._norm_url(invalid) is None
    redirect = "https://google.com/url?url=no-scheme&q=also-no-scheme"
    assert m._unwrap_redirect(redirect) == redirect
    assert m._norm_url("https:///story") is None
    assert m._url_slug_key("https://example.com/story", None) is None
    assert m.merge_fm({}, {"status": "tombstoned"}) == {}


# ------------------------------------------------------------- behavior


def _vault_with_pairs(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    # pair 1 — the real shape: same raw BASENAME under two packs' raw trees, mangled URL
    # month on the short copy. Longer body must win.
    _write(wiki, "sources/2026/07/story-long", {
        "type": "source", "source_kind": "news", "published": "2026-07-11",
        "raw": "raw/detections/2026-07-11-hack.md",
        "url": "https://thehackernews.com/2026/07/hack.html",
        "sources": ["The Hacker News"]}, body="full article body, many sentences here.")
    _write(wiki, "sources/2026/07/story-short", {
        "type": "source", "source_kind": "news", "published": "2026-07-11",
        "raw": "raw/indicators/2026-07-11-hack.md",
        "url": "https://thehackernews.com/2026/05/hack.html",   # mangled month
        "sources": ["The Hacker News / Detections.io"]}, body="short.")
    # a DISTINCT story — different article, must be left alone
    _write(wiki, "sources/2026/07/other", {
        "type": "source", "source_kind": "news", "published": "2026-07-11",
        "raw": "raw/feeds/2026-07-11-other.md",
        "url": "https://example.com/2026/07/other.html"}, body="unrelated story body.")
    # an actor citing the LOSER by plain-path ref must be rewritten to the winner
    _write(wiki, "entities/a/apt42", {
        "type": "actor", "title": "APT42",
        "recent_news_refs": ["sources/2026/07/story-short"]})
    return wiki


def test_merges_pair_tombstones_loser_rewrites_refs_and_spares_distinct(tmp_path):
    m = _load()
    wiki = _vault_with_pairs(tmp_path)
    rc = m.main(["--vault", str(tmp_path)])
    assert rc == 0

    long_fm = _fm(wiki, "sources/2026/07/story-long")
    short_fm = _fm(wiki, "sources/2026/07/story-short")
    # winner = the longer-bodied copy; loser tombstoned with provenance
    assert str(long_fm.get("status") or "") != "tombstoned"
    assert short_fm["status"] == "tombstoned"
    assert short_fm["superseded_by"] == "sources/2026/07/story-long"
    assert "duplicate" in short_fm["tombstone_reason"]
    # sources unioned onto the winner
    assert set(long_fm["sources"]) == {"The Hacker News", "The Hacker News / Detections.io"}
    # the citing actor's ref now points at the winner (count no longer double-links)
    assert _fm(wiki, "entities/a/apt42")["recent_news_refs"] == ["sources/2026/07/story-long"]
    # the distinct story is untouched
    assert str(_fm(wiki, "sources/2026/07/other").get("status") or "") != "tombstoned"


def test_idempotent_and_skips_tombstoned(tmp_path):
    m = _load()
    wiki = _vault_with_pairs(tmp_path)
    assert m.main(["--vault", str(tmp_path)]) == 0
    long_body_1 = (wiki / "sources/2026/07/story-long.md").read_text()
    # second run: the loser is already tombstoned (skipped), nothing new to merge
    assert m.main(["--vault", str(tmp_path)]) == 0
    assert (wiki / "sources/2026/07/story-long.md").read_text() == long_body_1


def test_dry_run_writes_nothing(tmp_path):
    m = _load()
    wiki = _vault_with_pairs(tmp_path)
    before = (wiki / "sources/2026/07/story-short.md").read_text()
    assert m.main(["--vault", str(tmp_path), "--dry-run"]) == 0
    assert (wiki / "sources/2026/07/story-short.md").read_text() == before


def test_titles_agree_veto():
    m = _load()
    mod = {"title": "Google and Microsoft Pull ModHeader After Dormant Collector Found"}
    var = {"title": "ModHeader extension removed from Chrome and Edge over dormant collector"}
    npm = {"title": "npm packages student proxy botnet jfrog"}
    assert m.titles_agree(mod, var)          # same story, shared distinctive tokens
    assert not m.titles_agree(mod, npm)      # provenance-matched but topically different -> veto
    assert m.titles_agree({"title": "x"}, {})   # missing title -> no veto (nothing to judge)
    # title taken from the body H1 when the frontmatter has none (the real okcti shape)
    assert not m.titles_agree(mod, {}, "", "# 148 npm Packages Turned Browsers Into a Botnet")
    assert m.titles_agree({}, {}, "# Google Microsoft Pull ModHeader Dormant Collector",
                          "# ModHeader Extension Removed Chrome Edge Dormant Collector")


def test_corrupt_provenance_page_vetoed_by_title(tmp_path, capsys):
    """A page whose raw/url/hpd all match another story (corrupt provenance) but whose TITLE
    is a different topic must NOT be merged — the title veto is the last-line guard."""
    m = _load()
    wiki = tmp_path / "wiki"
    shared = {"source_kind": "news", "published": "2026-07-13",
              "raw": "raw/x/2026-07-13-modheader.md",
              "url": "https://thn.com/2026/07/modheader.html"}
    _write(wiki, "sources/2026/07/modheader-a", {"type": "source",
           "title": "Google and Microsoft pull ModHeader over dormant collector", **shared},
           body="the full modheader story with a long body so this copy wins the group. " * 3)
    _write(wiki, "sources/2026/07/modheader-b", {"type": "source",
           "title": "ModHeader extension removed from Chrome Edge dormant collector", **shared},
           body="short.")
    # corrupt: SAME raw+url as the modheader story, but a different article — AND its title
    # lives only in the body H1 (no frontmatter title), the real okcti shape
    _write(wiki, "sources/2026/07/npm-botnet", {"type": "source", **shared},
           body="# 148 npm Packages Turned Browsers Into a DDoS Botnet\n\nnpm story.")
    rc = m.main(["--vault", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "VETO title-disjoint" in out
    # the modheader pair merged; the npm page survived un-tombstoned
    assert _fm(wiki, "sources/2026/07/npm-botnet").get("status") != "tombstoned"
    tombstoned = [r for r in ("sources/2026/07/modheader-a", "sources/2026/07/modheader-b")
                  if _fm(wiki, r).get("status") == "tombstoned"]
    assert len(tombstoned) == 1               # one modheader copy merged into the other


def test_oversized_group_reported_not_merged(tmp_path, capsys):
    """A low-entropy key that chains many unrelated pages must be SKIPPED, not merged —
    the structural backstop against a false-collision destroying real content."""
    m = _load()
    wiki = tmp_path / "wiki"
    # 8 pages sharing BOTH raw basename AND url (so they pass the 2-type gate and chain into
    # one component) — a story apparently fetched 8 times exceeds the cap: report, never merge.
    for i in range(8):
        _write(wiki, f"sources/2026/07/story{i}", {
            "type": "source", "source_kind": "news", "published": "2026-07-11",
            "raw": "raw/x/collide.md",
            "url": "https://outlet.com/2026/07/one-story.html"},
            body=f"copy number {i} of the article.")
    rc = m.main(["--vault", str(tmp_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "SKIP oversized" in out
    # nothing tombstoned — all 8 pages survive intact (cap refused to merge the big group)
    for i in range(8):
        assert str(_fm(wiki, f"sources/2026/07/story{i}").get("status") or "") != "tombstoned"


def test_scan_tolerates_vanished_pages(tmp_path):
    m = _load()
    wiki = _vault_with_pairs(tmp_path)
    (wiki / "sources" / "2026" / "07" / "ghost.md").symlink_to(
        wiki / "sources" / "2026" / "07" / "gone.md")   # dangling: rglob lists, read raises
    assert m.main(["--vault", str(tmp_path)]) == 0        # must not crash


def test_no_sources_directory_and_skip_named_page(tmp_path):
    m = _load()
    assert m.main(["--vault", str(tmp_path)]) == 0
    sources = tmp_path / "wiki" / "sources"
    sources.mkdir(parents=True)
    (sources / "INDEX.md").write_text("not frontmatter")
    assert m.main(["--vault", str(tmp_path)]) == 0


def test_all_duplicate_candidates_can_be_title_vetoed(tmp_path, capsys):
    m = _load()
    wiki = tmp_path / "wiki"
    shared = {"type": "source", "published": "2026-07-11", "raw": "raw/shared.md",
              "url": "https://example.com/story.html"}
    _write(wiki, "sources/a", {**shared, "title": "Alpha ransomware campaign analysis"},
           body="same size")
    _write(wiki, "sources/b", {**shared, "title": "Quantum processor benchmark results"},
           body="same size")
    assert m.main(["--vault", str(tmp_path)]) == 0
    assert "VETO title-disjoint" in capsys.readouterr().out
    assert _fm(wiki, "sources/a").get("status") != "tombstoned"
    assert _fm(wiki, "sources/b").get("status") != "tombstoned"


def test_bad_version_defaults_and_unwritable_inbound_ref_can_retry(tmp_path, monkeypatch):
    m = _load()
    wiki = _vault_with_pairs(tmp_path)
    loser = wiki / "sources/2026/07/story-short.md"
    text = loser.read_text().replace("type: source\n", "type: source\nversion: invalid\n")
    loser.write_text(text)
    _write(wiki, "sources/2026/07/raw-only", {
        "type": "source", "published": "2026-07-11",
        "raw": "raw/another-tree/2026-07-11-hack.md",
        "url": "https://different.example/unrelated.html",
    })
    (wiki / "INDEX.md").write_text("[[sources/2026/07/story-short]]")
    original = Path.write_text

    def selective_write(path, data, *args, **kwargs):
        if path.name == "apt42.md":
            raise OSError("read-only reference")
        return original(path, data, *args, **kwargs)

    import pytest
    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", selective_write)
        with pytest.raises(OSError, match="read-only reference"):
            m.main(["--vault", str(tmp_path)])
    assert _fm(wiki, "sources/2026/07/story-short").get("status") != "tombstoned"
    assert m.main(["--vault", str(tmp_path)]) == 0
    assert _fm(wiki, "sources/2026/07/story-short")["version"] == 2


def test_query_selected_stories_survive_real_job(tmp_path):
    import os
    import subprocess

    wiki = tmp_path / "wiki"
    for district in ("north", "south"):
        _write(wiki, f"sources/{district}", {
            "type": "source", "published": "2026-01-02",
            "title": f"{district} district election results",
            "url": f"https://example.org/results?district={district}",
            "raw": f"raw/{district}.md"})
    _write(wiki, "reports/summary", {}, "[[sources/north]] [[sources/south]]")
    before = {p: p.read_bytes() for p in wiki.rglob("*.md")}
    subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp_path, check=True, timeout=10,
                   env={**{k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
                        "WIKI_PATH": str(tmp_path)})
    assert before == {p: p.read_bytes() for p in wiki.rglob("*.md")}


def test_exact_references_only_across_two_passes(tmp_path):
    m = _load()
    wiki = _vault_with_pairs(tmp_path)
    old, new = "sources/2026/07/story-short", "sources/2026/07/story-long"
    path = wiki / "report.md"
    text = (f'---\nsources: ["{old}", {old}.md, {old}-followup]\n'
            f'url: https://example.org/{old}\n# {old}\n---\n'
            f'[[{old}#Context|Label]] [[{old}.md]] [[{old}-followup]]\n'
            f'Plain {old} and https://example.org/{old}\n')
    path.write_text(text)
    expected = text.replace(f'"{old}", {old}.md', f'"{new}", {new}.md').replace(
        f'[[{old}#', f'[[{new}#').replace(f'[[{old}.md]]', f'[[{new}.md]]')
    for _ in range(2):
        assert m.main(["--vault", str(tmp_path)]) == 0
        assert path.read_text() == expected


def test_ambiguous_yaml_is_preserved_and_body_links_need_no_header():
    m = _load()
    malformed = '---\nsource: sources/a\nbroken: "unterminated\n---\n'
    assert m._rewrite_refs(malformed, "sources/a", "sources/b") == malformed
    assert m._rewrite_refs("[[sources/a|Name]]", "sources/a", "sources/b") == "[[sources/b|Name]]"


def test_real_script_journals_only_changed_pages(tmp_path):
    import json
    import os
    import subprocess
    _vault_with_pairs(tmp_path)
    env = dict(os.environ, PYTHONPATH=str(tmp_path / "deps"))
    # Expose only YAML, so an installed engine cannot hide a broken checkout import.
    (tmp_path / "deps").mkdir()
    (tmp_path / "deps/yaml").symlink_to(Path(yaml.__file__).parent, target_is_directory=True)
    env["WIKI_PATH"] = str(tmp_path)
    journal = tmp_path / ".okengine/corpus/journal.jsonl"
    subprocess.run([sys.executable, str(SCRIPT), "--dry-run"], env=env, check=True, timeout=15)
    assert not journal.exists()
    result = subprocess.run([sys.executable, "-S", str(SCRIPT)], env=env, check=True,
                            capture_output=True, text=True, timeout=15)
    assert " 1 citing page(s) rewritten" in result.stdout
    record, = [json.loads(line) for line in journal.read_text().splitlines()]
    assert {row["path"] for row in record["affected_paths"]} == {
        "wiki/sources/2026/07/story-short.md", "wiki/sources/2026/07/story-long.md",
        "wiki/entities/a/apt42.md"}


@pytest.mark.parametrize("append", [True, False])
def test_racing_edit_is_preserved_before_any_publication(tmp_path, monkeypatch, append):
    from unittest.mock import create_autospec
    import pytest
    m = _load()
    for rel in ["sources/2026/07/story-short", "entities/a/apt42"]:
        vault = tmp_path / Path(rel).name
        wiki = _vault_with_pairs(vault)
        path = wiki / f"{rel}.md"
        original = Path.read_text

        def concurrent_read(file, *args, **kwargs):
            if file == path and (vault / ".okengine/corpus/active.json").exists():
                content = original(file)
                file.write_text(content + "concurrent edit" if append else content[:-1])
            return original(file, *args, **kwargs)

        before = path.read_text()
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_text", create_autospec(original, side_effect=concurrent_read))
            with pytest.raises(RuntimeError, match="changed during dedupe"):
                m.main(["--vault", str(vault)])
        assert path.read_text() == (before + "concurrent edit" if append else before[:-1])
        assert "tombstoned" not in (wiki / "sources/2026/07/story-short.md").read_text()
        assert "story-short" in (wiki / "entities/a/apt42.md").read_text()


def test_rewrite_never_changes_adjacent_yaml_keys_or_comments():
    m = _load()
    text = '---\nab: ab\nvalue: "a\\x62" # ab\n---\nab\n'
    assert m._rewrite_refs(text, "ab", "cd") == text.replace("ab: ab", "ab: cd")


# ------------------------------------------------- cross-group and link forms (#1119)


def _story_pair(wiki: Path, tag: str, winner_extra: dict | None = None,
                winner_body: str = "full article body, many sentences here.",
                loser_extra: dict | None = None, loser_body: str = "short.") -> None:
    common = {"type": "source", "title": f"{tag} hack story", "published": "2026-07-11"}
    _write(wiki, f"sources/2026/07/{tag}-long", {
        **common, "raw": f"raw/detections/2026-07-11-{tag}.md",
        "url": f"https://thn.example/2026/07/{tag}.html", **(winner_extra or {})},
        body=winner_body)
    _write(wiki, f"sources/2026/07/{tag}-short", {
        **common, "raw": f"raw/indicators/2026-07-11-{tag}.md",
        "url": f"https://thn.example/2026/05/{tag}.html", **(loser_extra or {})},
        body=loser_body)


@pytest.mark.parametrize("citing", ["bbb-long", "bbb-short"])
def test_later_group_completes_after_an_earlier_group_rewrote_its_page(tmp_path, citing):
    """Group aaa rewrites a page of group bbb that cites aaa's loser. The bbb group must
    re-snapshot that page and finish in the same run instead of aborting (#1119 F3)."""
    m = _load()
    wiki = tmp_path / "wiki"
    cite = {"related": ["sources/2026/07/aaa-short"]}
    _story_pair(wiki, "aaa")
    _story_pair(wiki, "bbb", winner_extra=cite if citing == "bbb-long" else None,
                loser_extra=cite if citing == "bbb-short" else None)
    assert m.main(["--vault", str(tmp_path)]) == 0
    for tag in ("aaa", "bbb"):
        assert _fm(wiki, f"sources/2026/07/{tag}-short")["status"] == "tombstoned", tag
        assert str(_fm(wiki, f"sources/2026/07/{tag}-long").get("status") or "") != "tombstoned"
    # aaa's rewrite survived bbb's publication: the citation now names aaa's winner
    # (merge_fm stores a one-item union as a scalar when it came from the loser)
    assert _fm(wiki, "sources/2026/07/bbb-long")["related"] in (
        ["sources/2026/07/aaa-long"], "sources/2026/07/aaa-long")


@pytest.mark.parametrize("append", [True, False])
def test_external_edit_to_a_page_this_run_rewrote_is_detected_not_overwritten(
        tmp_path, monkeypatch, append):
    """Re-snapshotting this run's own rewrite must not excuse a concurrent external edit
    that lands on the same page afterwards."""
    m = _load()
    wiki = tmp_path / "wiki"
    _story_pair(wiki, "aaa")
    _story_pair(wiki, "bbb", winner_extra={"related": ["sources/2026/07/aaa-short"]})
    target = wiki / "sources/2026/07/bbb-long.md"
    original = Path.write_text

    def write_then_external_edit(path, data, *args, **kwargs):
        result = original(path, data, *args, **kwargs)
        if path == target:      # the external edit lands right after this run's write
            original(path, data + "external edit\n" if append else data[:-1], *args, **kwargs)
        return result

    monkeypatch.setattr(Path, "write_text", write_then_external_edit)
    with pytest.raises(RuntimeError, match="changed during dedupe"):
        m.main(["--vault", str(tmp_path)])
    monkeypatch.undo()
    if append:
        assert target.read_text().endswith("external edit\n")
    else:
        assert target.read_text().endswith("full article body, many sentences here.")
    assert _fm(wiki, "sources/2026/07/aaa-short")["status"] == "tombstoned"
    assert str(_fm(wiki, "sources/2026/07/bbb-short").get("status") or "") != "tombstoned"


def test_markdown_links_resolving_to_the_loser_are_retargeted(tmp_path):
    """Markdown links whose target resolves exactly to the loser page follow the merge; every
    other link, plain prose path and URL stays byte-for-byte (#1119 F4)."""
    m = _load()
    wiki = _vault_with_pairs(tmp_path)
    old, new = "sources/2026/07/story-short", "sources/2026/07/story-long"
    page = wiki / "entities/a/report.md"
    text = (f"---\ntype: report\n---\n"
            f"[root]({old}) [md]({old}.md) [abs](/{old}.md#ctx) [rel](../../{old}.md)\n"
            f"[sib](story-short.md) [near]({old}-followup.md) [url](https://x.example/{old})\n"
            f"[query]({old}?v=1) [other](../../sources/2026/07/other.md)\n"
            f"Plain {old} stays.\n")
    page.write_text(text)
    sibling = wiki / "sources/2026/07/notes.md"
    sibling_text = "---\ntype: note\n---\n[sib](story-short.md) [up](../07/story-short.md#a)\n"
    sibling.write_text(sibling_text)
    assert m.main(["--vault", str(tmp_path)]) == 0
    assert page.read_text() == text.replace(
        f"[root]({old})", f"[root]({new})").replace(
        f"[md]({old}.md)", f"[md]({new}.md)").replace(
        f"[abs](/{old}.md#ctx)", f"[abs](/{new}.md#ctx)").replace(
        f"[rel](../../{old}.md)", f"[rel](../../{new}.md)")
    assert sibling.read_text() == ("---\ntype: note\n---\n"
                                   "[sib](story-long.md) [up](story-long.md#a)\n")


def test_winner_own_links_to_a_loser_follow_the_merge(tmp_path):
    """The winner's body and merged frontmatter are rewritten too: a winner that linked its
    duplicate must not keep pointing at the tombstone (#1119 F4)."""
    m = _load()
    wiki = tmp_path / "wiki"
    old, new = "sources/2026/07/ccc-short", "sources/2026/07/ccc-long"
    _story_pair(
        wiki, "ccc",
        winner_extra={"related": [old, "entities/a/apt42"], "see_also": f"{old}.md",
                      "vendor": "Café Société"},
        winner_body=f"full article body. See [[{old}|copy]] and [copy]({old}.md).",
        loser_extra={"related": [new, "entities/b/other"]})
    assert m.main(["--vault", str(tmp_path)]) == 0
    winner = (wiki / f"{new}.md").read_text()
    fm = _fm(wiki, new)
    assert fm["related"] == ["entities/a/apt42", "entities/b/other"]   # no self-reference
    assert fm["see_also"] == f"{new}.md"
    # the header keeps its key order and writes non-ASCII text as-is
    assert list(fm)[:3] == ["type", "title", "published"]
    assert "vendor: Café Société\n" in winner
    assert winner.endswith(f"full article body. See [[{new}|copy]] and [copy]({new}.md).\n")
    assert _fm(wiki, old)["status"] == "tombstoned"


def test_markdown_link_helper_boundaries():
    m = _load()
    loser, winner = "sources/a", "sources/b"
    assert m._rewrite_refs("[x](sources/a)", loser, winner) == "[x](sources/b)"
    assert m._rewrite_refs("![x](sources/a.md)", loser, winner) == "![x](sources/a.md)"
    assert m._rewrite_refs("[x](mailto:sources/a)", loser, winner) == "[x](mailto:sources/a)"
    assert m._rewrite_refs("[x](#sources/a)", loser, winner) == "[x](#sources/a)"
    assert m._rewrite_refs("[x](sources/a/)", loser, winner) == "[x](sources/a/)"
    assert m._rewrite_refs("[x](a.md)", loser, winner, "sources") == "[x](b.md)"
    assert m._rewrite_refs("[x](a.md)", loser, winner, "other") == "[x](a.md)"
    # a path that sorts after the loser is still not the loser
    assert m._rewrite_refs("[x](zeta.md)", loser, winner, "sources") == "[x](zeta.md)"
    # a target carrying a query is a URL, even when its path normalizes onto the loser
    assert m._rewrite_refs("[x](sources/q?/../a)", loser, winner) == "[x](sources/q?/../a)"
    # a markdown link inside the YAML header is YAML, not a link
    assert m._rewrite_refs('---\nk: "[x](sources/a)"\n---\n', loser, winner) == (
        '---\nk: "[x](sources/a)"\n---\n')


# ------------------------------------------------- exact values (mutation-campaign gaps)


def test_a_vault_without_sources_does_not_wake_the_agent(tmp_path, capsys):
    assert _load().main(["--vault", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert out == 'same-story: no sources/ — nothing to do\n{"wakeAgent": false}\n'


def test_raw_basenames_are_exact_and_skip_empty_items():
    m = _load()
    # a leading separator yields an empty item first; it is skipped, not the end of the list
    assert m._raw_basenames(",raw/indicators/Story-One.md raw/x/plain") == ["story-one", "plain"]
    assert m._raw_basenames(["", "raw/a/b/Deep.MD.md", 7]) == ["deep.md", "7"]
    assert m._raw_basenames(None) == [] and m._raw_basenames("") == []


@pytest.mark.parametrize("path, slug", [
    ("/a/b/Story.HTML", "story"), ("/x/item.php", "item"), ("abs/2606.21349", "2606.21349"),
    ("/news/page.shtml", "page"), ("plain", "plain"),
])
def test_slug_strips_only_web_extensions(path, slug):
    assert _load()._slug_of(path) == slug


def test_redirect_hosts_are_matched_exactly():
    m = _load()
    real = "https://news.example/2026/07/story.html"
    for host in ("www.google.com", "google.com", "t.co", "www.href.li"):
        assert m._unwrap_redirect(f"https://{host}/url?q={real}") == real, host
    # only the first value of a repeated parameter is the target
    assert m._unwrap_redirect(f"https://google.com/url?url={real}&url=not-a-target") == real
    # a host that merely resembles a redirector is left alone
    for host in ("oogle.com", ".google.com", "evilgoogle.com"):
        wrapped = f"https://{host}/url?url={real}"
        assert m._unwrap_redirect(wrapped) == wrapped, host
    assert m._norm_url("//news.example/2026/07/story") is None     # no scheme -> no key


def test_group_keys_are_exact():
    m = _load()
    keys = m.group_keys({"raw": "raw/a/Item.md", "url": "https://www.outlet.example/2026/07/item.html",
                         "published": "2026-07-11T08:30:00Z"})
    assert keys == ["raw:item", "url:outlet.example/2026/07/item.html",
                    "hpd:outlet.example|item|2026-07-11"]


def test_page_title_comes_from_frontmatter_or_the_first_h1():
    m = _load()
    assert m._page_title({}, "\n- bullet\n> quote\n# Real Title \nbody") == "Real Title"
    assert m._page_title({}, "prose first\n# Late Title") == ""
    assert m._page_title({"title": "FM"}, "# Body") == "FM"


def _tokens(n: int, prefix: str) -> str:
    return " ".join(f"{prefix}{chr(97 + i)}word" for i in range(n))


@pytest.mark.parametrize("a, b, agree", [
    ("", "distinct words only", True),                                  # one side empty: no veto
    ("alphaword " + _tokens(3, "x"), "alphaword " + _tokens(4, "y"), True),    # 1 shared / 8 = .125
    ("alphaword " + _tokens(4, "x"), "alphaword " + _tokens(4, "y"), False),   # 1 shared / 9 < .12
    ("alphaword betaword " + _tokens(8, "x"), "alphaword betaword " + _tokens(8, "y"), True),  # 2 shared
    ("alphaword betaword gammaword " + _tokens(12, "x"),
     "alphaword betaword gammaword " + _tokens(12, "y"), True),                # 3 shared, low jaccard
])
def test_title_agreement_boundaries(a, b, agree):
    assert _load().titles_agree({"title": a}, {"title": b}) is agree


def test_merge_fm_keeps_single_values_scalar_and_drops_empty_unions():
    m = _load()
    assert m.merge_fm({"tags": "apt"}, {"tags": "APT"})["tags"] == "apt"
    assert m.merge_fm({"tags": "a"}, {"tags": "b"})["tags"] == ["a", "b"]


def _story(wiki, rel, *, raw="raw/x/story.md", url="https://outlet.example/2026/07/story.html",
           published="2026-07-11", title="Outlet reports breach at example corp", body="body",
           **extra):
    fm = {"type": "source", "title": title, "published": published, **extra}
    if raw:
        fm["raw"] = raw
    if url:
        fm["url"] = url
    _write(wiki, rel, fm, body=body)


def _summary(out: str) -> str:
    return [line for line in out.splitlines() if line.startswith("same-story:")][-1]


def test_merge_writes_exact_tombstone_and_summary(tmp_path, capsys):
    m = _load()
    wiki = tmp_path / "wiki"
    _story(wiki, "sources/b-winner", body="the longer body of the story")
    _story(wiki, "sources/a-loser", title="Outlet reports breach at example corp — Café", version=3)
    _story(wiki, "sources/c-loser", body="short")
    assert m.main(["--vault", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "SKIP oversized" not in out
    assert _summary(out) == "same-story: 1 duplicate group(s), 2 page(s) tombstoned, 0 citing page(s) rewritten"
    assert '"wakeAgent": false' in out
    a = (wiki / "sources/a-loser.md").read_text()
    assert a.startswith("---\ntype: source\n"), "the tombstone keeps the page's key order"
    assert "Café" in a, "the tombstone keeps non-ASCII text unescaped"
    assert _fm(wiki, "sources/a-loser")["version"] == 4
    assert _fm(wiki, "sources/c-loser")["version"] == 2
    assert _fm(wiki, "sources/a-loser")["superseded_by"] == "sources/b-winner"


def test_equal_bodies_pick_the_shorter_path(tmp_path):
    m = _load()
    wiki = tmp_path / "wiki"
    _story(wiki, "sources/a-much-longer-name", body="same")
    _story(wiki, "sources/b", body="same")
    assert m.main(["--vault", str(tmp_path)]) == 0
    assert _fm(wiki, "sources/a-much-longer-name")["superseded_by"] == "sources/b"


def test_pages_sharing_one_signal_type_never_merge(tmp_path, capsys):
    m = _load()
    wiki = tmp_path / "wiki"
    # two raw basenames in common, but distinct URLs: still only ONE signal type
    _story(wiki, "sources/a", raw="raw/x/one.md, raw/x/two.md", url="https://a.example/story-a")
    _story(wiki, "sources/b", raw="raw/y/one.md, raw/y/two.md", url="https://b.example/story-b")
    assert m.main(["--vault", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert _summary(out) == "same-story: 2 source pages scanned, no mergeable duplicate stories"
    assert '"wakeAgent": false' in out


def test_two_signal_types_are_enough(tmp_path):
    m = _load()
    wiki = tmp_path / "wiki"
    _story(wiki, "sources/a", published=None, body="longer body")      # raw + url, no hpd
    _story(wiki, "sources/b", published=None)
    assert m.main(["--vault", str(tmp_path)]) == 0
    assert _fm(wiki, "sources/b")["status"] == "tombstoned"


def test_pairs_seen_in_an_earlier_bucket_do_not_hide_later_pairs(tmp_path):
    m = _load()
    wiki = tmp_path / "wiki"
    # a and b share raw (bucket 1). c shares only url + hpd, so it pairs with a and b only in the
    # url and hpd buckets, where the already-seen (a, b) pair comes first.
    _story(wiki, "sources/a", body="the longest body of them all")
    _story(wiki, "sources/b")
    _story(wiki, "sources/c", raw=None)
    assert m.main(["--vault", str(tmp_path)]) == 0
    assert _fm(wiki, "sources/c")["status"] == "tombstoned"


def test_status_other_than_tombstoned_is_scanned_and_skipped_pages_do_not_stop_the_scan(tmp_path):
    m = _load()
    wiki = tmp_path / "wiki"
    src = wiki / "sources"
    src.mkdir(parents=True)
    (src / "0-vanished.md").symlink_to(src / "missing.md")                  # read raises first
    (src / "INDEX.md").write_text("---\ntype: index\n---\n")                 # skip-named
    _write(wiki, "sources/1-old", {"type": "source", "status": "tombstoned"})
    # "verified" sorts after "tombstoned"; lowercase names sort after INDEX.md
    _story(wiki, "sources/a", status="verified", body="longer body")
    _story(wiki, "sources/b", status="verified")
    assert m.main(["--vault", str(tmp_path)]) == 0
    assert _fm(wiki, "sources/b")["status"] == "tombstoned"


@pytest.mark.parametrize("size, oversized", [(200, True), (201, False)])
def test_huge_key_buckets_are_skipped_outright(tmp_path, capsys, size, oversized):
    m = _load()
    wiki = tmp_path / "wiki"
    for i in range(size):
        _story(wiki, f"sources/s{i:03d}", published=None)
    assert m.main(["--vault", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    if oversized:
        assert (f"  SKIP oversized group ({size} pages > 6) — likely a low-entropy key over-match, "
                f"NOT merged: sources/s000 + {size - 1} more") in out
        assert _summary(out) == (f"same-story: {size} source pages scanned, no mergeable duplicate "
                                 "stories (1 oversized group(s) skipped)")
    else:
        assert "SKIP" not in out
        assert _summary(out) == f"same-story: {size} source pages scanned, no mergeable duplicate stories"


def test_a_group_of_exactly_the_cap_merges(tmp_path, monkeypatch, capsys):
    m = _load()
    wiki = tmp_path / "wiki"
    monkeypatch.setenv("DEDUPE_STORY_MAX_GROUP", "2")
    _story(wiki, "sources/a", body="longer body")
    _story(wiki, "sources/b")
    assert m.main(["--vault", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "SKIP" not in out
    assert _fm(wiki, "sources/b")["status"] == "tombstoned"


def test_the_winner_need_not_sort_last(tmp_path):
    m = _load()
    wiki = tmp_path / "wiki"
    _story(wiki, "sources/a")
    _story(wiki, "sources/b")
    _story(wiki, "sources/z", body="the longest body wins")
    assert m.main(["--vault", str(tmp_path)]) == 0
    assert _fm(wiki, "sources/a")["status"] == _fm(wiki, "sources/b")["status"] == "tombstoned"


def test_a_vetoed_group_does_not_stop_later_groups_and_is_counted(tmp_path, capsys):
    m = _load()
    wiki = tmp_path / "wiki"
    _story(wiki, "sources/a1", raw="raw/one.md", url="https://x.example/one",
           title="Alpha ransomware campaign analysis")
    _story(wiki, "sources/a2", raw="raw/one.md", url="https://x.example/one",
           title="Quantum processor benchmark results")
    _story(wiki, "sources/b1", raw="raw/two.md", url="https://x.example/two", body="longer body")
    _story(wiki, "sources/b2", raw="raw/two.md", url="https://x.example/two")
    assert m.main(["--vault", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert _fm(wiki, "sources/b2")["status"] == "tombstoned"
    assert _summary(out) == ("same-story: 2 duplicate group(s), 1 page(s) tombstoned, "
                             "0 citing page(s) rewritten, 1 title-vetoed")


def test_dry_run_counts_every_group(tmp_path, capsys):
    m = _load()
    wiki = tmp_path / "wiki"
    for g in ("one", "two"):
        _story(wiki, f"sources/{g}-a", raw=f"raw/{g}.md", url=f"https://x.example/{g}", body="longer")
        _story(wiki, f"sources/{g}-b", raw=f"raw/{g}.md", url=f"https://x.example/{g}")
    assert m.main(["--vault", str(tmp_path), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert _summary(out) == ("same-story: 2 duplicate group(s), 2 page(s) would be tombstoned, "
                             "0 citing page(s) rewritten")
    assert '"wakeAgent": false' in out


def test_only_real_citations_count_as_rewritten(tmp_path, capsys):
    m = _load()
    wiki = tmp_path / "wiki"
    _story(wiki, "sources/win", body="longer body that cites [[sources/lose]]")
    _story(wiki, "sources/lose", body="cites itself [[sources/lose]]")
    (wiki / "0-vanished.md").symlink_to(wiki / "missing.md")                 # unreadable, sorts first
    _write(wiki, "notes/prose", {"type": "note"}, body="mentions lose in prose only")
    _write(wiki, "notes/cite", {"type": "note"}, body="see [[sources/lose]]")
    assert m.main(["--vault", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert _summary(out) == "same-story: 1 duplicate group(s), 1 page(s) tombstoned, 1 citing page(s) rewritten"
    assert "[[sources/win]]" in (wiki / "notes/cite.md").read_text()


def test_a_page_listing_one_raw_basename_twice_does_not_crowd_out_real_duplicates(
        tmp_path, monkeypatch, capsys):
    """v0.15.33 re-verification B1: an earlier cross-pack merge leaves its winner with two raw
    paths of one basename. That page sat twice in its own bucket, paired with itself and became a
    one-page group that took the batch slot, so the real duplicate behind it never merged."""
    m = _load()
    wiki = tmp_path / "wiki"
    monkeypatch.setenv("DEDUPE_STORY_BATCH", "1")
    _story(wiki, "sources/a-merged", raw=["packa/raw/x.md", "packb/raw/x.md"],
           url="https://outlet.example/a")
    _story(wiki, "sources/b1", raw="raw/y.md", url="https://outlet.example/b", body="longer body")
    _story(wiki, "sources/b2", raw="raw/y.md", url="https://outlet.example/b")
    assert m.main(["--vault", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert _fm(wiki, "sources/b2")["status"] == "tombstoned"
    assert _summary(out) == "same-story: 1 duplicate group(s), 1 page(s) tombstoned, 0 citing page(s) rewritten"


def test_a_group_joined_through_a_later_root_keeps_every_member(tmp_path, capsys):
    """Union-find must follow a root that sorts before its child. Buckets: raw x (a, z) links
    a to z first, then raw y (a, b) re-roots z under b, which sorts before z."""
    m = _load()
    wiki = tmp_path / "wiki"
    _story(wiki, "sources/a", raw=["raw/x.md", "raw/y.md"], body="the longest body of the three")
    _story(wiki, "sources/b", raw="raw/y.md")
    _story(wiki, "sources/z", raw="raw/x.md")
    assert m.main(["--vault", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert [_fm(wiki, f"sources/{p}").get("status") for p in "bz"] == ["tombstoned", "tombstoned"]
    assert _summary(out) == "same-story: 1 duplicate group(s), 2 page(s) tombstoned, 0 citing page(s) rewritten"


def test_an_oversized_bucket_does_not_stop_later_buckets(tmp_path, capsys):
    m = _load()
    wiki = tmp_path / "wiki"
    for i in range(201):   # one shared url bucket of 201 pages, scanned first
        _story(wiki, f"sources/a{i:03d}", raw=f"raw/a{i}.md")
    _story(wiki, "sources/z1", raw="raw/z.md", url="https://other.example/2026/07/z.html",
           body="the longer body")
    _story(wiki, "sources/z2", raw="raw/z.md", url="https://other.example/2026/07/z.html")
    assert m.main(["--vault", str(tmp_path)]) == 0
    assert _fm(wiki, "sources/z2")["status"] == "tombstoned"
    assert _fm(wiki, "sources/z1").get("status") != "tombstoned"


def test_a_one_page_group_is_dropped_and_reported_never_merged(capsys):
    """okengine#1171: union-find only groups merged pairs, so a singleton is an invariant break. It
    must not take a batch slot as a "duplicate" of nothing, and it must be visible."""
    m = _load()
    groups = {"b": ["sources/b2", "sources/b1"], "x": ["sources/x"], "a": ["sources/a1", "sources/a2"]}
    assert m._merge_groups(groups) == [["sources/a1", "sources/a2"], ["sources/b1", "sources/b2"]]
    err = capsys.readouterr().err
    assert "one-page group" in err and "sources/x" in err
    assert m._merge_groups({"y": ["sources/y1", "sources/y2"]}) == [["sources/y1", "sources/y2"]]
    assert capsys.readouterr().err == ""
