"""Covered companies that appear to have stopped trading (docs/METHOD.md).

When a covered company's price stops, a basket keeps it at its last close and the
site says the price is stale. That is right for a trading halt and wrong for a
merger: after a merger the holding should become what its shareholders received.
This module looks for the evidence, so the question is raised at the next refresh
and not weeks later:

- SEC filings made around the last close that normally accompany the end of a
  listing: Form 25 (removal from listing), Form 15 (deregistration), and Form 8-K
  with item 2.01 (completion of an acquisition), 3.01 (notice of delisting) or 5.01
  (change in control);
- the price provider's list of delisted companies.

It reports; it never changes a basket. The terms of a deal (how many shares and how
much cash per share) are a fact that has to be read from the filing and recorded in
the coverage list with its source: applying a wrong ratio would silently corrupt
every basket that holds the company.
"""
from __future__ import annotations

import datetime as dt
import re

import pandas as pd

ITEMS = {"2.01": "completion of an acquisition", "3.01": "notice of delisting",
         "5.01": "change in control"}
END_FORMS = {"25": "removal from listing", "25-NSE": "removal from listing",
             "15-12B": "deregistration", "15-12G": "deregistration",
             "15-15D": "suspension of reporting"}
BEFORE_DAYS, AFTER_DAYS = 10, 60     # window around the last close searched for filings
_CIK = re.compile(r"/edgar/data/(\d+)/")
WWW = "https://www.sec.gov"


def cik_from_documents(docs: pd.DataFrame | None, symbol: str) -> int | None:
    """The company's SEC number from a filing already stored for it. A company that
    has stopped trading drops out of the SEC's ticker list, so the list cannot be
    used for exactly the companies this module is about."""
    if docs is None or not len(docs) or "url" not in docs or "symbol" not in docs:
        return None
    urls = docs.loc[docs["symbol"] == symbol, "url"].dropna().astype(str)
    for u in urls.iloc[::-1]:
        m = _CIK.search(u)
        if m:
            return int(m.group(1))
    return None


def filing_evidence(filings: pd.DataFrame, cik: int, last_price: dt.date,
                    as_of: dt.date | None = None) -> list[dict]:
    """Filings near the last close that normally mark the end of a listing."""
    if filings is None or not len(filings) or "form" not in filings:
        return []
    f = filings.copy()
    f["filed"] = pd.to_datetime(f["filingDate"], errors="coerce").dt.date
    lo, hi = last_price - dt.timedelta(days=BEFORE_DAYS), last_price + dt.timedelta(
        days=AFTER_DAYS)
    if as_of is not None:
        hi = min(hi, as_of)
    out = []
    for r in f[(f["filed"] >= lo) & (f["filed"] <= hi)].itertuples():
        form = str(r.form).upper()
        items = [i.strip() for i in str(getattr(r, "items", "") or "").split(",") if i.strip()]
        what = None
        if form in END_FORMS:
            what = END_FORMS[form]
        elif form == "8-K":
            hits = [ITEMS[i] for i in items if i in ITEMS]
            what = "; ".join(hits) or None
        if what is None:
            continue
        acc = str(r.accessionNumber).replace("-", "")
        name = getattr(r, "primaryDocument", "") or ""
        out.append({"source": "SEC", "form": form, "items": [i for i in items if i in ITEMS],
                    "what": what, "filed": str(r.filed),
                    "url": f"{WWW}/Archives/edgar/data/{cik}/{acc}/{name}"})
    return sorted(out, key=lambda e: e["filed"])


def provider_evidence(rows: list[dict], symbol: str) -> dict | None:
    """The provider's delisted-companies entry for the symbol, if it has one."""
    for r in rows or []:
        if str(r.get("symbol", "")).upper() == symbol.upper():
            when = next((r[k] for k in ("delistedDate", "delisted_date", "date")
                         if r.get(k)), None)
            return {"source": "price provider", "delisted": when and str(when)[:10]}
    return None


def investigate(gaps: list[dict], universe, docs: pd.DataFrame | None = None, *,
                edgar=None, delisted_rows=None, as_of: dt.date | None = None,
                log=print) -> list[dict]:
    """Annotate each gap that belongs to a covered company. Adds `evidence` (possibly
    empty) and `reading`: "ended" when a filing or the provider says the listing
    ended, else "unexplained". Benchmarks and gaps with no last price are passed
    through untouched. A failed lookup is noted on the gap and never raises."""
    by = {i.symbol: i for i in universe.issuers}
    out = []
    for g in gaps or []:
        g = dict(g)
        issuer = by.get(g["symbol"])
        if issuer is None or not g.get("last_price"):
            out.append(g)
            continue
        last = dt.date.fromisoformat(g["last_price"])
        evidence, problems = [], []
        cik = issuer.cik or cik_from_documents(docs, issuer.symbol)
        if edgar is not None and getattr(issuer, "sec_filer", True):
            if cik is None:
                problems.append("no SEC number known for this company")
            else:
                try:
                    evidence += filing_evidence(edgar.filings(int(cik)), int(cik), last, as_of)
                except Exception as e:  # noqa: BLE001 - a lookup must not stop a refresh
                    problems.append(f"SEC filings not read ({type(e).__name__}: {e})")
        p = provider_evidence(delisted_rows, issuer.symbol)
        if p:
            evidence.append(p)
        g.update(evidence=evidence, reading="ended" if evidence else "unexplained",
                 name=issuer.name)
        if problems:
            g["lookup_problems"] = problems
        out.append(g)
        log(f"  {issuer.symbol}: no close since {last}; "
            + (f"{len(evidence)} sign(s) that its listing ended" if evidence
               else "no filing or provider record explains it"))
    return out


def sentence(g: dict) -> str:
    """One line for status.json and the refresh's printed result."""
    who = f"{g.get('name') or g['symbol']} ({g['symbol']})"
    if g.get("reading") != "ended":
        return (f"{who}: no close since {g['last_price']} and nothing found that explains "
                "it; baskets hold it at the last close")
    parts = [f"{e['form']} ({e['what']}) filed {e['filed']}: {e['url']}" if e["source"] == "SEC"
             else "the price provider lists it as delisted"
             + (f" on {e['delisted']}" if e.get("delisted") else "")
             for e in g["evidence"][:3]]
    return (f"{who} appears to have stopped trading after {g['last_price']}: "
            + "; ".join(parts) + ". Its terms are not recorded, so baskets hold it at the "
            "last close. Record `delisted` and `successor` (shares and cash per share, "
            "with the filing as source) in the coverage list")
