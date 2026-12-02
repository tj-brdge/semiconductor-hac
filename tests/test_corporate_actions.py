"""A covered company whose price stops is checked for signs that its listing ended
(monitor/corporate_actions.py). The check reports; it never changes a basket."""
import datetime as dt
from types import SimpleNamespace as NS

import pandas as pd

from themegraph.config import load_universe
from themegraph.monitor import corporate_actions as C

LAST = dt.date(2026, 10, 2)


def _filings():
    return pd.DataFrame({
        "form": ["10-Q", "8-K", "8-K", "25-NSE", "15-12B", "8-K"],
        "filingDate": ["2026-08-01", "2026-09-30", "2026-10-05", "2026-10-05", "2026-10-15",
                       "2027-03-01"],
        "items": ["", "8.01", "2.01,3.01,5.01", "", "", "2.01"],
        "accessionNumber": [f"0000950103-26-0{i:05d}" for i in range(6)],
        "primaryDocument": ["q.htm", "a.htm", "close.htm", "", "d.htm", "late.htm"]})


def test_filings_that_mark_the_end_of_a_listing_are_found_near_the_last_close():
    ev = C.filing_evidence(_filings(), 1604778, LAST)
    assert [(e["form"], e["filed"]) for e in ev] == [
        ("8-K", "2026-10-05"), ("25-NSE", "2026-10-05"), ("15-12B", "2026-10-15")]
    close = ev[0]
    assert close["items"] == ["2.01", "3.01", "5.01"]
    assert "completion of an acquisition" in close["what"]
    assert close["url"].endswith("/edgar/data/1604778/000095010326000002/close.htm")
    # an ordinary 8-K, a quarterly report and a filing months later are not evidence
    assert not any(e["filed"] in ("2026-09-30", "2026-08-01", "2027-03-01") for e in ev)


def test_evidence_respects_the_as_of_date():
    assert C.filing_evidence(_filings(), 1, LAST, as_of=dt.date(2026, 10, 3)) == []
    assert len(C.filing_evidence(_filings(), 1, LAST, as_of=dt.date(2026, 10, 5))) == 2


def test_the_sec_number_comes_from_a_stored_filing():
    docs = pd.DataFrame({"symbol": ["AAA", "QRVO", "QRVO"], "url": [
        "https://www.sec.gov/Archives/edgar/data/1/x.htm", None,
        "https://www.sec.gov/Archives/edgar/data/1604778/0001/q.htm"]})
    assert C.cik_from_documents(docs, "QRVO") == 1604778
    assert C.cik_from_documents(docs, "ZZZ") is None and C.cik_from_documents(None, "A") is None


def _universe(**kw):
    issuers = [NS(symbol="QRVO", name="Qorvo", cik=kw.get("cik"), sec_filer=True),
               NS(symbol="6857.T", name="Advantest", cik=None, sec_filer=False)]
    return NS(issuers=issuers, benchmarks=["SPY"])


def test_a_gap_is_read_as_ended_only_with_evidence_and_never_raises():
    gaps = [{"symbol": "QRVO", "last_price": "2026-10-02", "sessions_behind": 41},
            {"symbol": "6857.T", "last_price": "2026-11-20", "sessions_behind": 7},
            {"symbol": "SPY", "last_price": None, "sessions_behind": None}]
    edgar = NS(filings=lambda cik: _filings())
    out = C.investigate(gaps, _universe(cik=1604778), edgar=edgar, log=lambda *a: None)
    q, a, spy = out
    assert q["reading"] == "ended" and len(q["evidence"]) == 3 and q["name"] == "Qorvo"
    assert a["reading"] == "unexplained" and a["evidence"] == []     # not an SEC filer
    assert "reading" not in spy                                      # a benchmark
    text = C.sentence(q)
    assert "appears to have stopped trading" in text and "successor" in text
    assert "nothing found that explains" in C.sentence(a)

    def boom(cik):
        raise OSError("blocked")
    out = C.investigate(gaps[:1], _universe(cik=1), edgar=NS(filings=boom),
                        delisted_rows=[{"symbol": "qrvo", "delistedDate": "2026-10-05"}],
                        log=lambda *a: None)
    assert out[0]["reading"] == "ended"                # the provider's list still counts
    assert out[0]["evidence"] == [{"source": "price provider", "delisted": "2026-10-05"}]
    assert "SEC filings not read" in out[0]["lookup_problems"][0]
    out = C.investigate(gaps[:1], _universe(), edgar=edgar, log=lambda *a: None)
    assert out[0]["reading"] == "unexplained" and "no SEC number" in out[0]["lookup_problems"][0]


def test_qorvo_is_recorded_with_its_terms_and_source():
    for path in ("config/universe.yaml", "config/tech_v2/universe.yaml"):
        q = next(i for i in load_universe(path).issuers if i.symbol == "QRVO")
        assert q.delisted == dt.date(2026, 10, 5)
        assert (q.successor.symbol, q.successor.shares, q.successor.cash) == ("SWKS", 0.96, 32.5)
        assert q.successor.source.startswith("https://www.sec.gov/Archives/edgar/data/1604778/")
