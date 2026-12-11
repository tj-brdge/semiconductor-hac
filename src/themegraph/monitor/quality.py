"""A review queue for the monitor's own output (docs/OPERATIONS.md).

Written at every refresh and on demand (`themegraph monitor quality`). It is a list
of things for a person to read, not a grade: there is no composite score, nothing
here feeds the monitor, and an item on a list is not an error. Each list states
what was counted and the cut-off used. The cut-offs choose what is printed; they
are not rules of the monitor and change nothing in it.

Lists, from the registry, the stored documents and the last run's status:
- names: active themes shown under keywords, split into those where a title was
  attempted and the subject judged unclear and those still waiting for a title;
- filing-heavy: themes found almost only in filings (where standard wording gathers);
- overlap: pairs of active themes that share most of their keywords;
- reversals: statuses that changed and changed back;
- concentration: themes whose passages come mostly from one company;
- currency: active themes whose latest month could not be observed;
- sources: listed companies missing a kind of document in the current window, and
  those whose filings only begin recently;
- the last run: failed optional steps, late documents, price gaps.
A theme on more than one list is shown first, with the reasons side by side.
"""
from __future__ import annotations

import json
import zipfile
from itertools import combinations
from pathlib import Path

import numpy as np
import pandas as pd

from .export import observation
from .naming import ACTIVE

ONE_COMPANY = 0.5      # listed when one company supplies more than half the passages
SHARED_KEYWORDS = 4    # listed when two themes share at least 4 of their top 8 keywords
FILING_SHARE = 0.9     # listed when at least 90% of a theme's passages are filing text
MONTHS = 12            # status changes are counted over the last 12 month-ends
BACK_WITHIN = 3        # a reversal: back to the earlier status within 3 month-ends
RECENT_FILINGS = 365   # "filings begin recently": first filing within this many days
SHOW = 25
KINDS = ("transcript", "filing", "company site")

DEFINITIONS = (
    ("Active", "published, with status new, stable, strengthening or cooling"),
    ("Shown under keywords", "no written title: the theme carries its three most "
     "distinctive words"),
    ("Subject judged unclear", "a title was attempted and the passages did not point to "
     "one subject; the theme keeps its keywords and is not asked again"),
    ("Awaiting a title", "no title has been attempted yet"),
    ("Filing-heavy", f"at least {FILING_SHARE:.0%} of the theme's passages in its latest "
     "month are filing text"),
    ("Possible overlap", f"two active themes share at least {SHARED_KEYWORDS} of their top "
     "8 keywords"),
    ("Status reversal", f"a status change followed within {BACK_WITHIN} month-ends by a "
     f"change back, counted over the last {MONTHS} month-ends"),
    ("One-company theme", f"one company supplies more than {ONE_COMPANY:.0%} of the "
     "passages in the latest month"),
    ("Not observed", "too few of the theme's companies had documents in the latest month "
     "to say whether it is still discussed"),
    ("Filings begin recently", f"the company's first stored filing is less than "
     f"{RECENT_FILINGS} days before the latest month-end"),
)


def _title(th: dict) -> str:
    return (th.get("label") or {}).get("title") or th.get("name") or th["id"]


def _latest(th: dict) -> dict:
    return next((r for r in reversed(th.get("measures", [])) if r.get("present")), {})


def _name_kind(th: dict) -> str:
    """titled, or one of the two reasons a theme is still shown under keywords."""
    lab = th.get("label") or {}
    if lab.get("status") == "ambiguous":
        return "judged_unclear"
    return "titled" if lab.get("source") in ("claude", "curated") else "awaiting_title"


def _reversals(th: dict, snaps: list[str]) -> tuple[int, int]:
    pos = {s: i for i, s in enumerate(snaps)}
    recent = set(snaps[-MONTHS:])
    hist = [h for h in th.get("status_history", []) if h.get("from") != "new"]
    changes = [h for h in hist if h["t"] in recent]
    back = 0
    for a, b in zip(hist, hist[1:], strict=False):
        if b["t"] in recent and b["to"] == a["from"] and a["t"] in pos and b["t"] in pos \
                and pos[b["t"]] - pos[a["t"]] <= BACK_WITHIN:
            back += 1
    return len(changes), back


def _cos(a, b) -> float | None:
    if a is None or b is None:
        return None
    n = float(np.linalg.norm(a) * np.linalg.norm(b))
    return round(float(np.dot(a, b)) / n, 3) if n else None


def _kind(doc_type: pd.Series) -> np.ndarray:
    return np.where(doc_type == "transcript", "transcript",
                    np.where(doc_type.str.startswith("ir:"), "company site", "filing"))


def sources(docs, issuers, t: pd.Timestamp, window_days: int) -> dict | None:
    """Which kinds of document each listed company has in the window ending at `t`.
    A gap is a fact about what was downloaded, not a judgement of the company: a
    company with no transcript is still read through its filings, and the reverse.
    Themes can only be seen in the kinds of text a company has."""
    if docs is None or not len(docs) or "doc_type" not in docs:
        return None
    avail = pd.to_datetime(docs["available_at"], utc=True)
    kind = pd.Series(_kind(docs["doc_type"]), index=docs.index)
    inwin = (avail <= t) & (avail > t - pd.Timedelta(days=window_days))
    have = pd.crosstab(docs.loc[inwin, "symbol"], kind[inwin]) if inwin.any() \
        else pd.DataFrame()
    known = avail <= t
    last = avail[known].groupby(docs.loc[known, "symbol"]).max()
    first_filing = avail[known & (kind == "filing")].groupby(docs["symbol"]).min()
    day, rows = t.date(), []
    for i in issuers:
        if (i.listed and i.listed > day) or (i.delisted and i.delisted <= day):
            continue
        got = {k: int(have.at[i.symbol, k]) if i.symbol in have.index and k in have else 0
               for k in KINDS}
        ff = first_filing.get(i.symbol)
        gap = ("no documents" if not sum(got.values()) else
               "no transcript" if not got["transcript"] else
               "transcript only" if not got["filing"] and not got["company site"] else None)
        rows.append({"symbol": i.symbol, "name": getattr(i, "name", None), "gap": gap, **got,
                     "last_document": str(last[i.symbol].date()) if i.symbol in last else None,
                     "first_filing": str(ff.date()) if ff is not None else None,
                     "filings_begin_recently": bool(
                         ff is not None and (t - ff).days < RECENT_FILINGS)})
    pick = lambda g: [r["symbol"] for r in rows if r["gap"] == g]  # noqa: E731
    return {"listed": len(rows), "window_days": window_days, "as_of": str(day),
            "no_documents": pick("no documents"), "no_transcript": pick("no transcript"),
            "no_filing_or_site": pick("transcript only"),
            "filings_begin_recently": [r["symbol"] for r in rows
                                       if r["filings_begin_recently"]],
            "companies": [r for r in rows if r["gap"] or r["filings_begin_recently"]]}


def quality(reg: dict, vectors: dict | None = None, docs=None, issuers=(),
            window_days: int = 180, status: dict | None = None) -> dict:
    snaps = reg.get("snapshots", [])
    pub = [t for t in reg.get("themes", {}).values() if t.get("published")]
    act = [t for t in pub if t.get("status") in ACTIVE]
    by_status: dict[str, int] = {}
    for t in pub:
        by_status[t.get("status", "?")] = by_status.get(t.get("status", "?"), 0) + 1
    why: dict[str, list[str]] = {}        # theme id -> the lists it is on

    def on(tid: str, reason: str) -> None:
        why.setdefault(tid, []).append(reason)

    names = {"titled": 0, "judged_unclear": 0, "awaiting_title": 0}
    untitled = []
    for t in act:
        k = _name_kind(t)
        names[k] += 1
        if k != "titled":
            untitled.append({"id": t["id"], "name": t.get("name"), "why": k})
            if k == "judged_unclear":
                on(t["id"], "subject judged unclear")
    names["under_keywords"] = names["judged_unclear"] + names["awaiting_title"]

    conc, thin, filings = [], 0, []
    for t in act:
        row = _latest(t)
        by = row.get("passages_by_issuer") or {}
        tot = sum(by.values())
        if tot:
            sym, n = max(by.items(), key=lambda kv: kv[1])
            if n / tot > ONE_COMPANY:
                conc.append({"id": t["id"], "title": _title(t), "company": sym,
                             "share": round(n / tot, 3), "companies": len(by),
                             "passages": int(tot)})
                on(t["id"], f"{sym} supplies {n / tot:.0%} of its passages")
        thin += row.get("n_issuers", 0) <= 2
        f = (row.get("evidence_roles") or {}).get("filing")
        if f is not None and f >= FILING_SHARE:
            filings.append({"id": t["id"], "title": _title(t), "filing_share": f,
                            "companies": row.get("n_issuers"),
                            "sectors": len(row.get("sectors") or []),
                            "months_present_of_12": row.get("persistence_12")})
            on(t["id"], f"{f:.0%} filing text")

    flips = []
    changed = 0
    for t in act:
        n, back = _reversals(t, snaps)
        changed += n > 0
        if back:
            flips.append({"id": t["id"], "title": _title(t), "changes": n, "reversals": back,
                          "status": t["status"]})
            on(t["id"], f"status reversed {back} time{'s' if back > 1 else ''}")

    pairs = []
    for a, b in combinations(act, 2):
        ka, kb = set(a.get("keywords", [])[:8]), set(b.get("keywords", [])[:8])
        if len(ka & kb) < SHARED_KEYWORDS:
            continue
        ia, ib = set(_latest(a).get("issuers", [])), set(_latest(b).get("issuers", []))
        pairs.append({"a": a["id"], "a_title": _title(a), "b": b["id"], "b_title": _title(b),
                      "shared_keywords": sorted(ka & kb),
                      "companies_in_both": len(ia & ib), "companies_in_either": len(ia | ib),
                      "similarity": _cos((vectors or {}).get(a["id"]),
                                         (vectors or {}).get(b["id"]))})
        on(a["id"], f"possible overlap with {b['id']}")
        on(b["id"], f"possible overlap with {a['id']}")

    stale = []
    for t in act:
        o = observation(t)
        if not o["current"]:
            stale.append({"id": t["id"], "title": _title(t), "status": t["status"],
                          "months_unobserved": o["months_unobserved"],
                          "last_observed": o["last_observed"]})
            on(t["id"], "latest month not observed")

    # Read first: themes on more than one list. Ordered by what a reader can check,
    # not by a score: no confirmed subject first, then the number of lists, then how
    # few of the last 12 months the theme was present.
    by_id = {t["id"]: t for t in act}
    first = []
    for tid, reasons in why.items():
        lists = {r.split(" with ")[0] if r.startswith("possible overlap") else r
                 for r in reasons}
        if len(lists) < 2:
            continue
        row = _latest(by_id[tid])
        first.append({"id": tid, "title": _title(by_id[tid]), "reasons": reasons,
                      "lists": len(lists), "status": by_id[tid]["status"],
                      "months_present_of_12": row.get("persistence_12"),
                      "unclear": "subject judged unclear" in reasons})
    first.sort(key=lambda x: (not x["unclear"], -x["lists"],
                              x["months_present_of_12"] if x["months_present_of_12"]
                              is not None else 99, x["id"]))

    st = status or {}
    late = st.get("late_documents") or {}
    run = None if status is None else {
        "ok": st.get("ok"), "failed_optional_steps": {
            k: str(v)[:160] for k, v in (st.get("warnings") or {}).items()},
        "late_document_month_end_counts": late.get("total") if isinstance(late, dict) else None,
        "late_documents_distinct": late.get("distinct") if isinstance(late, dict) else None,
        # absent when the run stopped before that check: unknown, not none
        "price_gaps": len(st["price_gaps"]) if st.get("price_gaps") is not None else None,
        "pending_month_ends": len(st["pending_snapshots"])
        if st.get("pending_snapshots") is not None else None}
    return {
        "through": snaps[-1] if snaps else None, "month_ends": len(snaps),
        "inventory": {"published": len(pub), "active": len(act), "by_status": by_status},
        "names": {**names, "list": untitled},
        "read_first": first,
        "concentration": {"one_company_majority": sorted(conc, key=lambda x: -x["share"]),
                          "two_companies_or_fewer": int(thin)},
        "stability": {"changed_in_last_12": int(changed),
                      "reversed": sorted(flips, key=lambda x: -x["reversals"])},
        "overlap": sorted(pairs, key=lambda x: -len(x["shared_keywords"])),
        "evidence_mix": sorted(filings, key=lambda x: -(x["filing_share"] or 0)),
        "currency": sorted(stale, key=lambda x: -x["months_unobserved"]),
        "sources": sources(docs, issuers, pd.Timestamp(snaps[-1]), window_days)
        if snaps else None,
        "run": run}


def _of(n: int, d: int) -> str:
    return f"{n} of {d}" + (f" ({n / d:.0%})" if d else "")


def markdown(q: dict) -> str:
    inv, n = q["inventory"], q["inventory"]["active"]
    nm, src, run = q["names"], q.get("sources"), q.get("run")
    out = ["# Review queue", "",
           f"Themes processed through {str(q['through'])[:10]} ({q['month_ends']} month-ends). "
           "These are items for a person to read, not errors and not a grade. A theme is "
           "listed because it matches a stated pattern; whether anything is wrong with it "
           "is a judgement this report does not make. There is no score, and nothing here "
           "changes the monitor.", "",
           "| List | Items |", "|---|---|",
           f"| Published themes | {inv['published']} |",
           f"| Active themes | {n} |",
           f"| Active themes shown under keywords | {_of(nm['under_keywords'], n)} |",
           f"| - a title was attempted and the subject judged unclear | "
           f"{nm['judged_unclear']} |",
           f"| - no title attempted yet | {nm['awaiting_title']} |",
           f"| Filing-heavy active themes | {_of(len(q['evidence_mix']), n)} |",
           f"| Possible overlaps (pairs) | {len(q['overlap'])} |",
           f"| Active themes with a recent status reversal | "
           f"{_of(len(q['stability']['reversed']), n)} |",
           f"| Active themes whose status changed in the last {MONTHS} month-ends | "
           f"{_of(q['stability']['changed_in_last_12'], n)} |",
           f"| One-company themes | "
           f"{_of(len(q['concentration']['one_company_majority']), n)} |",
           f"| Themes with two companies or fewer | "
           f"{_of(q['concentration']['two_companies_or_fewer'], n)} |",
           f"| Active themes not observed in the latest month | "
           f"{_of(len(q['currency']), n)} |",
           f"| Themes on more than one list | {len(q['read_first'])} |"]
    if src:
        out += [f"| Listed companies with no documents in the window | "
                f"{_of(len(src['no_documents']), src['listed'])} |",
                f"| Listed companies with documents but no transcript | "
                f"{_of(len(src['no_transcript']), src['listed'])} |",
                f"| Listed companies with a transcript but no filing or company-site "
                f"document | {_of(len(src['no_filing_or_site']), src['listed'])} |",
                f"| Listed companies whose filings begin recently | "
                f"{_of(len(src['filings_begin_recently']), src['listed'])} |"]
    if run:
        out += [f"| Optional steps that failed in the last run | "
                f"{len(run['failed_optional_steps'])} |",
                f"| Price gaps in the last run | "
                f"{'not recorded' if run['price_gaps'] is None else run['price_gaps']} |"]
    out += ["", "Published by status: " + ", ".join(
        f"{k} {v}" for k, v in sorted(inv["by_status"].items(), key=lambda kv: -kv[1])) + ".",
        "", "## What each list means", "",
        "| Term | Definition |", "|---|---|"]
    out += [f"| {k} | {v} |" for k, v in DEFINITIONS]
    out += ["", "The cut-offs decide what is printed here. They are not rules of the "
            "monitor."]

    def section(title, rows, line, note=""):
        if not rows:
            return
        out.extend(["", f"## {title}", ""] + ([note, ""] if note else []))
        out.extend(line(r) for r in rows[:SHOW])
        if len(rows) > SHOW:
            out.append(f"- and {len(rows) - SHOW} more (all are in quality.json)")

    def months(r):
        m = r.get("months_present_of_12")
        return "" if m is None else f"; present {m} of the last 12 months"

    section("Read first: themes on more than one list", q["read_first"],
            lambda r: f"- **{r['title']} ({r['id']})**: {'; '.join(r['reasons'])}"
                      f"{months(r)}; now {r['status']}",
            "Ordered by what can be checked, not by a score: themes with no confirmed "
            "subject first, then by the number of lists, then by how few of the last 12 "
            "months they were present. Being here is a reason to read the theme's "
            "passages, not a finding against it.")
    section("Shown under keywords", nm["list"],
            lambda r: f"- {r['name']} ({r['id']}): " + (
                "a title was attempted; the subject was judged unclear"
                if r["why"] == "judged_unclear" else "no title attempted yet"))
    section("Filing-heavy", q["evidence_mix"],
            lambda r: f"- {r['title']} ({r['id']}): {r['filing_share']:.0%} filing text; "
                      f"{r['companies']} companies, {r['sectors']} sectors{months(r)}",
            "Standard legal wording gathers in filings, so these are worth reading. Some "
            "are real subjects that companies write about and do not discuss on calls.")
    section("Possible overlaps", q["overlap"],
            lambda r: f"- {r['a_title']} ({r['a']}) and {r['b_title']} ({r['b']}): share "
                      f"{', '.join(r['shared_keywords'])}; {r['companies_in_both']} of "
                      f"{r['companies_in_either']} companies in both"
                      + (f"; similarity {r['similarity']}" if r["similarity"] is not None
                         else ""),
            "Shared keywords do not show that two themes are one. Pairs with few "
            "companies in common may be the same words used about different things.")
    section("Recent status reversals", q["stability"]["reversed"],
            lambda r: f"- {r['title']} ({r['id']}): {r['changes']} changes in the last "
                      f"{MONTHS} month-ends, {r['reversals']} reversed; now {r['status']}",
            "A reversal can be real (discussion rose and fell) or a product of the "
            "three-month comparison. The theme's monthly history shows which.")
    section("One-company themes", q["concentration"]["one_company_majority"],
            lambda r: f"- {r['title']} ({r['id']}): {r['company']} supplies {r['share']:.0%} "
                      f"of {r['passages']} passages; {r['companies']} companies in all")
    section("Latest month not observed", q["currency"],
            lambda r: f"- {r['title']} ({r['id']}): {r['months_unobserved']} months without "
                      f"enough documents; status {r['status']} carried from "
                      f"{str(r['last_observed'])[:10]}")
    if src and src["companies"]:
        out += ["", "## Source coverage by company", "",
                f"Documents public in the {src['window_days']} days to {src['as_of']}. A "
                "theme can only be seen in the kinds of text a company has, so a company "
                "listed here is under-represented, not absent by choice.", "",
                "| Company | Transcripts | Filings | Company site | Last document | "
                "First filing | Limitation |", "|---|---|---|---|---|---|---|"]
        for r in src["companies"]:
            lim = [{"no documents": "No documents in the window",
                    "no transcript": "No earnings-call transcript in the window",
                    "transcript only": "Transcripts only: no filing or company-site "
                                       "document"}[r["gap"]]] if r["gap"] else []
            if r["filings_begin_recently"]:
                lim.append(f"Filings begin {r['first_filing']}: little filing history")
            who = f"{r['name']} ({r['symbol']})" if r.get("name") else r["symbol"]
            out.append(f"| {who} | {r['transcript']} | {r['filing']} | {r['company site']} | "
                       f"{r['last_document'] or 'none'} | {r['first_filing'] or 'none'} | "
                       f"{'; '.join(lim)} |")
    if run and (run["late_document_month_end_counts"] or run["failed_optional_steps"]):
        out += ["", "## The last run", ""]
        if run["late_document_month_end_counts"]:
            d = run["late_documents_distinct"]
            out.append(f"- Late documents: {f'{d} distinct documents, ' if d else ''}"
                       f"{run['late_document_month_end_counts']} month-end counts (a document "
                       "is counted once for every month-end whose window held it). "
                       "`themegraph monitor late` lists them.")
        out += [f"- Optional step failed: {k}: {v}"
                for k, v in run["failed_optional_steps"].items()]
    return "\n".join(out) + "\n"


def write(state: Path, reg, docs, issuers, window_days: int, status: dict | None) -> str:
    """Write quality.md and quality.json next to the registry; return the markdown."""
    q = quality(reg.data, getattr(reg, "vectors", None), docs, issuers, window_days, status)
    text = markdown(q)
    state.mkdir(parents=True, exist_ok=True)
    (state / "quality.json").write_text(json.dumps(q, indent=1, default=str))
    (state / "quality.md").write_text(text)
    return text


THEME_KEYS = ("id", "name", "keywords", "status", "status_history", "first_seen", "last_seen",
              "published", "published_snapshot", "published_at", "route", "merged_into",
              "lineage", "name_history", "measures")
LABEL_KEYS = ("title", "summary", "status", "source", "note", "at")
STATE_FILES = ("quality.md", "quality.json", "late_documents.md", "coverage_report.json",
               "status_flips.md", "status_flips.json")


def bundle(state: Path, site: Path, reg: dict, out: Path) -> dict:
    """One zip to hand to a reviewer: every published theme's identity, title, status
    and monthly measures, the scorecard, the last run's status and the coverage and
    late-document reports. It holds no document text: quoted evidence is left out, so
    it carries counts and names only."""
    themes = []
    for th in reg.get("themes", {}).values():
        if not th.get("published"):
            continue
        row = {k: th.get(k) for k in THEME_KEYS}
        lab = th.get("label") or {}
        row["label"] = {k: lab.get(k) for k in LABEL_KEYS if k in lab}
        row["basket_versions"] = [
            {k: v.get(k) for k in ("version", "entry_after", "constituents", "reason")}
            for v in th.get("versions", [])]
        themes.append(row)
    held = []
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("themes.json", json.dumps(
            {"snapshots": reg.get("snapshots", []), "go_live": reg.get("go_live"),
             "themes": themes}, default=str))
        held.append("themes.json")
        for folder, names in ((state, STATE_FILES), (site / "data", ("status.json",))):
            for n in names:
                if (folder / n).exists():
                    z.write(folder / n, n)
                    held.append(n)
    return {"path": str(out), "themes": len(themes), "files": held,
            "bytes": out.stat().st_size}
