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
    assert q["names"]["titled"] == 1 and q["names"]["unclear subject"] == 1
    assert q["names"]["keywords only"] == 2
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


def test_sources_and_the_last_run_are_reported_when_given():
    docs = pd.DataFrame([
        {"symbol": "AAA", "doc_type": "transcript", "available_at": "2026-11-01"},
        {"symbol": "AAA", "doc_type": "10-Q:mdna", "available_at": "2026-11-02"},
        {"symbol": "BBB", "doc_type": "10-K:business", "available_at": "2026-10-02"},
        {"symbol": "CCC", "doc_type": "transcript", "available_at": "2025-01-02"}])  # too old
    co = [SimpleNamespace(symbol=s, listed=None, delisted=d) for s, d in
          (("AAA", None), ("BBB", None), ("CCC", None), ("GONE", dt.date(2026, 10, 5)))]
    status = {"ok": True, "warnings": {"labels": "TypeError: no key"},
              "late_documents": {"total": 81}, "price_gaps": [{}], "pending_snapshots": []}
    q = quality(_reg(), docs=docs, issuers=co, status=status)
    assert q["sources"] == {"listed": 3, "no_documents": ["CCC"], "no_transcript": ["BBB"],
                            "no_filing_or_site": []}
    assert q["run"]["failed_optional_steps"] == {"labels": "TypeError: no key"}
    assert q["run"]["late_documents"] == 81 and q["run"]["price_gaps"] == 1
    text = markdown(q)
    assert "| Active themes | 4 |" in text and "no score" in text
    assert "AAA supplies 90% of 10 passages" in text
    assert "- No earnings-call transcript: BBB" in text and "- labels: TypeError" in text
