import importlib.util
import json
import os
import runpy
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MOD = REPO / "scripts" / "cron" / "feed_fetch.py"


def _load(monkeypatch, allow_private: bool = False):
    if allow_private:
        monkeypatch.setenv("FEED_ALLOW_PRIVATE_NETS", "1")
    else:
        monkeypatch.delenv("FEED_ALLOW_PRIVATE_NETS", raising=False)
    sys.modules.pop("feed_fetch", None)
    spec = importlib.util.spec_from_file_location("feed_fetch", MOD)
    m = importlib.util.module_from_spec(spec)
    sys.modules["feed_fetch"] = m
    spec.loader.exec_module(m)
    return m


def test_fetch_refuses_loopback_by_default(monkeypatch):
    m = _load(monkeypatch)
    with pytest.raises(ValueError) as ei:
        m.fetch("http://127.0.0.1:8080/feed.xml")
    assert "non-public" in str(ei.value)


def test_fetch_refuses_non_http_scheme(monkeypatch):
    m = _load(monkeypatch)
    with pytest.raises(ValueError) as ei:
        m.fetch("file:///etc/passwd")
    assert "unsupported" in str(ei.value)


def test_feed_xml_rejects_dtd_and_oversized_documents(monkeypatch):
    m = _load(monkeypatch)
    malicious = b'<!DOCTYPE rss [<!ENTITY x "boom">]><rss><channel>&x;</channel></rss>'
    with pytest.raises(m.ET.ParseError, match="DTD/entity"):
        m._safe_xml_fromstring(malicious)
    with pytest.raises(m.ET.ParseError, match="10 MiB"):
        m._safe_xml_fromstring(b" " * (m.MAX_XML_BYTES + 1))


# ─── conditional GET + backoff (okengine#2) ────────────────────────────

import email.message  # noqa: E402
import urllib.error  # noqa: E402


class _FakeResp:
    def __init__(self, body=b"<rss><channel></channel></rss>", headers=None):
        self._body = body
        self.headers = headers or {}

    def read(self, size):
        return self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(code, retry_after=None):
    hdrs = email.message.Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after
    return urllib.error.HTTPError("http://feeds.example.test/rss", code, "err", hdrs, None)


def test_fetch_sends_conditional_headers(monkeypatch):
    m = _load(monkeypatch, allow_private=True)
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["headers"] = {k.lower(): v for k, v in req.headers.items()}
        return _FakeResp()

    monkeypatch.setattr(m, "_open_feed", fake_urlopen)
    m.fetch("http://feeds.example.test/rss",
            {"etag": '"abc"', "last_modified": "Wed, 01 Jan 2025 00:00:00 GMT"})
    assert captured["headers"]["if-none-match"] == '"abc"'
    assert captured["headers"]["if-modified-since"] == "Wed, 01 Jan 2025 00:00:00 GMT"


def test_fetch_returns_validators(monkeypatch):
    m = _load(monkeypatch, allow_private=True)
    resp = _FakeResp(headers={"ETag": '"xyz"', "Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT"})
    monkeypatch.setattr(m, "_open_feed", lambda req, timeout=None: resp)
    body, validators = m.fetch("http://feeds.example.test/rss")
    assert b"channel" in body
    assert validators == {"etag": '"xyz"', "last_modified": "Wed, 01 Jan 2025 00:00:00 GMT"}


def test_fetch_304_raises_not_modified(monkeypatch):
    m = _load(monkeypatch, allow_private=True)

    def raise_304(req, timeout=None):
        raise _http_error(304)

    monkeypatch.setattr(m, "_open_feed", raise_304)
    with pytest.raises(m.NotModified):
        m.fetch("http://feeds.example.test/rss", {"etag": '"abc"'})


def test_fetch_retries_on_503_then_succeeds(monkeypatch):
    m = _load(monkeypatch, allow_private=True)
    slept = []
    monkeypatch.setattr(m.time, "sleep", lambda s: slept.append(s))
    calls = {"n": 0}

    def flaky(req, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _http_error(503, retry_after="0")
        return _FakeResp()

    monkeypatch.setattr(m, "_open_feed", flaky)
    body, _ = m.fetch("http://feeds.example.test/rss")
    assert calls["n"] == 2          # retried once
    assert slept == [0.0]           # honored Retry-After: 0
    assert b"channel" in body


def test_fetch_gives_up_after_max_retries(monkeypatch):
    m = _load(monkeypatch, allow_private=True)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)

    def always_503(req, timeout=None):
        raise _http_error(503, retry_after="0")

    monkeypatch.setattr(m, "_open_feed", always_503)
    with pytest.raises(urllib.error.HTTPError):
        m.fetch("http://feeds.example.test/rss")


def test_retry_after_caps_and_parses(monkeypatch):
    m = _load(monkeypatch, allow_private=True)
    assert m._retry_after(_http_error(503, retry_after="5"), 0) == 5.0
    assert m._retry_after(_http_error(503, retry_after="9999"), 0) == float(m.MAX_BACKOFF_S)
    # no Retry-After -> exponential backoff, capped
    assert m._retry_after(_http_error(503), 1) == 2.0


def test_opml_provenance_error_categories_and_latency(monkeypatch, tmp_path, capsys):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text(
        "<opml><body>"
        '<outline title="Fallback" xmlurl="https://one.test/rss" '
        'source_kind="secondary" independent_origin="no"/>'
        '<outline xmlUrl="https://two.test/rss" sourceKind="invalid" '
        'independentOrigin="maybe"/>'
        "<outline text=\"No URL\"/>"
        "</body></opml>"
    )
    rows = m.load_opml_sources(opml)
    assert rows[0]["label"] == "Fallback"
    assert rows[0]["origin_class"] == "secondary", "the legacy OPML attribute still reads"
    assert rows[0]["independent_origin"] is False
    assert rows[1]["label"] == "https://two.test/rss"
    assert rows[1]["origin_class"] == "unknown"
    assert rows[1]["independent_origin"] is None
    assert m.load_opml(opml) == [
        ("Fallback", "https://one.test/rss"),
        ("https://two.test/rss", "https://two.test/rss"),
    ]
    broken = tmp_path / "broken.opml"
    broken.write_text("<opml>")
    assert m.load_opml_sources(broken) == []
    assert "cannot read OPML" in capsys.readouterr().err

    assert m._error_category(_http_error(404)) == "http-404"
    assert m._error_category(TimeoutError()) == "timeout"
    assert m._error_category(ValueError()) == "policy-or-config"
    assert m._error_category(OSError()) == "network-or-io"
    now = datetime(2026, 7, 30, tzinfo=timezone.utc)
    items = [
        {"published": "2026-07-29T00:00:00"},
        {"published": "bad"},
        {"published": "2026-08-01T00:00:00Z"},
    ]
    assert m._publication_latency_ms(items, now) == 86_400_000
    assert m._publication_latency_ms([{"published": "bad"}], now) is None


def test_retry_after_http_dates_and_invalid_header(monkeypatch):
    m = _load(monkeypatch, allow_private=True)
    future = datetime.now(timezone.utc) + timedelta(seconds=5)
    value = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
    delay = m._retry_after(_http_error(503, value), 0)
    assert 0 <= delay <= 5
    assert m._retry_after(_http_error(503, "not a date"), 2) == 4.0
    assert m._retry_after(_http_error(503, "-3"), 0) == 0.0
    monkeypatch.setattr(
        m, "parsedate_to_datetime", lambda _value: datetime(2026, 7, 30)
    )
    monkeypatch.setattr(
        m,
        "datetime",
        type(
            "FixedDateTime",
            (),
            {
                "now": staticmethod(
                    lambda _tz=None: datetime(2026, 7, 29, tzinfo=timezone.utc)
                )
            },
        ),
    )
    assert m._retry_after(_http_error(503, "date"), 0) == 60.0


def test_fetch_dns_public_address_nonretry_and_unreachable(monkeypatch):
    m = _load(monkeypatch)
    monkeypatch.setattr(
        m.socket,
        "getaddrinfo",
        lambda *_a, **_kw: (_ for _ in ()).throw(socket.gaierror("dns")),
    )
    with pytest.raises(ValueError, match="cannot resolve"):
        m.fetch("https://feed.test/rss")

    monkeypatch.setattr(
        m.socket,
        "getaddrinfo",
        lambda *_a, **_kw: [
            (m.socket.AF_INET, m.socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))
        ],
    )
    from unittest.mock import create_autospec
    monkeypatch.setattr(m.socket, "create_connection", create_autospec(
        m.socket.create_connection, side_effect=OSError("offline")))
    with pytest.raises(OSError, match="offline"):
        m.fetch("https://feed.test/rss")

    monkeypatch.setattr(m, "MAX_RETRIES", 0)
    with pytest.raises(RuntimeError, match="unreachable"):
        m.fetch("https://feed.test/rss")


def test_date_json_rss_and_atom_parsing_edges(monkeypatch):
    m = _load(monkeypatch)
    assert m.parse_date(None) == ""
    assert m.parse_date("not a date") == "not a date"
    assert m.parse_date("2026-07-30T01:02:03") == "2026-07-30T01:02:03+00:00"
    assert m._t(None) == ""
    assert m.parse_items(b"{bad", 5) == []
    assert m.parse_items(b'{"version":"other","items":[]}', 5) == []
    assert m.parse_items(b'["not-a-feed"]', 5) == []
    feed = {
        "version": "https://jsonfeed.org/version/1.1",
        "language": "fr",
        "items": [
            "skip",
            {
                "author": {"name": "Solo"},
                "external_url": "https://external.test",
                "content_html": "<p>Body</p>",
                "date_published": "2026-07-30",
                "attachments": ["bad", {"url": "https://file.test/a"}],
            },
        ],
    }
    item = m.parse_items(json.dumps(feed).encode(), 5)[0]
    assert item["authors"] == ["Solo"]
    assert item["link"] == "https://external.test"
    assert item["language"] == "fr"
    assert item["enclosures"] == ["https://file.test/a"]

    assert m.parse_items(b"<broken", 5) == []
    rss = b"""<rss><channel><language>en</language><item>
      <link>https://item.test</link><title>T</title><description>S</description>
      <category>One</category><category></category>
      <author>Alice</author><creator>Bob</creator>
      <enclosure url="https://file.test/x"/><enclosure/>
    </item></channel></rss>"""
    item = m.parse_items(rss, 5)[0]
    assert item["id"] == "https://item.test"
    assert item["authors"] == ["Alice", "Bob"]
    assert item["tags"] == ["One"]

    atom = f"""<feed xmlns="http://www.w3.org/2005/Atom" xml:lang="de">
      <entry><id>x</id><title>T</title><link href="https://fallback.test"/>
      <content>Body</content><updated>2026-07-30T00:00:00Z</updated>
      <author><name>Alice</name></author><author><name/></author>
      <category term="tag"/><category/>
      <link rel="enclosure" href="https://file.test/x"/>
      <link rel="enclosure"/></entry></feed>""".encode()
    item = m.parse_items(atom, 5)[0]
    assert item["link"] == "https://fallback.test"
    assert item["summary"] == "Body"
    assert item["language"] == "de"
    assert item["authors"] == ["Alice"]
    assert item["tags"] == ["tag"]
    assert item["enclosures"] == ["https://file.test/x"]
    alternate = f"""<feed xmlns="http://www.w3.org/2005/Atom">
      <entry><link rel="alternate" href="https://alternate.test"/>
      <summary>Summary</summary></entry></feed>""".encode()
    assert m.parse_items(alternate, 5)[0]["link"] == "https://alternate.test"
    assert m.parse_items(alternate, 5)[0]["summary"] == "Summary"
    assert m.parse_items(b"<root/>", 5) == []


def test_state_pruning_slug_and_duplicate_write(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    state_path = tmp_path / "state.json"
    state_path.write_text("{bad")
    assert m.load_state(state_path) == {"seen": {}}
    assert m.load_state(tmp_path / "missing.json") == {"seen": {}}

    monkeypatch.setattr(m, "MAX_STATE_ENTRIES", 2)
    state = {
        "seen": {"a": "1", "b": "3", "c": "2"},
        "captures": {
            "a": {"retrieved_at": "1"},
            "b": {"retrieved_at": "3"},
            "c": {"retrieved_at": "2"},
            "orphan": {"retrieved_at": "9"},
        },
    }
    m.save_state(state_path, state)
    saved = json.loads(state_path.read_text())
    assert list(saved["seen"]) == ["b", "c"]
    assert set(saved["captures"]) == {"b", "c"}
    assert m.slugify("") == "untitled"
    assert len(m.slugify("A" * 200)) == 80

    out = tmp_path / "raw"
    item = {"id": "same", "title": "", "summary": "", "published": ""}
    first = m.write_item(out, "Feed", item, "")
    second = m.write_item(out, "Feed", item, "")
    third = m.write_item(out, "Feed", item, "")
    assert first and second and third is None


def test_main_capture_requires_destination(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text(
        '<opml><body><outline text="Feed" xmlUrl="https://feed.test/rss"/></body></opml>'
    )
    with pytest.raises(SystemExit):
        m.main(["--opml", str(opml), "--capture-full-text"])


def test_main_not_modified_parse_empty_and_telemetry_errors(
    monkeypatch, tmp_path, capsys
):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text(
        "<opml><body>"
        '<outline text="Unchanged" xmlUrl="https://unchanged.test/rss"/>'
        '<outline text="Empty" xmlUrl="https://empty.test/rss"/>'
        '<outline text="Good" xmlUrl="https://good.test/rss"/>'
        "</body></opml>"
    )
    rss = b"<rss><channel><item><guid>one</guid><title>Good</title></item></channel></rss>"

    def fetch(url, _state=None):
        if "unchanged" in url:
            raise m.NotModified()
        if "empty" in url:
            return b"<root/>", {}
        return rss, {}

    monkeypatch.setattr(m, "fetch", fetch)
    monkeypatch.setattr(
        m.collection_ledger,
        "register_sources",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("registry down")),
    )
    monkeypatch.setattr(
        m.collection_ledger,
        "append_attempt",
        lambda *_a, **_kw: (_ for _ in ()).throw(ValueError("attempt down")),
    )
    ledger = tmp_path / "ledger"
    assert m.main([
        "--opml", str(opml), "--state", str(tmp_path / "state.json"),
        "--collection-ledger", str(ledger),
    ]) == 0
    output = capsys.readouterr().out
    assert "1 unchanged (304)" in output
    assert "0 items parsed" in output
    assert "source registry" in output
    assert "attempt down" in output


def test_main_capture_metadata_nonremoval_error_and_digest(
    monkeypatch, tmp_path, capsys
):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text(
        "<opml><body>"
        '<outline text="Rich" xmlUrl="https://rich.test/rss"/>'
        '<outline text="Dead" xmlUrl="https://dead.test/rss"/>'
        "</body></opml>"
    )
    rich = b"""<rss><channel><item><guid>rich</guid><title>Rich</title>
      <link>https://article.test/rich</link><description>Useful summary</description>
      <pubDate>Thu, 30 Jul 2026 10:00:00 GMT</pubDate></item></channel></rss>"""
    dead = b"""<rss><channel><item><guid>dead</guid><title>Dead</title>
      <link>https://article.test/dead</link></item></channel></rss>"""
    monkeypatch.setattr(
        m, "fetch", lambda url, _state=None: (dead if "dead" in url else rich, {})
    )

    def capture(_root, url, *, native_id, publisher, previous, observed_at):
        if "dead" in url:
            raise m.web_capture.CaptureError("parse", "bad document")
        state = {
            "content_hash": "a" * 64,
            "canonical_url": url,
            "final_url": url,
            "object_ref": "objects/a",
            "revision_ref": "revisions/a",
        }
        return m.web_capture.CaptureResult(
            url, url, url, "a" * 64, "a" * 64, "text/html", observed_at,
            "objects/a", "revisions/a", "Captured", "Rich",
            "Author", "en", "license", ["tag"], True, state,
        )

    monkeypatch.setattr(m.web_capture, "capture", capture)
    monkeypatch.setattr(
        m.web_capture, "dead_letter", lambda *_a, **_kw: "dead/letter.json"
    )
    assert m.main([
        "--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
        "--capture-dir", str(tmp_path / "captures"), "--capture-full-text",
        "--state", str(tmp_path / "state.json"), "--digest",
    ]) == 0
    output = capsys.readouterr().out
    assert "# Feed digest" in output
    assert "## Rich" in output and "*Published:" in output
    assert "<https://article.test/rich>" in output
    assert "Useful summary" in output
    rich_page = next((tmp_path / "raw").glob("*rich*.md")).read_text()
    assert 'authors: ["Author"]' in rich_page
    assert 'source_tags: ["tag"]' in rich_page
    assert "language: \"en\"" in rich_page
    assert "license: \"license\"" in rich_page


def test_digest_with_unparseable_feed_reports_failure(monkeypatch, tmp_path, capsys):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text(
        '<opml><body><outline text="Feed" xmlUrl="https://feed.test/rss"/></body></opml>'
    )
    monkeypatch.setattr(m, "fetch", lambda *_a: (b"<root/>", {}))
    assert m.main(["--opml", str(opml), "--digest"]) == 1
    output = capsys.readouterr().out
    assert "0 new items" in output
    assert "wakeAgent" not in output


def test_digest_item_without_link_and_first_capture_removal(
    monkeypatch, tmp_path, capsys
):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text(
        '<opml><body><outline text="Feed" xmlUrl="https://feed.test/rss"/></body></opml>'
    )
    rss = b"""<rss><channel><item><guid>id-only</guid><title>No Link</title>
      <description>Summary</description><pubDate>Thu, 30 Jul 2026 10:00:00 GMT</pubDate>
      </item></channel></rss>"""
    monkeypatch.setattr(m, "fetch", lambda *_a: (rss, {}))
    assert m.main(["--opml", str(opml), "--digest"]) == 0
    output = capsys.readouterr().out
    assert "### No Link" in output and "<http" not in output

    linked = rss.replace(
        b"</item>", b"<link>https://article.test/gone</link></item>"
    )
    monkeypatch.setattr(m, "fetch", lambda *_a: (linked, {}))
    monkeypatch.setattr(
        m.web_capture,
        "capture",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            m.web_capture.CaptureError("upstream-removed", "gone")
        ),
    )
    monkeypatch.setattr(
        m.web_capture, "dead_letter", lambda *_a, **_kw: "dead/gone.json"
    )
    assert m.main([
        "--opml", str(opml), "--capture-full-text",
        "--capture-dir", str(tmp_path / "captures"),
        "--state", str(tmp_path / "removed-state.json"),
    ]) == 0


def test_script_entrypoint_empty_opml(monkeypatch, tmp_path):
    opml = tmp_path / "empty.opml"
    opml.write_text("<opml><body/></opml>")
    monkeypatch.setattr(sys, "argv", ["feed_fetch.py", "--opml", str(opml)])
    with pytest.raises(SystemExit) as error:
        runpy.run_path(str(MOD), run_name="__main__")
    assert error.value.code == 0


def test_empty_opml_is_clean_noop(monkeypatch, tmp_path):
    """Empty/absent feeds.opml is the safe out-of-the-box default (crons ship
    enabled, feeds ship empty). main() must return 0, not 1 — otherwise the
    scheduled feed-fetch cron logs a failure every run on a fresh install."""
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text('<?xml version="1.0"?><opml version="2.0"><head>'
                    '<title>t</title></head><body></body></opml>')
    rc = m.main(["--opml", str(opml), "--out-dir", str(tmp_path / "out"),
                 "--state", str(tmp_path / "s.json"), "--source-tag", "test"])
    assert rc == 0
    # absent file is also a no-op (returns 0), not a crash
    rc2 = m.main(["--opml", str(tmp_path / "missing.opml"),
                  "--out-dir", str(tmp_path / "out"), "--source-tag", "test"])
    assert rc2 == 0


def test_feed_attempts_record_success_failure_and_source_class(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text('<?xml version="1.0"?><opml><body>'
                    '<outline text="Official" xmlUrl="https://official.test/rss" '
                    'sourceKind="primary" independentOrigin="true"/>'
                    '<outline text="Broken" xmlUrl="https://broken.test/rss"/>'
                    '</body></opml>')
    rss = b'<rss><channel><item><guid>1</guid><title>One</title>' \
          b'<pubDate>Sat, 18 Jul 2026 10:00:00 GMT</pubDate></item></channel></rss>'

    def fetch(url, _validators=None):
        if "broken" in url:
            raise TimeoutError("private details must not enter telemetry")
        return rss, {"etag": "private-checkpoint"}

    monkeypatch.setattr(m, "fetch", fetch)
    ledger = tmp_path / "ledger"
    assert m.main(["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
                   "--state", str(tmp_path / "state.json"),
                   "--collection-ledger", str(ledger)]) == 0
    attempts = m.collection_ledger.load_attempts(ledger,
        now=datetime.now(timezone.utc))
    assert [row["outcome"] for row in attempts] == ["success", "failure"]
    assert attempts[0]["fetched"] == 1 and attempts[0]["accepted"] == 1
    assert attempts[1]["error_category"] == "timeout"
    assert "private details" not in next(ledger.glob("attempts-*.ndjson")).read_text()
    sources = m.collection_ledger.load_sources(ledger)
    official = next(row for row in sources if row["label"] == "Official")
    assert official["origin_class"] == "primary" and official["independent_origin"] is True


def test_raw_feed_landing_uses_channel_not_final_source_kind(monkeypatch, tmp_path):
    """Raw feed landing files should not carry a domain final-classification value.
    The ingest step assigns source_kind from the pack schema."""
    m = _load(monkeypatch)
    out = tmp_path / "raw"
    p = m.write_item(out, "Example Feed", {
        "title": "Example Item",
        "link": "https://example.test/item",
        "summary": "Short summary",
        "published": "2026-06-23T12:00:00+00:00",
    }, "test")
    text = p.read_text(encoding="utf-8")
    assert "source_channel: feed" in text
    assert "source_kind: feed" not in text


def test_same_title_items_do_not_overwrite_each_other(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    out = tmp_path / "raw"
    base = {"title": "Same title", "summary": "x", "published": "2026-07-18T10:00:00Z"}
    one = m.write_item(out, "Feed", {**base, "id": "one", "link": "https://x.test/1"}, "")
    two = m.write_item(out, "Feed", {**base, "id": "two", "link": "https://x.test/2"}, "")
    assert one != two and one.exists() and two.exists()


def test_json_feed_preserves_rich_item_metadata(monkeypatch):
    m = _load(monkeypatch)
    items = m.parse_items(b'''{
      "version":"https://jsonfeed.org/version/1.1", "language":"en",
      "items":[{"id":"n1","url":"https://example.test/a","title":"A",
        "content_text":"Body","date_modified":"2026-07-18T10:00:00Z",
        "authors":[{"name":"Analyst"}],"tags":["APT"],
        "attachments":[{"url":"https://example.test/a.pdf"}]}]}''', 5)
    assert items[0]["authors"] == ["Analyst"]
    assert items[0]["tags"] == ["APT"] and items[0]["language"] == "en"
    assert items[0]["enclosures"] == ["https://example.test/a.pdf"]


def test_full_text_capture_is_opt_in_and_revisions_land_separately(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text('<?xml version="1.0"?><opml><body><outline text="Example" '
                    'xmlUrl="https://feed.example/rss"/></body></opml>')
    rss = b'''<rss><channel><item><guid>n1</guid><title>Report</title>
      <link>https://news.example/a</link><description>Summary</description>
      <pubDate>Fri, 18 Jul 2026 10:00:00 GMT</pubDate></item></channel></rss>'''
    monkeypatch.setattr(m, "fetch", lambda _url, _state=None: (rss, {}))
    hashes = iter(["a" * 64, "b" * 64])

    def fake_capture(_root, url, *, native_id, publisher, previous, observed_at):
        digest = next(hashes)
        state = {"content_hash": digest, "canonical_url": url, "final_url": url,
                 "object_ref": f"objects/{digest}.html", "revision_ref": f"revisions/{digest}.json"}
        return m.web_capture.CaptureResult(url, url, url, digest, digest, "text/html", observed_at,
                                           state["object_ref"], state["revision_ref"],
                                           f"full text {digest[0]}", "Report", "", "", "", [],
                                           digest != previous.get("content_hash"), state)

    monkeypatch.setattr(m.web_capture, "capture", fake_capture)
    args = ["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
            "--state", str(tmp_path / "state.json"), "--capture-full-text"]
    assert m.main(args) == 0
    assert m.main(args) == 0
    pages = sorted((tmp_path / "raw").glob("*.md"))
    assert len(pages) == 2 and any("revision-" in page.name for page in pages)
    initial = next(page for page in pages if "revision-" not in page.name)
    assert "## Captured content" in initial.read_text()
    assert "content_hash: " + "a" * 64 in initial.read_text()


def test_feed_metadata_correction_creates_revision_when_bytes_are_unchanged(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text('<?xml version="1.0"?><opml><body><outline text="Example" '
                    'xmlUrl="https://feed.example/rss"/></body></opml>')
    titles = iter(("Report", "Correction: Report"))

    def fake_fetch(_url, _state=None):
        title = next(titles)
        return (f'''<rss><channel><item><guid>n1</guid><title>{title}</title>
          <link>https://news.example/a</link><description>Summary</description>
          <pubDate>Fri, 18 Jul 2026 10:00:00 GMT</pubDate></item></channel></rss>'''.encode(), {})

    def unchanged_capture(_root, url, *, native_id, publisher, previous, observed_at):
        digest = "a" * 64
        state = {"content_hash": digest, "canonical_url": url, "final_url": url,
                 "object_ref": f"objects/{digest}.html",
                 "revision_ref": f"revisions/{digest}.json"}
        return m.web_capture.CaptureResult(url, url, url, digest, digest, "text/html", observed_at,
                                           state["object_ref"], state["revision_ref"], "same text",
                                           "Report", "", "", "", [], not previous, state)

    monkeypatch.setattr(m, "fetch", fake_fetch)
    monkeypatch.setattr(m.web_capture, "capture", unchanged_capture)
    args = ["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
            "--state", str(tmp_path / "state.json"), "--capture-full-text"]
    assert m.main(args) == 0
    assert m.main(args) == 0
    pages = sorted((tmp_path / "raw").glob("*.md"))
    assert len(pages) == 2
    correction = next(page for page in pages if "revision-" in page.name).read_text()
    assert "source_correction: true" in correction
    assert "content_hash: " + "a" * 64 in correction


def test_upstream_removal_after_capture_creates_retraction_revision(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text('<?xml version="1.0"?><opml><body><outline text="Example" '
                    'xmlUrl="https://feed.example/rss"/></body></opml>')
    rss = b'''<rss><channel><item><guid>n1</guid><title>Report</title>
      <link>https://news.example/a</link><description>Summary</description>
      <pubDate>Fri, 18 Jul 2026 10:00:00 GMT</pubDate></item></channel></rss>'''
    monkeypatch.setattr(m, "fetch", lambda _url, _state=None: (rss, {}))
    calls = {"count": 0}

    def capture_then_remove(_root, url, *, native_id, publisher, previous, observed_at):
        calls["count"] += 1
        if calls["count"] >= 2:
            raise m.web_capture.CaptureError("upstream-removed", "HTTP 410")
        digest = "a" * 64
        state = {"content_hash": digest, "canonical_url": url, "final_url": url,
                 "object_ref": f"objects/{digest}.html",
                 "revision_ref": f"revisions/{digest}.json"}
        return m.web_capture.CaptureResult(url, url, url, digest, digest, "text/html", observed_at,
                                           state["object_ref"], state["revision_ref"], "text",
                                           "Report", "", "", "", [], True, state)

    monkeypatch.setattr(m.web_capture, "capture", capture_then_remove)
    args = ["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
            "--state", str(tmp_path / "state.json"), "--capture-full-text"]
    assert m.main(args) == 0
    assert m.main(args) == 0
    assert m.main(args) == 0
    pages = sorted((tmp_path / "raw").glob("*.md"))
    assert len(pages) == 2
    removed = next(page for page in pages if "revision-" in page.name).read_text()
    assert "source_retraction: true" in removed
    assert "capture_dead_letter:" in removed


def _run_publisher_feeds(monkeypatch, tmp_path, outlines: str) -> dict[str, str]:
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text(f"<opml><body>{outlines}</body></opml>")

    def fetch(url, _state=None):
        slug = url.split("//")[1].split(".")[0]
        return (f"<rss><channel><item><guid>{slug}</guid><title>{slug}</title>"
                f"<link>https://article.test/{slug}</link></item></channel></rss>").encode(), {}

    monkeypatch.setattr(m, "fetch", fetch)
    assert m.main(["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
                   "--state", str(tmp_path / "state.json")]) == 0
    return {p.name: p.read_text() for p in (tmp_path / "raw").glob("*.md")}


def test_declared_publisher_reaches_the_raw_frontmatter(monkeypatch, tmp_path):
    """REGRESSION (okengine#862): feed raws carried only `source_feed`, the prompt (correctly)
    forbids a feed label as `publisher`, so raw-backfill guessed one from the URL — 162
    `missing required field(s): publisher` rejections on one live vault in 3 days."""
    pages = _run_publisher_feeds(monkeypatch, tmp_path,
                                 '<outline text="arXiv cs.CL" xmlUrl="https://cscl.test/rss"'
                                 ' publisher="arXiv"/>')
    (page,) = pages.values()
    assert 'publisher: "arXiv"' in page
    assert 'source_feed: "arXiv cs.CL"' in page, "feed label stays in source_feed, not publisher"


def test_undeclared_publisher_is_never_inferred(monkeypatch, tmp_path):
    """NEGATIVE: no attribute (or a blank one) writes no `publisher:` line — the feed label is
    never promoted to a publisher."""
    pages = _run_publisher_feeds(
        monkeypatch, tmp_path,
        '<outline text="Some Feed" xmlUrl="https://plain.test/rss"/>'
        '<outline text="Blank" xmlUrl="https://blank.test/rss" publisher="  "/>')
    assert len(pages) == 2
    assert all("publisher:" not in page for page in pages.values())


# --- okengine#882: one bad item link must not abort the feed run ------------------------------

_TWO_ITEMS = """<rss><channel>
  <item><guid>bad</guid><title>Bad Link</title><link>https://article.test/bad</link></item>
  <item><guid>good</guid><title>Good Link</title><link>https://article.test/good</link></item>
</channel></rss>""".encode()


def _capture_result(m, url, observed_at):
    state = {"content_hash": "a" * 64, "canonical_url": url, "final_url": url,
             "object_ref": "objects/a", "revision_ref": "revisions/a"}
    return m.web_capture.CaptureResult(
        url, url, url, "a" * 64, "a" * 64, "text/html", observed_at, "objects/a",
        "revisions/a", "Captured", "Good", "", "", "", [], True, state)


def test_capture_unicode_error_dead_letters_that_item_and_continues(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text('<opml><body><outline text="Feed" xmlUrl="https://feed.test/rss"/></body></opml>')
    monkeypatch.setattr(m, "fetch", lambda *_a: (_TWO_ITEMS, {}))
    attempted = []

    def capture(_root, url, *, native_id, publisher, previous, observed_at):
        attempted.append(url)
        if url.endswith("/bad"):
            raise UnicodeEncodeError("ascii", "/ü", 1, 2, "ordinal not in range(128)")
        return _capture_result(m, url, observed_at)

    monkeypatch.setattr(m.web_capture, "capture", capture)
    captures = tmp_path / "captures"
    assert m.main(["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
                   "--capture-dir", str(captures), "--capture-full-text",
                   "--state", str(tmp_path / "state.json")]) == 0
    assert attempted == ["https://article.test/bad", "https://article.test/good"]
    assert list((tmp_path / "raw").glob("*good*.md")), "the item after the bad link was lost"
    letters = [json.loads(p.read_text()) for p in captures.glob("dead-letter/*/*.json")]
    assert [(d["requested_url"], d["category"]) for d in letters] == [
        ("https://article.test/bad", "invalid-url")]
    assert "UnicodeEncodeError" in letters[0]["error"]


def test_feed_run_captures_an_iri_link_through_the_real_capture_path(monkeypatch, tmp_path):
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text('<opml><body><outline text="Feed" xmlUrl="https://feed.test/rss"/></body></opml>')
    rss = """<rss><channel><item><guid>iri</guid><title>Umlaut</title>
      <link>https://article.test/nachrichten/über-uns</link></item></channel></rss>""".encode()
    monkeypatch.setattr(m, "fetch", lambda *_a: (rss, {}))
    monkeypatch.setattr(m.web_capture, "_validate_url", lambda _url: None)
    requested = []

    class Response:
        status = 200
        headers = {"Content-Type": "text/plain"}

        def __init__(self, url):
            self.url = url

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, _size=-1):
            return b"Article body text"

        def geturl(self):
            return self.url

    def ascii_only_open(req, _timeout):  # http.client encodes the request line as ASCII
        requested.append(req.full_url)
        req.full_url.encode("ascii")
        return Response(req.full_url)

    monkeypatch.setattr(m.web_capture, "_default_open", ascii_only_open)
    captures = tmp_path / "captures"
    assert m.main(["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
                   "--capture-dir", str(captures), "--capture-full-text",
                   "--state", str(tmp_path / "state.json")]) == 0
    assert requested == ["https://article.test/nachrichten/%C3%BCber-uns"]
    assert not list(captures.glob("dead-letter/*/*.json"))
    assert list(captures.glob("objects/*/*"))


def test_capture_invalid_url_dead_letters_that_item_and_continues(monkeypatch, tmp_path):
    import http.client
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text('<opml><body><outline text="Feed" xmlUrl="https://feed.test/rss"/></body></opml>')
    monkeypatch.setattr(m, "fetch", lambda *_a: (_TWO_ITEMS, {}))

    def capture(_root, url, *, native_id, publisher, previous, observed_at):
        if url.endswith("/bad"):
            raise http.client.InvalidURL("URL can't contain control characters")
        return _capture_result(m, url, observed_at)

    monkeypatch.setattr(m.web_capture, "capture", capture)
    captures = tmp_path / "captures"
    assert m.main(["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
                   "--capture-dir", str(captures), "--capture-full-text",
                   "--state", str(tmp_path / "state.json")]) == 0
    assert list((tmp_path / "raw").glob("*good*.md"))
    letters = [json.loads(p.read_text()) for p in captures.glob("dead-letter/*/*.json")]
    assert [d["category"] for d in letters] == ["invalid-url"]


@pytest.mark.parametrize("title", [
    "Baseten on Hugging Face Inference Providers \U0001F525",
    "\U0001F52C An Oscar, Two Asteroids, and the Algorithm",
    "control \x85\x07 and a quote \" stay escaped",
])
def test_a_captured_title_reads_back_exactly_through_yaml(monkeypatch, tmp_path, title):
    """okengine#894: JSON's ASCII escaping wrote an emoji as a surrogate PAIR, which YAML decodes as
    two lone surrogates -- a title no page, projection or UTF-8 encoder can hold."""
    import yaml

    m = _load(monkeypatch)
    item = {"id": "https://feed.test/a", "link": "https://feed.test/a", "title": title,
            "summary": "s", "published": "2026-09-26T00:00:00+00:00",
            "authors": ["Ann \U0001F600"]}
    path = m.write_item(tmp_path / "raw", "Feed \U0001F4F0", item, "ai")
    fm = yaml.safe_load(path.read_text(encoding="utf-8").split("---")[1])
    assert fm["title"] == title
    assert fm["source_feed"] == "Feed \U0001F4F0"
    assert fm["authors"] == ["Ann \U0001F600"]
    assert not any("\ud800" <= c <= "\udfff" for c in fm["title"])


def test_the_capture_body_is_written_verbatim_even_when_it_quotes_an_escape(monkeypatch, tmp_path):
    """Only frontmatter is rewritten (okengine#894): an article that quotes a surrogate escape --
    before a markdown rule that looks like a frontmatter fence -- keeps its own text."""
    m = _load(monkeypatch)
    body = "Python writes \\ud83d\\udd25 for a flame.\n---\nAfter the rule."
    item = {"id": "https://feed.test/b", "link": "https://feed.test/b", "title": "Escapes",
            "summary": "", "captured_text": body, "published": "2026-09-26T00:00:00+00:00"}
    text = m.write_item(tmp_path / "raw", "Feed", item, "ai").read_text(encoding="utf-8")
    assert text.endswith(body + "\n")


@pytest.mark.parametrize("failure_at, rotate_guid, changed", [
    (0, False, False), (0, True, False), (None, True, False),
    (None, True, True), (1, True, False),
], ids=["recover-stable-guid", "recover-rotating-guid", "unchanged-rotating-guid",
        "changed-rotating-guid", "transient-block-no-duplicate"])
def test_first_successful_capture_lands_after_failure_without_guid_churn(
        monkeypatch, tmp_path, failure_at, rotate_guid, changed):
    """Real fetch/parse/extract/archive/ledger path; only HTTP and DNS are replaced."""
    import io
    from unittest.mock import create_autospec
    from urllib.response import addinfourl
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text('<opml><body><outline text="Official" publisher="Lab" '
                    'xmlUrl="https://feed.test/rss"/></body></opml>')
    phase = {"number": 0}

    def feed_response(request, timeout):
        guid = str(phase["number"]) if rotate_guid else "stable"
        body = (f'<rss><channel><item><guid>{guid}</guid><title>Report</title>'
                '<link>https://article.test/report</link><description>Discovery excerpt</description>'
                '<pubDate>Fri, 18 Sep 2026 10:00:00 GMT</pubDate></item></channel></rss>').encode()
        return addinfourl(io.BytesIO(body), {}, request.full_url, 200)

    def article_response(request, timeout):
        if phase["number"] == failure_at:
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
        article = (b"Updated findings after replication." if changed and phase["number"] > 0
                   else b"A complete report with observations and limitations.")
        return addinfourl(io.BytesIO(b"<main>" + article + b"</main>"),
                         {"Content-Type": "text/html"}, request.full_url, 200)

    monkeypatch.setattr(m, "_open_feed", create_autospec(m._open_feed,
                                                                  side_effect=feed_response))
    monkeypatch.setattr(m.web_capture, "_default_open", create_autospec(
        m.web_capture._default_open, side_effect=article_response))
    monkeypatch.setattr(m.socket, "getaddrinfo", create_autospec(
        m.socket.getaddrinfo, return_value=[(2, 1, 6, "", ("8.8.8.8", 443))]))
    args = ["--opml", str(opml), "--out-dir", str(tmp_path / "raw/feeds"),
            "--capture-dir", str(tmp_path / "raw/captures"), "--state", str(tmp_path / "state.json"),
            "--capture-full-text", "--collection-ledger", str(tmp_path / "ledger")]
    for n in range(3):
        phase["number"] = n
        assert m.main(args) == 0
    pages = list((tmp_path / "raw/feeds").glob("*.md"))
    captured = [p for p in pages if "## Captured content" in p.read_text()]
    assert len(captured) == (2 if changed else 1), "each acquired text revision must land exactly once"
    assert len(pages) == 1 + int(failure_at == 0) + int(changed)
    assert any("A complete report with observations and limitations." in p.read_text() for p in captured)
    if changed:
        assert any("Updated findings after replication." in p.read_text() for p in captured)
    attempts = m.collection_ledger.load_attempts(tmp_path / "ledger")
    assert [r["accepted"] for r in attempts] == ([1, 1, 0] if failure_at == 0 or changed else [1, 0, 0])
    assert [r["dead_letter"] for r in attempts] == [int(n == failure_at) for n in range(3)]
    assert attempts[-1]["deduped"] == 1 and attempts[-1]["outcome"] == "success"


def test_capture_link_index_keeps_latest_observation_per_feed(monkeypatch):
    m = _load(monkeypatch)
    old = {"requested_url": "https://www.article.test/report/", "retrieved_at": "2026-09-19T00:00:00Z"}
    new = {"requested_url": "https://article.test/report", "retrieved_at": "2026-09-20T00:00:00Z"}
    other = {"requested_url": "https://article.test/report"}
    assert m.capture_link_index({"https://feed.test/rss\0new": new, "https://feed.test/rss\0old": old,
                                 "https://other.test/rss\0id": other}) == {
        "https://feed.test/rss\0link-v2:article.test/report": new,
        "https://other.test/rss\0link-v2:article.test/report": other}
    assert m.capture_link_index({"legacy": new, "feed\0bad": None,
                                 "feed\0missing": {}, "feed\0blank": {"requested_url": "  "},
                                 "feed\0list": {"requested_url": ["url"]}}) == {}


def test_feed_article_identity_across_polls(monkeypatch, tmp_path):
    import json
    from unittest.mock import create_autospec
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    opml.write_text('<opml><body><outline text="Feed" xmlUrl="https://feed.test/rss"/></body></opml>')
    state = opml.with_suffix(".state.json")
    state.write_text(json.dumps({"seen": {"https://feed.test/rss\0link:site.test": "legacy",
                                          "https://feed.test/rss\0link:site.test/a": "legacy"}}))
    links = ["/?p=101", "/?p=202", "/A", "/a", "/a"]
    responses = [(f"<rss><channel><item><guid>{i}</guid><title>Page</title>"
                  f"<link>https://site.test{path}</link></item></channel></rss>".encode(), {})
                 for i, path in enumerate(links)]
    monkeypatch.setattr(m, "fetch", create_autospec(m.fetch, side_effect=responses))
    out = tmp_path / "raw"
    # `?p=` and case-variant links differ from their legacy fold, so the over-folded legacy keys
    # cannot suppress them (#1100). `/a` is exactly what its legacy key names, so the pre-upgrade
    # observation vouches for it and it is not landed again (#1119).
    for expected in [1, 2, 3, 3, 3]:
        assert m.main(["--opml", str(opml), "--out-dir", str(out)]) == 0
        assert len(list(out.glob("*.md"))) == expected


def test_failed_poll_keeps_checkpoint_until_valid_content(monkeypatch, tmp_path):
    import json
    from unittest.mock import create_autospec
    m = _load(monkeypatch)
    opml = tmp_path / "feeds.opml"
    url = "https://feed.test/rss"
    opml.write_text(f'<opml><body><outline text="Feed" xmlUrl="{url}"/></body></opml>')
    state = opml.with_suffix(".state.json")
    old = {"etag": "old"}
    state.write_text(json.dumps({"http_version": 2, "http": {url: old}}))
    valid = b"<rss><channel><item><guid>one</guid><title>Fixed</title></item></channel></rss>"
    fetch = create_autospec(m.fetch, side_effect=[
        (b"<broken", {"etag": "bad"}), (valid, {"etag": "good"}), m.NotModified(), TimeoutError()])
    monkeypatch.setattr(m, "fetch", fetch)
    args = ["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
            "--collection-ledger", str(tmp_path / "ledger")]
    assert m.main(args) == 1
    assert json.loads(state.read_text())["http"][url] == old
    assert m.main(args) == 0 and fetch.call_args.args[1] == old
    assert m.main(args) == 0 and fetch.call_args.args[1] == {"etag": "good"}
    assert m.main(args) == 1
    assert len(list((tmp_path / "raw").glob("*.md"))) == 1
    rows = m.collection_ledger.load_attempts(tmp_path / "ledger")
    assert [r["outcome"] for r in rows] == ["failure", "success", "success", "failure"]
    assert rows[0]["checkpoint_in"] == rows[0]["checkpoint_out"]


@pytest.mark.parametrize("body", [b"<rss/>", b'{"items":[]}'])
def test_feed_transport_bounds_both_formats(monkeypatch, body):
    from unittest.mock import create_autospec
    m = _load(monkeypatch)
    monkeypatch.setattr(m, "MAX_XML_BYTES", 4)
    monkeypatch.setattr(m, "_open_feed", create_autospec(m._open_feed, return_value=_FakeResp(body)))
    with pytest.raises(ValueError, match="exceeds"):
        m.fetch("https://feed.test/rss")


def test_feed_connection_validates_actual_peer(monkeypatch):
    from unittest.mock import create_autospec
    m = _load(monkeypatch)
    peer = create_autospec(socket.socket, instance=True)
    peer.getpeername.return_value = ("127.0.0.1", 80)
    monkeypatch.setattr(socket, "getaddrinfo", create_autospec(socket.getaddrinfo,
                        return_value=[(2, 1, 6, "", ("8.8.8.8", 80))]))
    connect = create_autospec(socket.create_connection, return_value=peer)
    monkeypatch.setattr(socket, "create_connection", connect)
    with pytest.raises(ValueError, match="peer"):
        m._connect(("feed.test", 80), 2)
    assert connect.call_args.args[0] == ("8.8.8.8", 80)
    peer.close.assert_called_once()


def test_feed_local_http_redirects(monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    paths = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            if self.path == "/feed":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<rss/>")
            elif self.path == "/missing":
                self.send_error(404)
            else:
                self.send_response(302)
                self.send_header("Location", {"/bad": "file:///invalid", "/loop": "/loop"}.get(
                    self.path, "/feed"))
                self.end_headers()

    m = _load(monkeypatch, allow_private=True)
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            assert m.fetch(base + "/ok")[0] == b"<rss/>"
            with pytest.raises(ValueError, match="unsupported"):
                m.fetch(base + "/bad")
            with pytest.raises(ValueError, match="redirect"):
                m.fetch(base + "/loop")
            assert paths.count("/loop") == 6
            with pytest.raises(urllib.error.HTTPError):
                m.fetch(base + "/missing")
        finally:
            server.shutdown()
            thread.join()


def test_feed_redirect_rechecks_destination_before_connect(monkeypatch):
    from unittest.mock import create_autospec
    from http.client import HTTPResponse
    m = _load(monkeypatch)
    response = create_autospec(HTTPResponse, instance=True)
    response.__enter__.return_value = response
    response.status = 302
    response.getheader.return_value = "http://127.0.0.1/feed"
    peer = create_autospec(socket.socket, instance=True)
    peer.getpeername.return_value = ("8.8.8.8", 80)
    connect = create_autospec(socket.create_connection, return_value=peer)
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(m.HTTPConnection, "getresponse", create_autospec(
        m.HTTPConnection.getresponse, return_value=response))
    with pytest.raises(ValueError, match="non-public"):
        m.fetch("http://8.8.8.8/feed", {"etag": "fixture"})
    connect.assert_called_once()


def test_legacy_validator_cannot_hide_unprocessed_content(monkeypatch, tmp_path):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    m = _load(monkeypatch, allow_private=True)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.headers.get("If-None-Match"))
            if requests[-1] or len(requests) == 2:
                self.send_response(304)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("ETag", '"old"' if len(requests) == 1 else '"new"')
            self.end_headers()
            self.wfile.write(b"<broken" if len(requests) == 1 else
                             b"<rss><channel><item><guid>one</guid><title>Fixed</title>"
                             b"</item></channel></rss>")

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/feed"
        opml = tmp_path / "feeds.opml"
        opml.write_text(f'<opml><body><outline text="Feed" xmlUrl="{url}"/></body></opml>')
        opml.with_suffix(".state.json").write_text(json.dumps({"http": {url: {"etag": '"old"'}}}))
        args = ["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
                "--collection-ledger", str(tmp_path / "ledger")]
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            assert [m.main(args) for _ in range(4)] == [1, 1, 0, 0]
        finally:
            server.shutdown()
            thread.join()
    assert requests == [None, None, None, '"new"']
    assert len(list((tmp_path / "raw").glob("*.md"))) == 1
    attempts = m.collection_ledger.load_attempts(tmp_path / "ledger")
    assert [r["outcome"] for r in attempts] == ["failure", "failure", "success", "success"]


def test_feed_redirect_budget_and_validator_scope(monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    m = _load(monkeypatch, allow_private=True)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("If-None-Match"), self.headers.get("Accept")))
            status = int(self.path[1:])
            self.send_response(status)
            if status in {301, 302, 303, 307, 308}:
                self.send_header("Location", {301: "/302", 302: "/303", 303: "/307",
                                              307: "/308", 308: "/299"}[status])
            elif status == 306:
                self.send_header("Location", "/200")
            self.end_headers()
            if status == 299:
                self.wfile.write(b"1234")

    monkeypatch.setattr(m, "MAX_XML_BYTES", 4)
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            assert m.fetch(base + "/301", {"etag": '"abc"'}) == (b"1234", {})
            assert [p for p, _, _ in requests] == ["/301", "/302", "/303", "/307", "/308", "/299"]
            assert all(tag == '"abc"' and accept for _, tag, accept in requests)
            for code in (300, 305, 306, 309):
                with pytest.raises(urllib.error.HTTPError) as exc:
                    m.fetch(f"{base}/{code}")
                assert exc.value.code == code
            with pytest.raises(m.NotModified):
                m.fetch(base + "/304", {"last_modified": "Wed, 01 Jan 2025 00:00:00 GMT"})
        finally:
            server.shutdown()
            thread.join()


def test_feed_connection_fails_over_in_dns_order(monkeypatch):
    from unittest.mock import create_autospec, call

    m = _load(monkeypatch)
    ips = ["8.8.8.8", "1.1.1.1"]
    peer = create_autospec(socket.socket, instance=True)
    peer.getpeername.return_value = (ips[1], 443)
    resolve = create_autospec(socket.getaddrinfo,
                              return_value=[(2, 1, 6, "", (ip, 443)) for ip in ips])
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    connect = create_autospec(socket.create_connection, side_effect=[OSError("offline"), peer])
    monkeypatch.setattr(socket, "create_connection", connect)
    assert m._connect(("feed.test", 443), 3) is peer
    assert connect.call_args_list == [call((ip, 443), 3, None) for ip in ips]


@pytest.mark.parametrize("url", ["http://user@feed.test/", "https:///feed", "ftp://feed.test/"])
def test_invalid_feed_authority_fails_before_dns(monkeypatch, url):
    from unittest.mock import create_autospec

    m = _load(monkeypatch)
    resolve = create_autospec(socket.getaddrinfo)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    with pytest.raises(ValueError, match="unsupported"):
        m.fetch(url)
    resolve.assert_not_called()


# --- okengine#1119: permanent dead letters, legacy link keys, query variants, proxies ----------

_FEED_1119 = "https://feed.test/rss"


def _opml_1119(tmp_path):
    opml = tmp_path / "feeds.opml"
    opml.write_text(f'<opml><body><outline text="Feed" xmlUrl="{_FEED_1119}"/></body></opml>')
    return opml


@pytest.mark.parametrize("category, advances", [
    ("upstream-removed", True), ("invalid-url", True),
    ("http", False), ("network", False), ("dns", False), ("extraction", False),
])
def test_only_a_permanent_dead_letter_lets_feed_validators_advance(
        monkeypatch, tmp_path, category, advances):
    """One permanently dead link must not pin its feed to unconditional fetches (#1119 F5)."""
    from unittest.mock import create_autospec
    m = _load(monkeypatch)
    opml = _opml_1119(tmp_path)
    fetch = create_autospec(m.fetch, side_effect=[(_TWO_ITEMS, {"etag": '"v1"'}), m.NotModified()])
    monkeypatch.setattr(m, "fetch", fetch)
    attempted = []

    def capture(_root, url, *, native_id, publisher, previous, observed_at):
        attempted.append(url)
        if url.endswith("/bad"):
            raise m.web_capture.CaptureError(category, "boom")
        return _capture_result(m, url, observed_at)

    monkeypatch.setattr(m.web_capture, "capture", capture)
    args = ["--opml", str(opml), "--out-dir", str(tmp_path / "raw"), "--capture-full-text",
            "--state", str(tmp_path / "state.json"), "--collection-ledger", str(tmp_path / "ledger")]
    assert m.main(args) == 0
    stored = json.loads((tmp_path / "state.json").read_text())["http"].get(_FEED_1119)
    assert stored == ({"etag": '"v1"'} if advances else None), (
        f"a {category} dead letter must {'advance' if advances else 'hold back'} the validators")
    assert m.main(args) == 0
    assert fetch.call_args.args[1] == ({"etag": '"v1"'} if advances else None)
    rows = m.collection_ledger.load_attempts(tmp_path / "ledger")
    assert (rows[0]["outcome"], rows[0]["dead_letter"]) == ("partial", 1), \
        "advancing validators must not hide the dead letter from the ledger"
    assert attempted == ["https://article.test/bad", "https://article.test/good"]


def test_legacy_link_key_vouches_for_a_rotated_guid_after_upgrade(monkeypatch, tmp_path):
    """The first post-#1100 run must not re-land a rotating-GUID publisher's items (#1119 F6)."""
    from unittest.mock import create_autospec
    m = _load(monkeypatch)
    opml = _opml_1119(tmp_path)
    state = tmp_path / "state.json"
    legacy = {f"{_FEED_1119}\0old-guid-1": "2026-12-01T00:00:00+00:00",
              f"{_FEED_1119}\0link:site.test/posts/report": "2026-12-01T00:00:00+00:00"}
    state.write_text(json.dumps({"seen": dict(legacy)}))
    rss = (b"<rss><channel><item><guid>new-guid-2</guid><title>Report</title>"
           b"<link>https://www.site.test/posts/report/</link></item>"
           b"<item><guid>new-guid-3</guid><title>Fresh</title>"
           b"<link>https://site.test/posts/fresh</link></item></channel></rss>")
    monkeypatch.setattr(m, "fetch", create_autospec(m.fetch, return_value=(rss, {})))
    assert m.main(["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
                   "--state", str(state)]) == 0
    landed = [p.name for p in (tmp_path / "raw").glob("*.md")]
    assert len(landed) == 1 and "fresh" in landed[0], \
        f"the article its legacy link key already names was landed again: {landed}"
    seen = json.loads(state.read_text())["seen"]
    assert seen[f"{_FEED_1119}\0link-v2:site.test/posts/report"] == "2026-12-01T00:00:00+00:00"
    assert {k for k in seen if "\0link:" in k} == {k for k in legacy if "\0link:" in k}, \
        "the legacy fallback is read-only: no new link: key may be written"


@pytest.mark.parametrize("links, expected", [
    ([f"/?p={n}" for n in range(5)], 5),
    ([f"/?p={n}" for n in range(3)], 0),
    ([f"/posts/{n}" for n in range(5)], 0),
    ([f"/a?id={n}" for n in range(4)] + ["/b?id=1"], 4),
], ids=["five-query-variants", "below-threshold", "distinct-paths", "mixed-paths"])
def test_query_variant_links_are_counted_in_the_ledger_and_output(
        monkeypatch, tmp_path, capsys, links, expected):
    """Query strings are identity (#1100); rotating ones must leave a standing signal (#1119 F6)."""
    from unittest.mock import create_autospec
    m = _load(monkeypatch)
    opml = _opml_1119(tmp_path)
    rss = ("<rss><channel>" + "".join(
        f"<item><guid>g{n}</guid><title>T{n}</title><link>https://site.test{link}</link></item>"
        for n, link in enumerate(links)) + "</channel></rss>").encode()
    monkeypatch.setattr(m, "fetch", create_autospec(m.fetch, return_value=(rss, {})))
    assert m.main(["--opml", str(opml), "--out-dir", str(tmp_path / "raw"),
                   "--state", str(tmp_path / "state.json"),
                   "--collection-ledger", str(tmp_path / "ledger")]) == 0
    [row] = m.collection_ledger.load_attempts(tmp_path / "ledger")
    assert row["query_variants"] == expected
    out = capsys.readouterr().out
    warning = f"  ~ Feed: {expected} new items share a link path and differ only by query string"
    assert (warning in out) == bool(expected)
    assert out.rstrip().endswith('{"wakeAgent": false}')


@pytest.mark.parametrize("variable", ["HTTPS_PROXY", "http_proxy", "ALL_PROXY"])
def test_configured_proxy_is_reported_not_silently_ignored(monkeypatch, tmp_path, capsys, variable):
    """The feed transport connects directly; a set proxy must be named, never dropped (#1119 F7)."""
    from unittest.mock import create_autospec
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv(variable, "http://proxy.invalid:3128")
    m = _load(monkeypatch)
    monkeypatch.setattr(m, "fetch", create_autospec(m.fetch, side_effect=TimeoutError("timed out")))
    assert m.main(["--opml", str(_opml_1119(tmp_path)), "--state", str(tmp_path / "s.json")]) == 1
    captured = capsys.readouterr()
    name = variable.upper()
    assert f"WARNING: {name} is set but the feed transport connects directly" in captured.err
    assert f"  ! Feed: fetch failed (timed out); feed transport does not use {name}" in captured.out


def test_no_proxy_warning_without_a_proxy(monkeypatch, tmp_path, capsys):
    from unittest.mock import create_autospec
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setenv("NO_PROXY", "example.test")
    m = _load(monkeypatch)
    monkeypatch.setattr(m, "fetch", create_autospec(m.fetch, side_effect=TimeoutError("timed out")))
    assert m.main(["--opml", str(_opml_1119(tmp_path)), "--state", str(tmp_path / "s.json")]) == 1
    captured = capsys.readouterr()
    assert "PROXY" not in captured.err and "  ! Feed: fetch failed (timed out)\n" in captured.out
