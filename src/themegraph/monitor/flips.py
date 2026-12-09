"""Do status changes last? A ledger of every change, and a shadow rule (docs/OPERATIONS.md)

The published status compares the last three month-ends with the three before and
changes as soon as the comparison crosses a line, so one unusual month can move it
when it arrives and again when it leaves. This report keeps every change on record
and replays an alternative beside it, without publishing the alternative:

    shadow rule: a change is shown only once the same new status has been computed
    at two month-ends running.

For each change of the published status it records whether it lasted, and what the
shadow rule would have done: shown it a month late, or never shown it. Read-only:
it is computed from the registry's status history each time, stores nothing in the
registry and changes no status. A change is judged by whether the discussion
status lasted, never by what the basket returned afterwards.
"""
from __future__ import annotations

import json
from pathlib import Path

DISCUSSION = ("stable", "strengthening", "cooling")
BACK_WITHIN = 3        # a reversal: back to the earlier status within 3 month-ends
FILING_SHARE = 0.9     # "filing-heavy" at the change, as in the review queue
CONFIRM = 2            # the shadow rule: the same status at this many month-ends running


def _title(th: dict) -> str:
    return (th.get("label") or {}).get("title") or th.get("name") or th["id"]


def raw_series(th: dict, snaps: list[str]) -> list[tuple[str, str]]:
    """The status the published rule gave at each month-end since the theme's first
    recorded change, rebuilt from its status history."""
    hist = sorted(th.get("status_history", []), key=lambda h: h["t"])
    if not hist:
        return []
    change = {h["t"]: h["to"] for h in hist}
    cur, out = hist[0]["from"], []
    for s in snaps:
        if s < hist[0]["t"]:
            continue
        cur = change.get(s, cur)
        out.append((s, cur))
    return out


def shadow_series(raw: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The shadow rule over a raw series. Only moves between the three discussion
    statuses wait for confirmation; leaving "new", going inactive, returning from
    inactive and merging are lifecycle steps and pass through at once."""
    out, cur = [], None
    for i, (t, s) in enumerate(raw):
        if cur is None or s not in DISCUSSION or cur not in DISCUSSION:
            cur = s
        elif s != cur and i + 1 >= CONFIRM and all(
                raw[i - k][1] == s for k in range(CONFIRM)):
            cur = s
        out.append((t, cur))
    return out


def ledger(reg: dict) -> dict:
    snaps = reg.get("snapshots", [])
    pos = {s: i for i, s in enumerate(snaps)}
    go_live = reg.get("go_live")
    rows, shadow_changes = [], 0
    for th in reg.get("themes", {}).values():
        if not th.get("published"):
            continue
        raw = raw_series(th, snaps)
        since = th.get("published_snapshot") or ""
        sh = shadow_series(raw)
        shadow_changes += sum(1 for a, b in zip(sh, sh[1:], strict=False)
                              if a[1] != b[1] and a[1] in DISCUSSION and b[1] in DISCUSSION
                              and b[0] >= since)
        measures = {m["t"]: m for m in th.get("measures", [])}
        runs = []                                  # (start index in raw, status)
        for i, (_, s) in enumerate(raw):
            if not runs or runs[-1][1] != s:
                runs.append((i, s))
        for k in range(1, len(runs)):
            i, to = runs[k]
            frm = runs[k - 1][1]
            t = raw[i][0]
            if frm not in DISCUSSION or to not in DISCUSSION or t < since:
                continue
            ended = k + 1 < len(runs)
            months = (runs[k + 1][0] if ended else len(raw)) - i
            nxt = runs[k + 1][1] if ended else None
            # A status can change at a month-end where the theme was not found at all
            # (its share is then zero, which is what pulls the comparison down). There
            # is no evidence mix for such a month, so the mix is taken from the last
            # month-end at or before the change where the theme was found.
            found = bool(measures.get(t, {}).get("present"))
            last = next((m for m in sorted(measures.values(), key=lambda m: m["t"],
                                           reverse=True)
                         if m["t"] <= t and m.get("evidence_roles")), {})
            f = (last.get("evidence_roles") or {}).get("filing")
            basis = next((h.get("basis") for h in th.get("status_history", [])
                          if h["t"] == t), None) or {}
            rows.append({
                "id": th["id"], "title": _title(th), "t": t, "from": frm, "to": to,
                "ratio": basis.get("ratio"),
                "record": "live" if go_live and t >= go_live else "simulated",
                "months_held": months, "still_holding": not ended,
                "next": nxt,
                "reversed": bool(ended and nxt == frm and months <= BACK_WITHIN),
                # Under the shadow rule: a change that held one month-end was never
                # shown; one that held longer was shown a month late; the latest
                # month-end's changes are not yet decided either way.
                "shadow": ("undecided" if not ended and months < CONFIRM else
                           "never shown" if months < CONFIRM else "shown a month late"),
                "found_at_change": found,
                "filing_share": f, "filing_share_from": last.get("t"),
                "filing_heavy": None if f is None else f >= FILING_SHARE,
                "month_of_year": int(t[5:7])})
    rows.sort(key=lambda r: (r["t"], r["id"]))

    def summarise(sel: list[dict]) -> dict:
        done = [r for r in sel if not r["still_holding"]]
        held = sorted(r["months_held"] for r in done)
        return {"changes": len(sel), "reversed": sum(r["reversed"] for r in sel),
                "held_one_month_end": sum(r["shadow"] == "never shown" for r in sel),
                "held_longer": sum(r["shadow"] == "shown a month late" for r in sel),
                "undecided": sum(r["shadow"] == "undecided" for r in sel),
                "still_holding": len(sel) - len(done),
                "median_months_held": held[len(held) // 2] if held else None}

    by_month = {m: {"filing_heavy": 0, "other": 0} for m in range(1, 13)}
    for r in rows:
        if r["filing_heavy"] is not None:
            by_month[r["month_of_year"]]["filing_heavy" if r["filing_heavy"] else "other"] += 1
    return {
        "through": snaps[-1] if snaps else None, "month_ends": len(snaps), "go_live": go_live,
        "rule": {"confirm_month_ends": CONFIRM, "reversal_within": BACK_WITHIN,
                 "filing_heavy_at": FILING_SHARE},
        "all": summarise(rows), "shadow_changes": shadow_changes,
        "live": summarise([r for r in rows if r["record"] == "live"]),
        "simulated": summarise([r for r in rows if r["record"] == "simulated"]),
        "filing_heavy": summarise([r for r in rows if r["filing_heavy"]]),
        "not_filing_heavy": summarise([r for r in rows if r["filing_heavy"] is False]),
        "found_at_change": summarise([r for r in rows if r["found_at_change"]]),
        "not_found_at_change": summarise([r for r in rows if not r["found_at_change"]]),
        "by_month_of_year": by_month,
        "last_12": [r for r in rows if r["t"] in pos and pos[r["t"]] >= len(snaps) - 12],
        "changes": rows}


def _of(n: int, d: int) -> str:
    return f"{n} of {d}" + (f" ({n / d:.0%})" if d else "")


def markdown(rep: dict) -> str:
    a = rep["all"]
    out = ["# Status changes: do they last?", "",
           f"Published themes, {rep['month_ends']} month-ends through "
           f"{str(rep['through'])[:10]}. Changes between stable, strengthening and cooling "
           "since each theme was published. Read-only: nothing here changes a status.", "",
           "The published rule changes a status as soon as the three-month comparison "
           "crosses a line. The **shadow rule** replayed beside it shows a change only once "
           f"the same new status has been computed at {rep['rule']['confirm_month_ends']} "
           "month-ends running. It is not in use. A change is judged here by whether the "
           "status lasted, never by basket returns.", "",
           f"A reversal is a change followed within {rep['rule']['reversal_within']} "
           "month-ends by a change back. Almost all of this record is simulated: it was "
           f"rebuilt after the fact, and the live record began on {str(rep['go_live'])[:10]}.",
           "", "## What the shadow rule would have done", "",
           "| Record | Changes | Reversed | Held one month-end only: never shown | "
           "Held longer: shown a month late | Not yet decided | Median months held |",
           "|---|---|---|---|---|---|---|"]
    for name, key in (("All", "all"), ("Simulated", "simulated"), ("Live", "live"),
                      ("Filing-heavy at the change", "filing_heavy"),
                      ("Not filing-heavy", "not_filing_heavy"),
                      ("Theme found at the change", "found_at_change"),
                      ("Theme not found at the change", "not_found_at_change")):
        s = rep[key]
        out.append(f"| {name} | {s['changes']} | {_of(s['reversed'], s['changes'])} | "
                   f"{_of(s['held_one_month_end'], s['changes'])} | "
                   f"{_of(s['held_longer'], s['changes'])} | {s['undecided']} | "
                   f"{s['median_months_held'] if s['median_months_held'] is not None else 'n/a'}"
                   " |")
    out += ["", f"The published rule made {a['changes']} changes; the shadow rule would have "
            f"made {rep['shadow_changes']}. The trade is in the two middle columns: every "
            "change in the first held for one month-end and would not have been shown, and "
            "every change in the second lasted and would have reached a reader one month "
            "later. A one-month change is not proved to be noise by being short. Filing "
            "share is unknown for "
            f"{a['changes'] - rep['filing_heavy']['changes'] - rep['not_filing_heavy']['changes']}"
            " changes made in a month the theme was not found.",
            "", "## Changes by calendar month", "",
            "If filing-heavy themes change status with the filing calendar and not with what "
            "companies say, their changes will bunch in the months after annual and quarterly "
            "filings while the others spread out.", "",
            "| Month | Filing-heavy | Other |", "|---|---|---|"]
    names = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    out += [f"| {names[m - 1]} | {v['filing_heavy']} | {v['other']} |"
            for m, v in rep["by_month_of_year"].items()]
    out += ["", "## The last 12 month-ends, change by change", "",
            "| Month-end | Theme | Change | Ratio | Record | Held | Then | Shadow rule |",
            "|---|---|---|---|---|---|---|---|"]
    for r in rep["last_12"]:
        held = f"{r['months_held']} so far" if r["still_holding"] else str(r["months_held"])
        then = "holding" if r["still_holding"] else (
            f"back to {r['next']}" if r["reversed"] else f"to {r['next']}")
        out.append(f"| {r['t'][:10]} | {r['title']} (`{r['id']}`) | {r['from']} → {r['to']} | "
                   f"{r['ratio'] if r['ratio'] is not None else 'n/a'} | {r['record']} | "
                   f"{held} | {then} | {r['shadow']} |")
    return "\n".join(out) + "\n"


def write(state: Path, reg: dict) -> str:
    rep = ledger(reg)
    text = markdown(rep)
    state.mkdir(parents=True, exist_ok=True)
    (state / "status_flips.json").write_text(json.dumps(rep, indent=1, default=str))
    (state / "status_flips.md").write_text(text)
    return text
