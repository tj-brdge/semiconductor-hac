"""What the site must say about returns, coverage and late documents
(monitor/site/app.js). The site is static JavaScript with no build step, so these
check the source: the small pure helpers are run with Node when it is installed, and
the standing statements are checked as text."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP = (Path(__file__).parents[1] / "src/themegraph/monitor/site/app.js").read_text()


def _helper(name: str) -> str:
    m = re.search(rf"^const {name} = .*$", APP, re.M)
    assert m, f"{name} is no longer a one-line helper"
    return m.group(0)


def _function(name: str) -> str:
    start = APP.index(f"function {name}(")
    return APP[start:APP.index("\n}\n", start)]


def _node(script: str):
    if not shutil.which("node"):
        pytest.skip("Node is not installed")
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_a_missing_number_is_never_printed_as_zero():
    got = _node('const MINUS = "-";' + _helper("num") + _helper("pct") + _helper("pts")
                + "console.log(JSON.stringify([num(null), num(undefined), num(NaN), num(0),"
                  " num(1.26), num(-2), pct(null), pts(undefined)]))")
    assert got[:3] == ["—", "—", "—"] and got[3] == "0.0"       # a real zero still prints
    assert got[4:6] == ["+1.3", "-2.0"] and got[6:] == ["—", "—"]


def test_late_documents_are_counted_as_documents_and_as_month_end_counts():
    got = _node(_helper("lateCount") + "console.log(JSON.stringify(["
                "lateCount({distinct: 18, total: 81}), lateCount({total: 81}),"
                "lateCount({distinct: 1, total: 3})]))")
    assert got == ["18 documents (81 month-end counts)", "81 month-end counts of documents",
                   "1 document (3 month-end counts)"]
    assert "documents arrived late.</b>" not in APP          # the old count-only wording
    note = _helper("LATE_NOTE")
    assert "append-only and are not rewritten" in note
    assert "does not show that any later change in a theme was caused" in note


def test_returns_always_carry_their_basis_and_dates():
    line = _function("basisLine")
    for must in ("The live record began on", "of observed prices",
                 "equal starting capital", "weights drift", "nothing is rebalanced",
                 "no trading costs are deducted", "almost all simulated",
                 "not evidence that themes predict performance"):
        assert must in line, must
    # shown with the returns on the overview, the themes list and every theme page
    assert APP.count("${basisLine()}") >= 2 and "+ basisLine();" in APP
    # every row of a theme's returns table states its window and what it is made of
    assert "<th>Window and basis</th>" in APP
    win = _function("windowText")
    assert "all simulated" in win and "all observed after publication" in win
    assert "simulated to ${fmtDate(liveStart)}, live after" in win


def test_a_theme_with_no_session_since_publication_is_awaiting_not_zero():
    assert 'const AWAITING = "Awaiting first session";' in APP
    assert "That is not a return of zero." in _helper("AWAITING_WHY")
    assert 'm.status === "awaiting_entry") return { na: AWAITING_WHY, short: AWAITING }' in APP
    assert "Not bought yet" not in APP
    # the live row is always present: it says so when there is no live return yet
    assert '${retRow("live", "Live period")}' in APP
    assert "no live return exists yet" in APP


def test_source_and_benchmark_limits_are_shown_where_they_apply():
    assert "function sourceCoverageTable()" in APP and "${sourceCoverageTable()}" in APP
    for gap in ("no documents in the current window",
                "no earnings-call transcript in the current window",
                "transcripts only: no filing or company-site document",
                "so there is little filing history"):
        assert gap in APP, gap
    # on the theme's company panel and on the company's own page
    assert APP.count("${coverageNote(") == 2
    # sectors with no sector benchmark are named, with the reason no benchmark is added
    assert "Sectors with no sector benchmark." in APP
    assert "No benchmark is added here without a documented case" in APP
    assert "they are real estate trusts" in APP
    assert "no sector benchmark is configured for it" in APP


def test_the_live_record_is_never_given_a_negative_age():
    got = _node(_helper("daysBetween") + _helper("liveAgeOf")
                + 'console.log(JSON.stringify([liveAgeOf("2026-11-22", "2026-12-07"),'
                  ' liveAgeOf("2026-11-22", "2026-11-22"), liveAgeOf("2026-11-22", "2026-11-01"),'
                  ' liveAgeOf(null, "2026-11-01")]))')
    assert got == [15, 0, None, None]


def test_the_site_says_it_is_a_beta_research_tool_and_where_its_text_comes_from():
    from themegraph.monitor.clusters import QUOTE_CHARS
    html = (Path(__file__).parents[1] / "src/themegraph/monitor/site/index.html").read_text()
    assert ">Beta</span>" in html and "<title>Themegraph (beta)</title>" in html
    assert "Beta, shared for feedback." in html and "not investment advice" in html
    assert "Nothing here has been shown to predict returns" in html
    note = _helper("SOURCES_NOTE")
    assert "supplied by a commercial data provider" in note
    assert f"up to {QUOTE_CHARS} characters" in note       # the published excerpt length
    assert "SOURCES_WITHHELD : SOURCES_NOTE}" in _function("method")
    held = _helper("SOURCES_WITHHELD")                     # when the text is kept off the site
    assert "their text is not shown on this site" in held
    assert f"up to {QUOTE_CHARS} characters" in held
    assert '<meta name="robots" content="noindex, nofollow">' in html
    got = _node('const esc = (s) => String(s);' + _helper("WITHHELD") + _helper("quoteBody")
                + 'console.log(JSON.stringify([quoteBody({text: "we said"}),'
                  ' quoteBody({text: null, withheld: true})]))')
    assert "we said" in got[0] and "not shown on this site" in got[1]
    assert "null" not in got[1]                            # never a blank or "null" quote


def test_a_release_says_which_code_built_it():
    got = _node('const esc = (s) => String(s);' + _helper("codeText")
                + 'console.log(JSON.stringify([codeText({git_commit: "f5f5b06b8b5e", git_dirty:'
                  ' false}), codeText({git_commit: "f5f5b06b8b5e", git_dirty: true}),'
                  ' codeText(null), codeText({git_commit: null})]))')
    assert "f5f5b06<" in got[0] and "uncommitted" not in got[0]
    assert got[1].endswith("with uncommitted changes")
    assert got[2] == got[3] == "not recorded"            # never a made-up version


def test_a_theme_observed_and_not_found_is_told_apart_from_one_discussed_less():
    helpers = ('const esc = (s) => String(s);' + _helper("ACTIVE_STATUS")
               + _helper("absentMonths") + _helper("ABSENT_WHY") + _helper("absentTag"))
    obs = lambda absent, current=True: {"current": current,  # noqa: E731
                                        "months_absent_since_present": absent}
    rows = [{"status": "cooling", "observation": obs(1)},
            {"status": "cooling", "observation": obs(0)},         # found: plain cooling
            {"status": "cooling", "observation": obs(2)},
            {"status": "inactive", "observation": obs(4)},        # not an active status
            {"status": "stable", "observation": obs(1, False)},   # no evidence: other tag
            {"status": "stable"}]
    got = _node(helpers + f"console.log(JSON.stringify({json.dumps(rows)}.map(absentTag)))")
    assert "Not found this month" in got[0] and "different from the theme being" in got[0]
    assert got[1] == "" and "Not found for 2 months" in got[2]
    assert got[3] == got[4] == got[5] == ""


def test_the_chosen_return_period_is_the_one_shown_as_pressed():
    """The Themes page redraws only its table, so the period buttons must be re-marked
    after a click or the highlight stays on the old choice."""
    fake = ('const mk = (p) => ({dataset: {period: p}, attrs: {},'
            ' setAttribute(k, v) { this.attrs[k] = v; }});'
            'const btns = ["3m", "6m", "12m"].map(mk);'
            'const root = {querySelectorAll: () => btns}; const S = {period: "6m"};')
    got = _node(fake + _helper("markPeriod")
                + 'markPeriod(root); console.log(JSON.stringify(btns.map((b) =>'
                  ' b.attrs["aria-pressed"])))')
    assert got == ["false", "true", "false"]
    assert "markPeriod(document)" in _function("bindPeriod")


def test_a_summary_is_not_cut_at_an_abbreviation():
    got = _node(_helper("ABBREV") + _helper("firstSentence")
                + 'console.log(JSON.stringify([firstSentence("Companies describe U.S. export'
                  ' controls on advanced chips. They expect more."),'
                  ' firstSentence("Demand from Acme Inc. and its peers is rising. More follows."),'
                  ' firstSentence("Orders for memory chips fell sharply. Prices followed."),'
                  ' firstSentence("No full stop here")]))')
    assert got == ["Companies describe U.S. export controls on advanced chips.",
                   "Demand from Acme Inc. and its peers is rising.",
                   "Orders for memory chips fell sharply.", "No full stop here"]


def test_counts_of_one_are_singular_and_short_histories_are_not_zero_months():
    got = _node(_helper("count") + _helper("monthsText")
                + 'console.log(JSON.stringify([count(1, "price link"), count(0, "theme"),'
                  ' count(2, "company", "companies"), monthsText(0), monthsText(1),'
                  ' monthsText(5)]))')
    assert got == ["1 price link", "0 themes", "2 companies", "Under a month", "1 month",
                   "5 months"]


def test_figures_from_an_earlier_month_are_dated_on_the_theme_page():
    """A theme not found in the latest month shows the figures of the month it was last
    found; the page must say which month, and count persistence as of the latest."""
    got = _node(_helper("staleMeasure") + _helper("persistenceNow") + """
      const t = {measures: [{t: "2026-09-30", present: true, persistence_12: 9},
                            {t: "2026-10-31", present: false, persistence_12: 8}]};
      const m = t.measures[0], fresh = {measures: t.measures.slice(0, 1)};
      console.log(JSON.stringify([staleMeasure(t, m), persistenceNow(t, m),
                                  staleMeasure(fresh, m), persistenceNow(fresh, m)]))""")
    assert got == [True, 8, False, 9]
    assert "when last found" in APP and "Companies when last found" in APP


def test_price_links_that_were_not_computed_are_not_shown_as_none():
    got = _node("const S = {index: {network: {price_links: [], price_cut: null}}};"
                + _helper("priceLinksKnown")
                + "const a = priceLinksKnown(); S.index.network.price_cut = 0.3;"
                  "console.log(JSON.stringify([a, priceLinksKnown()]))")
    assert got == [False, True]


def test_the_shell_keeps_its_beta_title_and_follows_a_link_to_the_page_already_open():
    route = _function("route")
    assert 'const TITLE = "Themegraph (beta)"' in APP and "document.title = TITLE" in route
    assert '"Themegraph"' not in route and "· Themegraph`" not in APP
    # a tap on the current page's link fires no hashchange: the menu still closes
    assert 'if (a.closest("#side")) menu(false);' in APP
    assert 'if (a.getAttribute("href") === location.hash) route();' in APP


def test_the_emerging_tile_links_to_the_themes_it_counts():
    assert "route=emerging_now" in APP and '["emerging_now", "Emerging now"]' in APP
    assert 'f.route === "emerging_now" && !emergingNow.has(r.id)' in APP
