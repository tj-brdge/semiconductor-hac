"""The late-documents report (monitor/late.py): read-only, counts each document once,
and shows where a company's passage count rose after its late documents arrived."""
import pandas as pd

from themegraph.monitor.late import late_report, markdown

S = ["2026-08-31 23:59:59+00:00", "2026-09-30 23:59:59+00:00", "2026-10-31 23:59:59+00:00",
     "2026-11-30 23:59:59+00:00"]


def _docs():
    rows = [  # on time: downloaded before every month-end was processed
        ("AAA", "a1", "2026-08-10", "2026-08-12", 1000),
        ("BBB", "b1", "2026-09-10", "2026-09-12", 1000),
        ("QRVO", "q0", "2026-08-05", "2026-08-06", 500),
        # late: public in August, downloaded in November, after Aug-Oct were processed
        ("QRVO", "q1", "2026-08-20", "2026-11-25", 1500)]
    return pd.DataFrame([{"symbol": s, "doc_id": i, "doc_type": "10-Q", "available_at": a,
                          "first_seen_at": f, "text": "w " * n} for s, i, a, f, n in rows])


def _reg():
    meta = {s: {"processed_at": f"{pd.Timestamp(s).date() + pd.Timedelta(days=6)}T00:00:00+00:00"}
            for s in S}
    def row(t, n_q, total, share):
        return {"t": t, "present": True, "n_passages": total, "share": share,
                "passages_by_issuer": {"QRVO": n_q, "AAA": total - n_q}, "growth_3m": 1.4}
    theme = {"id": "tech-1", "name": "rf, filters and handsets", "published": True,
             "measures": [row(S[2], 2, 20, 0.02), row(S[3], 9, 27, 0.027)],
             "status_history": [{"t": S[3], "from": "stable", "to": "strengthening"}]}
    quiet = {"id": "tech-2", "name": "other", "published": True, "status_history": [],
             "measures": [row(S[2], 3, 20, 0.02), row(S[3], 3, 20, 0.02)]}
    return {"snapshots": S, "snapshot_meta": meta, "themes": {"tech-1": theme, "tech-2": quiet}}


def test_a_document_is_counted_once_and_measured_against_its_window():
    rep = late_report(_docs(), _reg(), 180)
    assert [d["doc_id"] for d in rep["distinct_documents"]] == ["q1"]
    assert rep["distinct_documents"][0]["month_ends_missed"] == 3       # Aug, Sep, Oct
    assert rep["total_month_end_counts"] == 3
    by = {m["t"]: m for m in rep["month_ends"]}
    assert by[S[3]]["late_documents"] == 0                              # downloaded in time
    aug = by[S[0]]
    assert aug["late_documents"] == 1 and aug["window_documents"] == 3
    assert aug["share_of_window_text"] == 0.5                           # 1,500 of 3,000 words
    assert aug["companies"][0] == {"symbol": "QRVO", "documents": 1, "words": 1500,
                                   "share_of_own_text": 0.75}


def test_it_shows_the_themes_where_the_companys_passages_rose():
    rep = late_report(_docs(), _reg(), 180)
    (q,) = rep["themes"]
    assert q["symbol"] == "QRVO" and q["first_month_end_with_them"] == S[3]
    assert q["compared_with"] == S[2]
    (t,) = q["themes"]                                                  # tech-2 did not rise
    assert t["id"] == "tech-1"
    assert (t["company_passages_before"], t["company_passages_after"]) == (2, 9)
    assert t["status_change"] == "stable → strengthening"
    text = markdown(rep, {"QRVO": "Qorvo"})
    assert "1 distinct documents" in text and "Qorvo (QRVO)" in text and "2 → 9" in text


def test_no_download_times_means_nothing_is_claimed():
    rep = late_report(_docs().drop(columns="first_seen_at"), _reg(), 180)
    assert rep["available"] is False and "no download time" in markdown(rep)
    assert late_report(_docs(), {"snapshots": [], "snapshot_meta": {}, "themes": {}}, 180)[
        "distinct_documents"] == []


def test_a_revised_copy_is_not_a_missed_document(tmp_path):
    """The provider edits a transcript months later: its new text is first seen at
    the edit, but the earlier text was held, and used, all along."""
    from themegraph.data.store import Store
    from themegraph.monitor.late import earlier_versions
    store = Store(tmp_path)
    base = {"symbol": "QRVO", "doc_type": "transcript", "period": "2026Q2",
            "published_at": pd.Timestamp("2026-08-20", tz="UTC"),
            "first_seen_at": pd.Timestamp("2026-08-21", tz="UTC"),
            "available_at": pd.Timestamp("2026-08-22", tz="UTC")}
    store.write("documents_transcripts", pd.DataFrame([
        {**base, "doc_id": "q1", "text": "w " * 1400}]), "20260821T000000Z")
    store.write("documents_transcripts", pd.DataFrame([
        {**base, "doc_id": "q1", "text": "w " * 1500},                 # the revision
        {**base, "doc_id": "new", "text": "w " * 700}]), "20261125T000000Z")
    hist = earlier_versions(store, {"q1", "new"})
    assert [v["words"] for v in hist["q1"]] == [1400, 1500] and len(hist["new"]) == 1

    docs = pd.concat([_docs(), pd.DataFrame([{
        "symbol": "QRVO", "doc_id": "new", "doc_type": "8-K", "available_at": "2026-08-20",
        "first_seen_at": "2026-11-25", "text": "w " * 700}])], ignore_index=True)
    rep = late_report(docs, _reg(), 180, history=hist)
    kinds = {d["doc_id"]: d["kind"] for d in rep["distinct_documents"]}
    assert kinds == {"q1": "revised", "new": "new"}
    q1 = next(d for d in rep["distinct_documents"] if d["doc_id"] == "q1")
    assert q1["earlier_version"] == {"first_downloaded": "2026-08-21", "words": 1400,
                                     "versions": 1}
    aug = next(m for m in rep["month_ends"] if m["t"] == S[0])
    assert aug["late_documents"] == 2 and aug["new_documents"] == 1
    text = markdown(rep)
    assert "1 were truly absent; 1 are revised copies" in text
    assert ("Revised copy: first held 2026-08-21 (1,400 words in the copy before this one, "
            "+100 now)") in text


def test_the_report_describes_and_does_not_attribute():
    text = markdown(late_report(_docs(), _reg(), 180))
    assert "append-only" in text and "are not rewritten" in text
    assert "does not say that a late document caused any later change" in text
    assert "This section describes; it does not attribute." in text
    assert "is not shown to be caused by the late documents" in text
    assert "Where they show up" not in text


def test_the_refresh_counts_each_late_document_once_as_well_as_per_month_end():
    from types import SimpleNamespace

    from themegraph.monitor.refresh import late_documents
    out = late_documents(SimpleNamespace(data=_reg()), _docs())
    assert out["total"] == 3 and out["distinct"] == 1      # q1, late for three month-ends
