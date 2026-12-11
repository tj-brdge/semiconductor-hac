"""The status-change ledger and its shadow rule (monitor/flips.py): read-only, judged
by whether a status lasted, never by returns."""
import copy

from themegraph.monitor.flips import ledger, markdown, raw_series, shadow_series

S = [f"2026-{m:02d}-28 23:59:59+00:00" for m in range(1, 13)]


def _h(i, frm, to, ratio=None):
    return {"t": S[i], "from": frm, "to": to, **({"basis": {"ratio": ratio}} if ratio else {})}


def _reg():
    spike = {  # one unusual month: strengthening for one month-end, then back
        "id": "t1", "name": "spike", "published": True, "published_snapshot": S[0],
        "status_history": [_h(0, "new", "stable"), _h(4, "stable", "strengthening", 1.31),
                           _h(5, "strengthening", "stable", 1.1)],
        "measures": [{"t": S[4], "present": True, "evidence_roles": {"filing": 0.97}},
                     {"t": S[5], "present": False, "share": 0.0}]}
    lasting = {  # a change that holds, then a later one still holding at the end
        "id": "t2", "name": "lasting", "published": True, "published_snapshot": S[0],
        "status_history": [_h(0, "new", "stable"), _h(3, "stable", "cooling", 0.7),
                           _h(11, "cooling", "stable", 0.9)],
        "measures": [{"t": S[3], "present": True, "evidence_roles": {"filing": 0.2}}]}
    quiet = {  # lifecycle steps are not discussion changes
        "id": "t3", "name": "quiet", "published": True, "published_snapshot": S[0],
        "status_history": [_h(0, "new", "stable"), _h(6, "stable", "inactive"),
                           _h(8, "inactive", "stable")], "measures": []}
    hidden = {"id": "t4", "name": "hidden", "published": False,
              "status_history": [_h(2, "stable", "cooling")], "measures": []}
    return {"snapshots": S, "go_live": S[10],
            "themes": {t["id"]: t for t in (spike, lasting, quiet, hidden)}}


def test_the_status_at_each_month_end_is_rebuilt_from_the_history():
    raw = raw_series(_reg()["themes"]["t1"], S)
    assert [s for _, s in raw] == ["stable"] * 4 + ["strengthening"] + ["stable"] * 7
    # the shadow rule never shows the one-month change
    assert {s for _, s in shadow_series(raw)} == {"stable"}
    # a lasting change is shown one month-end after the published rule shows it
    sh = shadow_series(raw_series(_reg()["themes"]["t2"], S))
    assert [s for _, s in sh] == ["stable"] * 4 + ["cooling"] * 8
    # going inactive and coming back pass straight through
    sh3 = shadow_series(raw_series(_reg()["themes"]["t3"], S))
    assert [s for _, s in sh3][6:9] == ["inactive", "inactive", "stable"]


def test_each_change_is_recorded_with_whether_it_lasted():
    rep = ledger(_reg())
    rows = {(r["id"], r["t"]): r for r in rep["changes"]}
    assert len(rows) == 4                       # unpublished and lifecycle steps are left out
    up = rows[("t1", S[4])]
    assert (up["months_held"], up["reversed"], up["shadow"], up["filing_heavy"],
            up["ratio"]) == (1, True, "never shown", True, 1.31)
    back = rows[("t1", S[5])]
    assert back["still_holding"] and back["shadow"] == "shown a month late"
    cool = rows[("t2", S[3])]
    assert (cool["months_held"], cool["reversed"], cool["shadow"], cool["record"]) == \
        (8, False, "shown a month late", "simulated")       # back after 8 months: no reversal
    last = rows[("t2", S[11])]
    assert (last["record"], last["shadow"], last["months_held"]) == ("live", "undecided", 1)
    assert rep["all"] == {"changes": 4, "reversed": 1, "held_one_month_end": 1,
                          "held_longer": 2, "undecided": 1, "still_holding": 2,
                          "median_months_held": 4.5}       # of 1 and 8
    assert rep["live"]["changes"] == 1 and rep["filing_heavy"]["changes"] == 1
    assert rep["shadow_changes"] == 1           # only t2's lasting move to cooling
    assert rep["by_month_of_year"][5] == {"filing_heavy": 1, "other": 0, "theme_not_found": 0}


def test_a_mix_from_an_earlier_month_is_never_called_the_mix_at_the_change():
    rep = ledger(_reg())
    rows = {(r["id"], r["t"]): r for r in rep["changes"]}
    back = rows[("t1", S[5])]                   # not found that month: no passages to read
    assert back["found_at_change"] is False
    assert back["filing_share"] is None and back["filing_heavy"] is None
    assert (back["filing_share_last_found"], back["filing_share_from"],
            back["filing_share_age_month_ends"]) == (0.97, S[4], 1)
    assert back["filing_group"] == "heavy_when_last_found"
    up = rows[("t1", S[4])]                     # found: its own month, age zero
    assert (up["filing_share"], up["filing_share_from"], up["filing_share_age_month_ends"],
            up["filing_group"]) == (0.97, S[4], 0, "heavy_at_change")
    late = rows[("t2", S[11])]                  # last found eight month-ends earlier
    assert (late["filing_share"], late["filing_share_last_found"],
            late["filing_share_age_month_ends"], late["filing_group"]) == \
        (None, 0.2, 8, "not_heavy_when_last_found")
    g = rep["by_filing_group"]
    assert {k: v["changes"] for k, v in g.items()} == {
        "heavy_at_change": 1, "not_heavy_at_change": 1, "heavy_when_last_found": 1,
        "not_heavy_when_last_found": 1, "unknown": 0}
    assert g["not_heavy_when_last_found"]["max_age_month_ends"] == 8
    # the headline filing-heavy counts hold only changes with a mix at the change
    assert rep["filing_heavy"]["changes"] == 1 and rep["not_filing_heavy"]["changes"] == 1
    assert rep["by_month_of_year"][6] == {"filing_heavy": 0, "other": 0,
                                          "theme_not_found": 1}
    # a mix recorded after the change is never read back into it
    early = _reg()
    early["themes"]["t2"]["measures"] = [
        {"t": S[9], "present": True, "evidence_roles": {"filing": 1.0}}]
    row = next(r for r in ledger(early)["changes"] if (r["id"], r["t"]) == ("t2", S[3]))
    assert (row["filing_share"], row["filing_share_last_found"], row["filing_group"]) == \
        (None, None, "unknown")
    # a month where the theme was absent is not a source, whatever it carries
    absent = _reg()
    absent["themes"]["t1"]["measures"][1]["evidence_roles"] = {"filing": 0.1}
    row = next(r for r in ledger(absent)["changes"] if (r["id"], r["t"]) == ("t1", S[5]))
    assert row["filing_share"] is None and row["filing_share_last_found"] == 0.97
    text = markdown(rep).replace("\n", " ")
    assert "Theme not found; filing-heavy when last found" in text
    assert "A later month is never used" in text


def test_the_report_changes_nothing_and_says_what_it_is():
    reg = _reg()
    before = copy.deepcopy(reg)
    text = markdown(ledger(reg))
    assert reg == before
    assert "It is not in use." in text and "never by basket returns" in text
    assert "Almost all of this record is simulated" in text
    assert "The published rule made 4 changes; the shadow rule would have made 1." in text
    assert "| 2026-05-28 | spike (`t1`) | stable → strengthening | 1.31 | simulated | 1 | " \
           "back to stable | never shown |" in text


def test_the_median_is_the_middle_and_the_go_live_day_counts_as_live():
    reg = _reg()
    # go-live is written with a "T" and month-ends with a space: same moment, live
    reg["go_live"] = S[11].replace(" ", "T")
    rep = ledger(reg)
    by = {(r["id"], r["t"]): r for r in rep["changes"]}
    assert by[("t2", S[11])]["record"] == "live"
    assert by[("t2", S[3])]["record"] == "simulated"
    # completed changes held 1 and 8 month-ends: the median is 4.5, not the larger one
    held = sorted(r["months_held"] for r in rep["changes"] if not r["still_holding"])
    assert len(held) % 2 == 0 and rep["all"]["median_months_held"] == sum(
        held[len(held) // 2 - 1:len(held) // 2 + 1]) / 2


def test_an_empty_state_is_reported_as_empty():
    text = markdown(ledger({"snapshots": [], "themes": {}}))
    assert "No month-end has been processed" in text and "None" not in text
