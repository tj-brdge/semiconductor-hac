"""Is the output good enough to build on? (docs/OPERATIONS.md)

A scorecard of the monitor's own output, written at every refresh and on demand
(`themegraph monitor quality`). It measures; it does not grade. There is no
composite score and nothing here feeds the monitor: each section counts one kind of
weakness a reader would want to know about, lists the worst cases, and states the
cut-off used for listing. The cut-offs choose what to print, not what is true.

Sections, from the registry, the stored documents and the last run's status:
- inventory: published themes by status;
- names: active themes still shown under keywords;
- concentration: themes whose passages come mostly from one company;
- stability: statuses that changed and changed back;
- overlap: pairs of active themes that share most of their keywords;
- evidence mix: themes found almost only in filings (where boilerplate lives);
- currency: active themes whose latest month could not be observed;
- sources: listed companies with no transcript or no filing in the current window;
- the last run: failed optional steps, late documents, price gaps.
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
SHOW = 25


def _title(th: dict) -> str:
    return (th.get("label") or {}).get("title") or th.get("name") or th["id"]


def _latest(th: dict) -> dict:
    return next((r for r in reversed(th.get("measures", [])) if r.get("present")), {})


def _name_kind(th: dict) -> str:
    lab = th.get("label") or {}
    if lab.get("status") == "ambiguous":
        return "unclear subject"
    return {"claude": "titled", "curated": "titled"}.get(lab.get("source"), "keywords only")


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


def _sources(docs, issuers, t: pd.Timestamp, window_days: int) -> dict | None:
    if docs is None or not len(docs) or "doc_type" not in docs:
        return None
    avail = pd.to_datetime(docs["available_at"], utc=True)
    w = docs[(avail <= t) & (avail > t - pd.Timedelta(days=window_days))]
    kind = np.where(w["doc_type"] == "transcript", "transcript",
                    np.where(w["doc_type"].str.startswith("ir:"), "company site", "filing"))
    have = pd.crosstab(w["symbol"], kind) if len(w) else pd.DataFrame()
    day, rows = t.date(), []
    for i in issuers:
        if (i.listed and i.listed > day) or (i.delisted and i.delisted <= day):
            continue
        got = {k: int(have.at[i.symbol, k]) if i.symbol in have.index and k in have else 0
               for k in ("transcript", "filing", "company site")}
        rows.append({"symbol": i.symbol, **got})
    return {"listed": len(rows),
            "no_documents": [r["symbol"] for r in rows if not sum(
                r[k] for k in ("transcript", "filing", "company site"))],
            "no_transcript": [r["symbol"] for r in rows if not r["transcript"]
                              and (r["filing"] or r["company site"])],
            "no_filing_or_site": [r["symbol"] for r in rows if r["transcript"]
                                  and not r["filing"] and not r["company site"]]}


def quality(reg: dict, vectors: dict | None = None, docs=None, issuers=(),
            window_days: int = 180, status: dict | None = None) -> dict:
    snaps = reg.get("snapshots", [])
    pub = [t for t in reg.get("themes", {}).values() if t.get("published")]
    act = [t for t in pub if t.get("status") in ACTIVE]
    by_status: dict[str, int] = {}
    for t in pub:
        by_status[t.get("status", "?")] = by_status.get(t.get("status", "?"), 0) + 1

    names = {"titled": 0, "unclear subject": 0, "keywords only": 0}
    untitled = []
    for t in act:
        k = _name_kind(t)
        names[k] += 1
        if k != "titled":
            untitled.append({"id": t["id"], "name": t.get("name"), "why": k})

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
        thin += row.get("n_issuers", 0) <= 2
        f = (row.get("evidence_roles") or {}).get("filing")
        if f is not None and f >= FILING_SHARE:
            filings.append({"id": t["id"], "title": _title(t), "filing_share": f,
                            "companies": row.get("n_issuers"),
                            "sectors": len(row.get("sectors") or []),
                            "months_present_of_12": row.get("persistence_12")})

    flips = []
    changed = 0
    for t in act:
        n, back = _reversals(t, snaps)
        changed += n > 0
        if back:
            flips.append({"id": t["id"], "title": _title(t), "changes": n, "reversals": back,
                          "status": t["status"]})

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

    stale = []
    for t in act:
        o = observation(t)
        if not o["current"]:
            stale.append({"id": t["id"], "title": _title(t), "status": t["status"],
                          "months_unobserved": o["months_unobserved"],
                          "last_observed": o["last_observed"]})

    st = status or {}
    late = st.get("late_documents") or {}
    run = None if status is None else {
        "ok": st.get("ok"), "failed_optional_steps": {
            k: str(v)[:160] for k, v in (st.get("warnings") or {}).items()},
        "late_documents": late.get("total") if isinstance(late, dict) else None,
        "price_gaps": len(st.get("price_gaps") or []),
        "pending_month_ends": len(st.get("pending_snapshots") or [])}
    return {
        "through": snaps[-1] if snaps else None, "month_ends": len(snaps),
        "inventory": {"published": len(pub), "active": len(act), "by_status": by_status},
        "names": {**names, "list": untitled},
        "concentration": {"one_company_majority": sorted(conc, key=lambda x: -x["share"]),
                          "two_companies_or_fewer": int(thin)},
        "stability": {"changed_in_last_12": int(changed),
                      "reversed": sorted(flips, key=lambda x: -x["reversals"])},
        "overlap": sorted(pairs, key=lambda x: -len(x["shared_keywords"])),
        "evidence_mix": sorted(filings, key=lambda x: -(x["filing_share"] or 0)),
        "currency": sorted(stale, key=lambda x: -x["months_unobserved"]),
        "sources": _sources(docs, issuers, pd.Timestamp(snaps[-1]), window_days)
        if snaps else None,
        "run": run}


def _of(n: int, d: int) -> str:
    return f"{n} of {d}" + (f" ({n / d:.0%})" if d else "")


def markdown(q: dict) -> str:
    inv, n = q["inventory"], q["inventory"]["active"]
    src, run = q.get("sources"), q.get("run")
    out = ["# Output quality", "",
           f"Themes processed through {str(q['through'])[:10]} ({q['month_ends']} month-ends). "
           "Counts only: no score, and nothing here changes the monitor. Each line says "
           "what was counted; the cut-offs choose what is listed.", "",
           "| What | Count |", "|---|---|",
           f"| Published themes | {inv['published']} |",
           f"| Active themes | {n} |",
           f"| Active themes shown under keywords, not a title | "
           f"{_of(q['names']['keywords only'], n)} |",
           f"| Active themes whose subject was judged unclear | "
           f"{_of(q['names']['unclear subject'], n)} |",
           f"| One company supplies more than {ONE_COMPANY:.0%} of the passages | "
           f"{_of(len(q['concentration']['one_company_majority']), n)} |",
           f"| Two companies or fewer | {_of(q['concentration']['two_companies_or_fewer'], n)} |",
           f"| Status changed in the last {MONTHS} month-ends | "
           f"{_of(q['stability']['changed_in_last_12'], n)} |",
           f"| Status changed and changed back within {BACK_WITHIN} month-ends | "
           f"{_of(len(q['stability']['reversed']), n)} |",
           f"| Pairs sharing at least {SHARED_KEYWORDS} of their top 8 keywords | "
           f"{len(q['overlap'])} |",
           f"| At least {FILING_SHARE:.0%} of passages are filing text | "
           f"{_of(len(q['evidence_mix']), n)} |",
           f"| Latest month could not be observed | {_of(len(q['currency']), n)} |"]
    if src:
        out += [f"| Listed companies with no documents in the window | "
                f"{_of(len(src['no_documents']), src['listed'])} |",
                f"| Listed companies with documents but no transcript | "
                f"{_of(len(src['no_transcript']), src['listed'])} |",
                f"| Listed companies with a transcript but no filing | "
                f"{_of(len(src['no_filing_or_site']), src['listed'])} |"]
    if run:
        out += [f"| Optional steps that failed in the last run | "
                f"{len(run['failed_optional_steps'])} |",
                f"| Price gaps in the last run | {run['price_gaps']} |"]
    out += ["", "Published by status: " + ", ".join(
        f"{k} {v}" for k, v in sorted(inv["by_status"].items(), key=lambda kv: -kv[1])) + "."]

    def section(title, rows, line, note=""):
        if not rows:
            return
        out.extend(["", f"## {title}", ""] + ([note, ""] if note else []))
        out.extend(line(r) for r in rows[:SHOW])
        if len(rows) > SHOW:
            out.append(f"- and {len(rows) - SHOW} more (all are in quality.json)")

    section("Carried by one company", q["concentration"]["one_company_majority"],
            lambda r: f"- {r['title']} ({r['id']}): {r['company']} supplies {r['share']:.0%} "
                      f"of {r['passages']} passages; {r['companies']} companies in all")
    section("Status changed and changed back", q["stability"]["reversed"],
            lambda r: f"- {r['title']} ({r['id']}): {r['changes']} changes in the last "
                      f"{MONTHS} month-ends, {r['reversals']} reversed; now {r['status']}")
    section("Possible duplicates", q["overlap"],
            lambda r: f"- {r['a_title']} ({r['a']}) and {r['b_title']} ({r['b']}): share "
                      f"{', '.join(r['shared_keywords'])}; {r['companies_in_both']} of "
                      f"{r['companies_in_either']} companies in both"
                      + (f"; similarity {r['similarity']}" if r["similarity"] is not None
                         else ""),
            "Shared keywords do not prove two themes are one; they are the pairs to read.")
    section("Found almost only in filings", q["evidence_mix"],
            lambda r: f"- {r['title']} ({r['id']}): {r['filing_share']:.0%} filing text; "
                      f"{r['companies']} companies, {r['sectors']} sectors; present "
                      f"{r['months_present_of_12']} of the last 12 months",
            "Filing-only themes are where standard legal wording gathers. Some are real "
            "subjects; a theme that is broad, constant and never spoken about on a call "
            "is the pattern to check.")
    section("Latest month not observed", q["currency"],
            lambda r: f"- {r['title']} ({r['id']}): {r['months_unobserved']} months without "
                      f"enough documents; status {r['status']} carried from "
                      f"{str(r['last_observed'])[:10]}")
    section("Still under keywords", q["names"]["list"],
            lambda r: f"- {r['name']} ({r['id']}): {r['why']}")
    if src and (src["no_documents"] or src["no_transcript"] or src["no_filing_or_site"]):
        out += ["", "## Companies missing a source in the current window", ""]
        for k, what in (("no_documents", "No documents at all"),
                        ("no_transcript", "No earnings-call transcript"),
                        ("no_filing_or_site", "Transcript only, no filing")):
            if src[k]:
                out.append(f"- {what}: {', '.join(src[k])}")
    if run and run["failed_optional_steps"]:
        out += ["", "## Last run: optional steps that failed", ""]
        out += [f"- {k}: {v}" for k, v in run["failed_optional_steps"].items()]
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
STATE_FILES = ("quality.md", "quality.json", "late_documents.md", "coverage_report.json")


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
