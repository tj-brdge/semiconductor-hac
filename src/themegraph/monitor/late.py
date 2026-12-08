"""How much do late-downloaded documents matter? (docs/OPERATIONS.md)

A document is *late for a month-end* when it was public in that month-end's window
but was first downloaded after the month-end had been processed. Processed
month-ends are never rebuilt, so those months were measured without it. This
report says how much text that is and where it shows up. Read-only: it changes
nothing, downloads nothing and calls no model.

Three views, from the stored documents and the registry alone:

1. the distinct late documents (a document is late for several month-ends in a row,
   so counting month by month overstates them);
2. for each month-end, the late text as a share of that month's window and of each
   company's own text in it (words stand in for passages: passages are cut to a
   fixed number of words);
3. for each company, the themes where its passage count rose at the first month-end
   processed after its late documents arrived. That rise is partly an artefact of
   download timing, not of what was said.
"""
from __future__ import annotations

import pandas as pd


def _ts(v) -> pd.Timestamp:
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def late_report(docs: pd.DataFrame, reg: dict, window_days: int, last: int = 12) -> dict:
    """`docs`: the stored documents (needs `first_seen_at`). `reg`: the registry's
    data (snapshots, snapshot_meta, themes)."""
    if docs is None or not len(docs) or "first_seen_at" not in docs:
        return {"available": False,
                "note": "the stored documents carry no download time, so nothing can be said"}
    d = docs.copy()
    d["avail"] = pd.to_datetime(d["available_at"], utc=True)
    d["seen"] = pd.to_datetime(d["first_seen_at"], utc=True)
    d["words"] = d["text"].fillna("").str.split().str.len() if "text" in d else 0
    meta = reg.get("snapshot_meta", {})
    snaps = [s for s in reg.get("snapshots", []) if meta.get(s, {}).get("processed_at")][-last:]
    win = pd.Timedelta(days=window_days)
    months, late_ids = [], {}
    for s in snaps:
        t, done = _ts(s), _ts(meta[s]["processed_at"])
        inwin = d[(d["avail"] <= t) & (d["avail"] > t - win)]
        late = inwin[inwin["seen"] > done]
        for r in late.itertuples():
            late_ids.setdefault(r.doc_id, []).append(s)
        by = []
        for sym, g in late.groupby("symbol"):
            own = inwin[inwin["symbol"] == sym]
            by.append({"symbol": sym, "documents": int(len(g)), "words": int(g["words"].sum()),
                       "share_of_own_text": _share(g["words"].sum(), own["words"].sum())})
        months.append({"t": s, "processed_at": str(done), "window_documents": int(len(inwin)),
                       "late_documents": int(len(late)), "late_words": int(late["words"].sum()),
                       "share_of_window_documents": _share(len(late), len(inwin)),
                       "share_of_window_text": _share(late["words"].sum(), inwin["words"].sum()),
                       "companies": sorted(by, key=lambda x: -x["words"])})
    distinct = d[d["doc_id"].isin(late_ids)].drop_duplicates("doc_id")
    documents = [{"doc_id": r.doc_id, "symbol": r.symbol, "doc_type": getattr(r, "doc_type", ""),
                  "available": str(r.avail.date()), "first_downloaded": str(r.seen.date()),
                  "words": int(r.words), "month_ends_missed": len(late_ids[r.doc_id])}
                 for r in distinct.sort_values(["symbol", "avail"]).itertuples()]
    return {"available": True, "window_days": window_days, "month_ends": months,
            "distinct_documents": documents,
            "total_month_end_counts": int(sum(m["late_documents"] for m in months)),
            "themes": _theme_effects(distinct, reg, snaps)}


def _share(a, b) -> float | None:
    return round(float(a) / float(b), 4) if b else None


def _theme_effects(distinct: pd.DataFrame, reg: dict, snaps: list[str]) -> list[dict]:
    """For each company with late documents: at the first month-end processed after
    they arrived, the themes where its passage count rose on the month before."""
    meta, out = reg.get("snapshot_meta", {}), []
    if not len(distinct):
        return out
    all_snaps = reg.get("snapshots", [])
    for sym, g in distinct.groupby("symbol"):
        arrived = g["seen"].min()
        after = next((s for s in all_snaps if meta.get(s, {}).get("processed_at")
                      and _ts(meta[s]["processed_at"]) >= arrived), None)
        if after is None:
            out.append({"symbol": sym, "first_month_end_with_them": None, "themes": []})
            continue
        i = all_snaps.index(after)
        before = all_snaps[i - 1] if i else None
        rows = []
        for th in reg.get("themes", {}).values():
            m = {r["t"]: r for r in th.get("measures", [])}
            now, was = m.get(after), m.get(before) if before else None
            n1 = (now or {}).get("passages_by_issuer", {}).get(sym, 0) if now and now.get(
                "present") else 0
            n0 = (was or {}).get("passages_by_issuer", {}).get(sym, 0) if was and was.get(
                "present") else 0
            if n1 <= n0:
                continue
            changed = [h for h in th.get("status_history", []) if h.get("t") == after]
            rows.append({"id": th["id"], "title": (th.get("label") or {}).get("title")
                         or th.get("name"), "published": bool(th.get("published")),
                         "company_passages_before": int(n0), "company_passages_after": int(n1),
                         "theme_passages_before": (was or {}).get("n_passages"),
                         "theme_passages_after": now.get("n_passages"),
                         "share_before": (was or {}).get("share") if was and was.get(
                             "present") else None,
                         "share_after": now.get("share"), "growth_3m": now.get("growth_3m"),
                         "status_change": f"{changed[0].get('from')} → {changed[0].get('to')}"
                         if changed else None})
        out.append({"symbol": sym, "first_month_end_with_them": after, "compared_with": before,
                    "themes": sorted(rows, key=lambda r: r["company_passages_before"]
                                     - r["company_passages_after"])})
    return out


def _pct(x) -> str:
    return "n/a" if x is None else f"{100 * x:.2f}%"


def markdown(rep: dict, names: dict[str, str] | None = None) -> str:
    names = names or {}
    who = lambda s: f"{names[s]} ({s})" if names.get(s) else s  # noqa: E731
    if not rep.get("available"):
        return f"# Late documents\n\n{rep.get('note')}\n"
    docs, months = rep["distinct_documents"], rep["month_ends"]
    out = ["# Late documents: how much they matter", "",
           "A document is late for a month-end when it was public in that month's "
           f"{rep['window_days']}-day window but was first downloaded after the month-end was "
           "processed. Read-only report; nothing was changed.", "",
           f"- **{len(docs)} distinct documents** from {len({d['symbol'] for d in docs})} "
           f"companies. Counted month by month they add up to {rep['total_month_end_counts']}, "
           "because one document is late for every month-end whose window held it.",
           f"- **Largest share of any month's text: "
           f"{_pct(max((m['share_of_window_text'] or 0) for m in months) if months else None)}.**",
           "", "## By month-end", "",
           "| Month-end | Late documents | Documents in window | Share of documents | "
           "Share of text | Companies |", "|---|---|---|---|---|---|"]
    for m in months:
        cos = "; ".join(f"{who(c['symbol'])} {_pct(c['share_of_own_text'])} of its own text"
                        for c in m["companies"][:4]) or "none"
        out.append(f"| {m['t'][:10]} | {m['late_documents']} | {m['window_documents']} | "
                   f"{_pct(m['share_of_window_documents'])} | {_pct(m['share_of_window_text'])} "
                   f"| {cos} |")
    out += ["", "## The documents", "",
            "| Company | Kind | Public on | First downloaded | Words | Month-ends missed |",
            "|---|---|---|---|---|---|"]
    out += [f"| {who(d['symbol'])} | {d['doc_type']} | {d['available']} | "
            f"{d['first_downloaded']} | {d['words']:,} | {d['month_ends_missed']} |" for d in docs]
    out += ["", "## Where they show up", "",
            "For each company: the first month-end processed after its late documents arrived, "
            "and the themes where its passage count rose on the month before. Part of each rise "
            "is download timing, not new discussion. Other documents the company published "
            "that month contribute too, so read these as an upper bound.", ""]
    for c in rep["themes"]:
        if not c["first_month_end_with_them"]:
            out.append(f"- **{who(c['symbol'])}:** no month-end has been processed since they "
                       "arrived; the effect will appear at the next one.")
            continue
        out.append(f"### {who(c['symbol'])} — {c['first_month_end_with_them'][:10]} against "
                   f"{(c['compared_with'] or 'nothing earlier')[:10]}")
        if not c["themes"]:
            out += ["", "Its passage count rose in no theme.", ""]
            continue
        out += ["", "| Theme | Its passages | Theme's passages | Theme's share of text | "
                "Status change that month |", "|---|---|---|---|---|"]
        for r in c["themes"][:12]:
            out.append(f"| {r['title']} (`{r['id']}`{'' if r['published'] else ', unpublished'}) "
                       f"| {r['company_passages_before']} → {r['company_passages_after']} | "
                       f"{r['theme_passages_before'] or 0} → {r['theme_passages_after']} | "
                       f"{_pct(r['share_before'])} → {_pct(r['share_after'])} | "
                       f"{r['status_change'] or 'none'} |")
        out.append("")
    return "\n".join(out) + "\n"
