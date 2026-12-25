"""Smoke e2e — rendered-DOM layer (playwright + system chrome).

Asserts on the VISUALLY rendered page in a real browser — the failure modes the HTTP/content layer
can't see: DOM/vertical ORDER of elements, and markup that only leaks once the SPA assembles the
page. Uses the system Chrome via channel="chrome" (no browser download).

Run via smoke-e2e.sh. In DEV mode this SKIPS cleanly if playwright or Chrome is unavailable — the
HTTP layer still gates. In RELEASE mode (SMOKE_REQUIRE_DOM=1) a missing playwright/Chrome or an
unreachable cockpit is a FAILURE, never a skip: the DOM layer is the whole reason smoke-e2e exists,
so a release must not report green with it silently omitted (issue okengine#204, gap 1).
"""
import os
from pathlib import Path

import pytest

# Release mode: the DOM layer is MANDATORY — a missing dependency fails the run instead of skipping.
_REQUIRE_DOM = os.environ.get("SMOKE_REQUIRE_DOM") == "1"

if _REQUIRE_DOM:
    import playwright.sync_api  # noqa: F401  — hard ImportError (not a skip) if absent in release mode
else:
    pytest.importorskip("playwright.sync_api")
from playwright.sync_api import sync_playwright  # noqa: E402

COCKPIT = os.environ.get("SMOKE_COCKPIT_URL", "http://127.0.0.1:9881")
_ARTIFACTS = Path(os.environ.get("SMOKE_ARTIFACT_DIR", "artifacts/e2e-release"))
_BROWSER = os.environ.get("SMOKE_BROWSER_EXECUTABLE", "").strip()
_LAUNCH = {"args": ["--no-sandbox", "--disable-gpu"]}
if _BROWSER:
    _LAUNCH["executable_path"] = _BROWSER
else:
    _LAUNCH["channel"] = "chrome"

pytestmark = pytest.mark.e2e


def _unavailable(reason: str):
    """Fail in release mode (the DOM layer must run), skip in dev mode."""
    if _REQUIRE_DOM:
        pytest.fail(f"SMOKE_REQUIRE_DOM=1 but the rendered-DOM layer could not run: {reason}")
    pytest.skip(reason)


@pytest.fixture(scope="module")
def smoke_browser():
    pw = None
    browser = None
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(**_LAUNCH)
    except Exception as e:  # chrome missing / launch failure
        if browser is not None:
            browser.close()
        if pw is not None:
            pw.stop()
        _unavailable(f"cannot launch system chrome via playwright ({e})")
    try:
        yield browser
    finally:
        browser.close()
        pw.stop()


@pytest.fixture(scope="module")
def page(smoke_browser):
    _ARTIFACTS.mkdir(parents=True, exist_ok=True)
    context = smoke_browser.new_context()
    context.tracing.start(screenshots=True, snapshots=True, sources=True)
    pg = context.new_page()
    try:
        pg.goto(COCKPIT + "/", wait_until="networkidle", timeout=15000)
    except Exception as e:
        context.close()
        _unavailable(f"smoke cockpit not reachable at {COCKPIT} ({e}) — run smoke-e2e.sh")
    yield pg
    pg.screenshot(path=str(_ARTIFACTS / "cockpit-final.png"), full_page=True)
    context.tracing.stop(path=str(_ARTIFACTS / "playwright-trace.zip"))
    context.close()


def _open(page, path):
    page.evaluate(f"openPage({path!r})")
    page.wait_for_selector("#ov-content", state="visible", timeout=10000)
    # Quarantine is intentionally fail-closed. Browser assertions that inspect the draft body
    # must exercise the analyst's explicit disclosure action first.
    disclosure = page.locator("#ov-content details.quarantined-content > summary")
    if disclosure.count():
        disclosure.click()


def test_actor_body_leads_fact_panel(page):
    """The 'scattered spider' fix: on a profiled actor page the prose body must render ABOVE the
    fact panel. The panel carries the same fields either way, so only DOM/vertical order catches a
    regression — a content probe sees both present and passes."""
    _open(page, "entities/a/apt-smoke")
    page.wait_for_selector("#ov-content .meta-facts", timeout=10000)
    res = page.evaluate("""() => {
      const c = document.querySelector('#ov-content');
      const facts = c.querySelector('.meta-facts');
      const walk = document.createTreeWalker(c, NodeFilter.SHOW_TEXT);
      let body=null, n;
      while (n = walk.nextNode()) { if (n.textContent.includes('SMOKE_BODY_SENTINEL')) { body = n.parentElement; break; } }
      if (!body || !facts) return {ok:false};
      return {ok:true,
              domBodyFirst: !!(body.compareDocumentPosition(facts) & Node.DOCUMENT_POSITION_FOLLOWING),
              bodyTop: body.getBoundingClientRect().top,
              factsTop: facts.getBoundingClientRect().top};
    }""")
    assert res["ok"], "body sentinel or fact panel not found in the rendered page"
    assert res["domBodyFirst"], "fact panel precedes the body in DOM order"
    assert res["bodyTop"] < res["factsTop"], "fact panel renders visually above the body"


def test_no_raw_markup_visible_on_actor_page(page):
    """Nothing the builder emits may show as visible text: no raw wl anchor markup, and NO wikilink
    (bare or backtick-wrapped) may appear as literal [[…]] once rendered. A genuine non-wikilink
    code span is the control that must survive verbatim."""
    _open(page, "entities/a/apt-smoke")
    page.wait_for_selector("#ov-content", timeout=10000)
    txt = page.eval_on_selector("#ov-content", "el => el.innerText")
    assert '<a class="wl"' not in txt, "raw wl anchor markup visible as text"
    assert "[[entities/" not in txt, "a wikilink is shown as literal [[…]] in the rendered page"
    # the genuine inline-code span is intentionally literal and MUST survive verbatim
    assert "LITERAL_CODE_KEPT_x7" in txt, "genuine inline-code span was altered/dropped"


def _open_tid(page):
    # Tests share one production browser context. The responsive-layout case narrows the viewport;
    # reset it before the next workflow so the desktop tab control remains actionable.
    page.set_viewport_size({"width": 1280, "height": 900})
    page.locator('#tabs button[data-tab="tid"]').click()
    page.wait_for_selector(".tid-trace-record", timeout=10000)


def test_tid_surfaces_render_validated_incomplete_and_superseded_cases(page):
    """The three TID projections must preserve epistemic and lifecycle distinctions in the
    assembled browser DOM: a validated chain, an incomplete chain, and assessment history."""
    _open_tid(page)
    trace_text = page.locator(".tid-trace").inner_text()
    posture_text = page.locator(".tid-table-wrap").first.inner_text()
    matrix_text = page.locator(".tid-facet-matrix").inner_text()
    assert "Voice phishing" in trace_text and "Validated" in trace_text
    assert "Unassessed procedure" in trace_text and "Not assessed" in trace_text
    assert "apt-smoke" in posture_text and "2" in posture_text
    assert "active · 2026-07-19 13:30:00+00:00" in matrix_text
    assert "superseded · 2026-07-18 13:30:00+00:00" in matrix_text
    assert "Unknown" in matrix_text


def test_tid_trace_stacks_on_narrow_viewport(page):
    _open_tid(page)
    page.set_viewport_size({"width": 700, "height": 900})
    direction = page.locator(".tid-trace-chain").first.evaluate(
        "el => getComputedStyle(el).flexDirection"
    )
    widths = page.locator(".tid-node-value").evaluate_all(
        "els => els.map(el => [el.getBoundingClientRect().width, el.parentElement.getBoundingClientRect().width])"
    )
    assert direction == "column"
    assert all(cell >= parent * 0.95 for cell, parent in widths)


def test_tid_dossier_queue_and_all_gap_lifecycle_states(page):
    _open_tid(page)
    dossier = page.locator(".tid-dossiers").inner_text()
    queue = page.locator(".tid-validation-queue").inner_text()
    workbench = page.locator(".tid-gap-workbench").inner_text()
    assert "rules/voice.yml" in dossier and "Synthetic identity only" in dossier
    assert "analytic revision changed" in queue and "validation stale" in queue
    assert "review pending" in queue
    for state in ("Proposed", "Approved", "Rejected", "Deferred", "Accepted Risk", "Completed", "Validated"):
        assert state in workbench
    assert "expired" in workbench and "analyst@example.test" in workbench


def test_navigation_order(smoke_browser):
    """Deliver page responses out of order in the actual Cockpit DOM."""
    static = Path(__file__).resolve().parents[3] / "okengine-cockpit/static"
    tab = smoke_browser.new_page()
    try:
        tab.route("**/*", lambda route: route.abort())
        tab.set_content((static / "index.html").read_text())
        tab.evaluate("""() => {
          window.pending = {};
          window.fetch = url => {
            const path = new URL(url, 'https://fixture.test').searchParams.get('path');
            if (url.startsWith('/api/page?'))
              return new Promise((resolve, reject) => pending[path] = {resolve, reject});
            if (url.startsWith('/api/backlinks?'))
              return Promise.resolve(Response.json({count:1, backlinks:[{title:'ref-'+path,key:path}]}));
            return new Promise(() => {});
          };
          window.deliver = path => pending[path].resolve(Response.json({
            path, title:'title-'+path, html:'<p>body-'+path+'</p>', rel:path, meta:{}
          }));
        }""")
        tab.add_script_tag(path=str(static / "app.js"))
        tab.evaluate("""async () => {
          const slow = openPage('slow'), error = openPage('error'), fast = openPage('fast');
          deliver('fast'); await fast;
          deliver('slow'); pending.error.reject(Error('late')); await Promise.all([slow,error]);
        }""")
        assert tab.locator("#ov-title").inner_text() == "title-fast"
        assert "body-fast" in tab.locator("#ov-content").inner_text()
        assert "ref-fast" in tab.locator("#backlinks").inner_text()
        assert tab.locator("#ov-dl a[href*='path=fast']").count() == 3
        assert tab.evaluate("pageStack.slice()") == ["fast"]
        tab.evaluate("""async () => {
          const second = openPage('second'); deliver('second'); await second;
          const late = openPage('late'); document.querySelector('#ov-back').click();
          deliver('fast'); deliver('late'); await late;
        }""")
        assert tab.locator("#ov-title").inner_text() == "title-fast"
        assert tab.evaluate("pageStack.slice()") == ["fast"]
        tab.evaluate("""async () => {
          const late = openPage('closed'); closeOverlay(); deliver('closed'); await late;
        }""")
        assert tab.locator("#page-overlay").is_hidden()
        assert tab.evaluate("pageStack.slice()") == []
    finally:
        tab.close()


def test_a_panel_is_drawn_by_echarts_and_its_retired_svg_is_gone(page):
    """okengine#1151: the cockpit draws a page's `panel:` with ECharts (cell names, home company)
    and drops the retired embedded panel-svg copy. Only a real browser proves the vendored bundle,
    the /static/charts route and the hydration hook work together."""
    _open(page, "dashboards/competitive/quadrant-smoke")
    page.wait_for_selector("#ov-content .okc-chart svg", timeout=10000)
    res = page.evaluate("""() => {
      const c = document.querySelector('#ov-content');
      const chart = c.querySelector('.okc-chart');
      return {labels: [...chart.querySelectorAll('text')].map(t => t.textContent),
              old: c.innerHTML.includes('OLD_PANEL_SVG_SENTINEL'),
              body: c.textContent.includes('QUADRANT_BODY_SENTINEL'),
              height: chart.getBoundingClientRect().height};
    }""")
    assert res["body"], "the page body did not render"
    assert not res["old"], "the retired panel-svg block rendered beside the ECharts chart"
    for label in ("Smoke Rival", "Smoke Home", "Integration-led", "Spend-led"):
        assert label in res["labels"], f"{label} missing from the chart: {res['labels']}"
    assert res["height"] > 200, f"the chart container collapsed ({res['height']}px)"
