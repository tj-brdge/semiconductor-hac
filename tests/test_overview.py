"""Status points (where discussion strengthens or weakens) and the longer theme
overview, both built only from what the registry recorded."""

from themegraph.monitor.export import status_points, theme_overview, together_sentence


def _hist(*moves):
    return {"status_history": [{"t": f"2021-{i + 1:02d}-28T00:00:00", "from": a, "to": b,
                                "basis": {"ratio": r} if r else {}}
                               for i, (a, b, r) in enumerate(moves)]}


def test_status_points_mark_each_strengthening_and_weakening():
    pts = status_points(_hist(("new", "stable", None), ("stable", "strengthening", 1.4),
                              ("strengthening", "stable", 1.1), ("stable", "cooling", 0.7),
                              ("cooling", "inactive", None), ("inactive", "stable", None)))
    assert [(p["kind"], p["label"]) for p in pts] == [
        ("up", "Strengthening"), ("down", "Growth levelled off"), ("down", "Cooling"),
        ("down", "Went quiet"), ("up", "Recovered")]  # new -> stable is not a change of pace
    assert pts[0]["ratio"] == 1.4 and pts[3]["ratio"] is None


def _doc(**kw):
    m = {"t": "2021-06-30", "present": True, "n_issuers": 3, "issuers": ["A", "B", "C"],
         "sectors": ["Software"], "passages_by_issuer": {"A": 6, "B": 3, "C": 1},
         "share": 0.02, "growth_3m": 1.3, "persistence_12": 9, "new_issuers_3m": ["C"],
         "recently_added": [], "evidence_roles": {"management_remarks": 0.5,
                                                  "management_answer": 0.1, "filing": 0.1,
                                                  "analyst_question": 0.3}}
    doc = {"keywords": ["agents", "copilots", "models"], "label": {"source": "keywords"},
           "measures": [m], "first_seen": "2020-01-31", "published_snapshot": "2020-06-30",
           "route": "established", "status": "strengthening",
           **_hist(("stable", "strengthening", 1.3)),
           "performance": {"status": "ok", "constituents": [{}, {}, {}],
                           "returns": {"full_period": {"theme": 0.12, "SPY": 0.05,
                                                       "start": "2020-07-01",
                                                       "end": "2021-06-30",
                                                       "basis": "mixed"}}},
           "benchmarks": ["SPY"],
           "trading_together": {"now": {"informative": True, "percentile": 0.97,
                                         "verdict": "together", "random_baskets": 1000,
                                         "below": 970, "ties": 0, "above": 30,
                                         "same_segment_share": 1.0,
                                         "segment_matched": True}}}
    doc.update(kw)
    return doc


def test_overview_states_what_was_recorded_and_keeps_prices_separate():
    ov = {p["heading"]: p["text"] for p in theme_overview(_doc())}
    assert list(ov) == ["What it is", "Who discusses it", "How it has developed",
                        "Where the evidence comes from", "How its stocks have done"]
    assert "No written description yet" in ov["What it is"]
    assert "A (60%), B (30%) and C (10%)" in ov["Who discusses it"]
    assert "New in the last three months: C" in ov["Who discusses it"]
    assert "strengthening (Jan 2021)" in ov["How it has developed"]
    assert "1.30×" in ov["How it has developed"]
    assert "investors are asking about it" in ov["Where the evidence comes from"]
    s = ov["How its stocks have done"]
    assert "+12.0%" in s and "+5.0%" in s and "simulated, then observed" in s
    assert "more than 970 of 1,000 random baskets with the same size and segment mix" in s
    assert "trading together" in s
    assert "Prices only" in s
    for k in ("What it is", "Who discusses it", "How it has developed",
              "Where the evidence comes from"):
        assert "returned" not in ov[k] and "SPY" not in ov[k]  # prices stay in their section


def test_overview_without_prices_or_history_says_less_not_more():
    ov = theme_overview(_doc(performance={"status": "awaiting_entry"}, status_history=[],
                             trading_together=None))
    heads = [p["heading"] for p in ov]
    assert "How its stocks have done" not in heads
    assert "Changes in discussion" not in ov[2]["text"]


def test_together_wording_claims_only_what_the_counts_show():
    tt = {"informative": True, "percentile": 0.996, "verdict": "together",
          "random_baskets": 1000, "below": 993, "ties": 6, "above": 1,
          "same_segment_share": 0.62, "segment_matched": False}
    s = together_sentence(tt)
    # Before: a percentile >= 0.995 was written as "more than all 1000".
    assert "all" not in s.split(":")[0]
    assert "more than 993 of 1,000" in s and "equal to 6" in s
    assert "same segments where possible (62% of places)" in s
    assert "segment mix" not in s
    gone = together_sentence({"informative": False, "percentile": None, "verdict": None,
                              "note": "nothing beyond the market to compare"})
    assert "cannot be judged" in gone and "trading together" not in gone.replace(
        "trade together", "")
    ov = {p["heading"]: p["text"] for p in theme_overview(_doc(trading_together={"now": {
        "informative": False, "percentile": None, "verdict": None, "note": "x"}}))}
    assert "they are" not in ov["How its stocks have done"]


def test_card_quote_is_extracted_from_a_company_statement():
    from themegraph.monitor.export import representative_quote
    long = ("We are seeing lead times extend as customers pull in orders. " * 6).strip()
    doc = {"evidence": {"latest": [
        {"role": "analyst_question", "symbol": "X", "date": "2021-06-01",
         "text": "Can you talk about lead times?"},
        {"role": "management_answer", "symbol": "A", "date": "2021-06-02", "text": long}]}}
    q = representative_quote(doc)
    assert q["symbol"] == "A" and q["role"] == "management_answer"  # not the analyst
    assert len(q["text"]) <= 220 and q["text"].endswith(".") and q["text"] in long
    only = {"evidence": {"latest": [{"role": "analyst_question", "symbol": "X",
                                      "date": "2021-06-01", "text": "Lead times?"}]}}
    assert representative_quote(only)["role"] == "analyst_question"  # labelled as such
    assert representative_quote({"evidence": {"latest": []}}) is None


def test_company_index_lists_basket_and_discussion_membership():
    from themegraph.monitor.export import company_index
    docs = [{"id": "th-1", "status": "stable",
             "measures": [{"present": True, "issuers": ["A", "B", "C"],
                           "passages_by_issuer": {"A": 6, "B": 3, "C": 1}}],
             "performance": {"constituents": [{"symbol": "A", "weight_now": 0.6},
                                              {"symbol": "B", "weight_now": 0.4}]}},
            {"id": "th-2", "status": "inactive",
             "measures": [{"present": True, "issuers": ["A"], "passages_by_issuer": {"A": 1}}],
             "performance": {"constituents": [{"symbol": "A", "weight_now": 1.0}]}}]
    rows = {r["symbol"]: r for r in company_index(docs, {"A": "S1", "B": "S1", "C": "S2",
                                                          "D": "S2"})}
    assert rows["A"]["themes"] == [{"id": "th-1", "in_basket": True, "share_of_theme": 0.6,
                                    "weight_now": 0.6}]  # the inactive theme is left out
    assert rows["C"]["themes"][0]["in_basket"] is False   # discusses it, not held
    assert rows["D"]["themes"] == [] and rows["D"]["sector"] == "S2"


def test_a_theme_not_found_this_month_is_described_as_of_the_month_it_was_last_found():
    d = _doc()
    d["measures"] = d["measures"] + [{"t": "2021-07-31", "present": False, "observed": True,
                                      "share": 0.0, "persistence_12": 8}]
    ov = {p["heading"]: p["text"] for p in theme_overview(d)}
    who = ov["Who discusses it"]
    assert who.startswith("When it was last found (Jun 2021), 3 companies discussed it")
    assert "New in the three months to Jun 2021: C." in who and "discuss it, in" not in who
    # months found out of twelve is counted as of the latest month, not the last found one
    assert "discussed in 8 of the last 12 months" in ov["How it has developed"]
    assert "when last seen (Jun 2021)" in ov["How it has developed"]
