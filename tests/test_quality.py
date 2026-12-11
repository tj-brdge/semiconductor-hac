"""The output scorecard (monitor/quality.py): counts weaknesses, grades nothing."""
import datetime as dt
from types import SimpleNamespace

import numpy as np
import pandas as pd

from themegraph.monitor.quality import markdown, quality

S = [f"2026-{m:02d}-28 23:59:59+00:00" for m in range(1, 13)]


def _theme(tid, kw, by, status="stable", roles=None, label=None, hist=(), last=None):
    row = {"t": S[-1], "present": True, "observed": True, "passages_by_issuer": by,
           "issuers": sorted(by), "n_issuers": len(by), "sectors": ["semis"],
           "persistence_12": 12, "evidence_roles": roles or {"filing": 0.3}}
    return {"id": tid, "name": " · ".join(kw[:3]), "keywords": kw, "published": True,
            "status": status, "label": label, "status_history": list(hist),
            "measures": [row] + ([last] if last else [])}


def _reg():
    titled = {"source": "claude", "status": "clear", "title": "Advanced packaging capacity"}
    themes = [
        _theme("t1", list("abcdefgh"), {"AAA": 9, "BBB": 1}, label=titled),
        _theme("t2", list("abcdwxyz"), {"AAA": 3, "BBB": 3, "CCC": 4},
               roles={"filing": 0.95}, label={"source": "claude", "status": "ambiguous"}),
        _theme("t3", list("mnopqrst"), {"BBB": 5, "CCC": 5}, status="cooling",
               hist=[{"t": S[8], "from": "stable", "to": "strengthening"},
                     {"t": S[9], "from": "strengthening", "to": "stable"},
                     {"t": S[11], "from": "stable", "to": "cooling"}]),
        _theme("t4", list("ijkluvab"), {"CCC": 4, "DDD": 4, "AAA": 4},
               last={"t": S[-1], "present": False, "observed": False, "share": None}),
        _theme("t5", list("abcdefgh"), {"AAA": 10}, status="inactive"),
    ]
    return {"snapshots": S, "themes": {t["id"]: t for t in themes}}


def test_each_weakness_is_counted_once_and_named():
    q = quality(_reg(), vectors={"t1": np.array([1.0, 0.0]), "t2": np.array([1.0, 0.0])})
    assert q["inventory"] == {"published": 5, "active": 4,
                              "by_status": {"stable": 3, "cooling": 1, "inactive": 1}}
    # Three themes are shown under keywords, for two different reasons that add up.
    nm = q["names"]
    assert (nm["titled"], nm["under_keywords"], nm["judged_unclear"], nm["awaiting_title"]) \
        == (1, 3, 1, 2)
    assert {r["id"]: r["why"] for r in nm["list"]} == {
        "t2": "judged_unclear", "t3": "awaiting_title", "t4": "awaiting_title"}
    assert [(c["id"], c["company"], c["share"]) for c in
            q["concentration"]["one_company_majority"]] == [("t1", "AAA", 0.9)]
    # the inactive theme is not measured, however concentrated or similar it is
    assert all("t5" not in (p["a"], p["b"]) for p in q["overlap"])
    (pair,) = q["overlap"]
    assert (pair["a"], pair["b"], pair["shared_keywords"], pair["similarity"]) == \
        ("t1", "t2", ["a", "b", "c", "d"], 1.0)
    assert pair["companies_in_both"] == 2 and pair["companies_in_either"] == 3
    assert [f["id"] for f in q["evidence_mix"]] == ["t2"]
    (flip,) = q["stability"]["reversed"]
    assert (flip["id"], flip["changes"], flip["reversals"]) == ("t3", 3, 1)
    assert [c["id"] for c in q["currency"]] == ["t4"]
    assert q["sources"] is None and q["run"] is None    # not given, so not claimed


def test_themes_on_more_than_one_list_are_read_first_without_a_score():
    q = quality(_reg(), vectors={})
    first = q["read_first"]
    # t2: unclear subject, filing-heavy and a possible overlap. t1: one company and
    # an overlap. A theme on one list only (t3, t4) is not repeated here.
    assert [r["id"] for r in first] == ["t2", "t1"]
    assert first[0]["reasons"] == ["subject judged unclear", "95% filing text",
                                   "possible overlap with t1"]
    assert not any(k in r for r in first for k in ("score", "grade", "rank"))
    text = markdown(q)
    assert text.startswith("# Review queue")
    assert "not errors and not a grade" in text and "There is no score" in text
    assert "| Active themes shown under keywords | 3 of 4 (75%) |" in text
    assert "| - a title was attempted and the subject judged unclear | 1 |" in text
    assert "| - no title attempted yet | 2 |" in text
    # the definitions and cut-offs stay on the page
    for term in ("Filing-heavy", "Possible overlap", "Status reversal"):
        assert f"| {term} |" in text
    assert "at least 90% of the theme's passages" in text
    assert "at least 4 of their top 8 keywords" in text
    assert "They are not rules of the monitor" in text
    assert "a title was attempted; the subject was judged unclear" in text


def test_sources_and_the_last_run_are_reported_when_given():
    docs = pd.DataFrame([
        {"symbol": "AAA", "doc_type": "transcript", "available_at": "2026-11-01"},
        {"symbol": "AAA", "doc_type": "10-Q:mdna", "available_at": "2026-11-02"},
        {"symbol": "BBB", "doc_type": "10-K:business", "available_at": "2026-10-02"},
        {"symbol": "CCC", "doc_type": "transcript", "available_at": "2025-01-02"}])  # too old
    co = [SimpleNamespace(symbol=s, listed=None, delisted=d) for s, d in
          (("AAA", None), ("BBB", None), ("CCC", None), ("GONE", dt.date(2026, 10, 5)))]
    status = {"ok": True, "warnings": {"labels": "TypeError: no key"},
              "late_documents": {"total": 81, "distinct": 18}, "price_gaps": [{}],
              "pending_snapshots": []}
    q = quality(_reg(), docs=docs, issuers=co, status=status)
    src = q["sources"]
    assert (src["listed"], src["no_documents"], src["no_transcript"],
            src["no_filing_or_site"]) == (3, ["CCC"], ["BBB"], [])
    by = {r["symbol"]: r for r in src["companies"]}
    assert set(by) == {"AAA", "BBB", "CCC"}                  # the delisted one is not listed
    assert by["BBB"]["gap"] == "no transcript" and by["BBB"]["filing"] == 1
    assert by["CCC"]["gap"] == "no documents" and by["CCC"]["last_document"] == "2025-01-02"
    # AAA has both kinds, but its first filing is weeks old: little filing history
    assert by["AAA"]["gap"] is None and by["AAA"]["filings_begin_recently"]
    assert by["AAA"]["first_filing"] == "2026-11-02"
    assert q["run"]["failed_optional_steps"] == {"labels": "TypeError: no key"}
    assert q["run"]["late_document_month_end_counts"] == 81
    assert q["run"]["late_documents_distinct"] == 18 and q["run"]["price_gaps"] == 1
    text = markdown(q)
    assert "| Active themes | 4 |" in text
    assert "AAA supplies 90% of 10 passages" in text
    assert "| BBB | 0 | 1 | 0 | 2026-10-02 | 2026-10-02 | " \
           "No earnings-call transcript in the window; Filings begin 2026-10-02" in text
    assert "18 distinct documents, 81 month-end counts" in text
    assert "- Optional step failed: labels: TypeError" in text


def test_a_check_the_last_run_did_not_reach_is_unknown_not_zero():
    q = quality(_reg(), status={"ok": False})     # the run stopped before the price check
    assert q["run"]["price_gaps"] is None and q["run"]["pending_month_ends"] is None
    assert "| Price gaps in the last run | not recorded |" in markdown(q)
