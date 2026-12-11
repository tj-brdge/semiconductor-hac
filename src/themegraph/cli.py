"""Command line: `themegraph <command>`. Run `themegraph -h` for the list."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from .config import ROOT, load_pipeline, load_universe

DATA = ROOT / "data"
RUNS = ROOT / "runs"


def _store():
    from .data.store import Store
    return Store(DATA / "store")


def _research(a):
    """(pipeline config, universe, profile) for a research command: the profile
    named with --profile, else the one monitor everyone uses (profiles.ACTIVE)."""
    from .monitor.profiles import ACTIVE, load_profile
    prof = load_profile(getattr(a, "profile", None) or ACTIVE)
    return load_pipeline(prof.pipeline), load_universe(prof.universe), prof


def _is_default(prof) -> bool:
    """The semiconductor pilot: the research protocol's universe, whose run names,
    manifests and forward log keep their original form."""
    from .monitor.profiles import PILOT
    return prof.name == PILOT


def cmd_demo(a):
    from . import pipeline as P
    from . import synthetic as S
    from .report.build import build_report
    from .text.embed import HashingEmbedder

    cfg = S.demo_config(load_pipeline())
    u = S.synthetic_universe()
    prices, docs = S.synthetic_prices(u), S.synthetic_documents(u)
    labels = S.synthetic_labels()
    for period in ("dev", "holdout"):
        out = Path(a.out) / period
        print(f"== synthetic {period}")
        ctx = P.build(prices, docs, cfg, u, HashingEmbedder(cfg.embedding.dimensions),
                      out / "cache", period)
        res = P.evaluate(ctx, labels)
        P.save(ctx, res, out, {"synthetic": True})
        print(json.dumps({"q1": res["q1"], "q2": res["q2"]}, indent=1, default=str))
        print("report:", build_report(out, u, f"Synthetic demo · {period}"))


def cmd_ingest(a):
    from . import ingest as I
    cfg, u, _ = _research(a)
    end = dt.date.fromisoformat(a.end) if a.end else dt.date.today()
    store = _store()
    if a.source == "edgar":
        from .data.edgar import EdgarClient
        client = EdgarClient(DATA / "raw" / "edgar", vintage=a.vintage)
        print(I.ingest_edgar(client, cfg, u, store, end, a.symbols))
        return
    from .data.fmp import FMPClient
    client = FMPClient(DATA / "raw" / "fmp", vintage=a.vintage)
    if a.source == "fmp-prices":
        print(I.ingest_fmp_prices(client, cfg, u, store, end))
    elif a.source == "ir":
        from .data import ir as R
        print(I.ingest_ir(R.IrClient(DATA / "raw" / "ir"), cfg, u, store, R.load_manifest(),
                          end, a.symbols))
    elif a.source == "fmp-macro":
        print(I.ingest_fmp_macro(client, cfg, store, end))
    elif a.source == "fmp-transcripts":
        print(I.ingest_fmp_transcripts(client, cfg, u, store))


def cmd_coverage(a):
    from .ingest import coverage
    df = coverage(_store(), _research(a)[1])
    print(df.to_string(index=False))


def cmd_run(a):
    from . import ingest as I
    from . import pipeline as P
    from .eval.freeze import begin_holdout, complete_holdout, completed_attempt, verify_holdout
    from .eval.labels import load_labels
    from .report.build import build_report
    from .text.embed import make_embedder

    cfg, u, prof = _research(a)
    if a.period == "holdout" and not _is_default(prof):
        sys.exit("the holdout protocol belongs to the semiconductor pilot: run it with "
                 "--profile semis; other profiles run the development period only")
    overrides = {}
    if a.topic_mode and a.topic_mode != cfg.text.topic_mode:
        if a.period != "dev":
            sys.exit("--topic-mode is for development comparisons; the holdout uses the "
                     "frozen configuration")
        cfg = cfg.model_copy(update={"text": cfg.text.model_copy(
            update={"topic_mode": a.topic_mode})})
        overrides["text.topic_mode"] = a.topic_mode
    if a.verify_identical and a.period != "holdout":
        sys.exit("--verify-identical applies to holdout runs only")
    if a.period == "holdout" and a.verify_identical:
        completed_attempt()  # refuse before loading anything if there is nothing to verify
    store = _store()
    up = a.input_vintage
    prices, docs, factors = I.load_prices(store, up, u), I.load_documents(store, up, u), \
        I.load_factors(store, cfg, up)
    tag = f"-{a.topic_mode}" if overrides else ""
    name = "" if _is_default(prof) else f"{prof.name}-"
    out = Path(a.out or RUNS / f"{name}{a.period}{tag}-{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}")
    inputs = {
        **P.input_bindings(prices, docs, observed=False),
        "vintages": dict(store.used),
        "input_vintage_upto": up,
        # Historical runs reconstruct availability from publication times plus lags;
        # they cannot undo later revisions or survivorship in present-day vintages.
        "availability_basis": "reconstructed",
    }
    if overrides:
        inputs["config_overrides"] = overrides
    if not _is_default(prof):
        inputs["profile"] = prof.name  # the default profile's manifests are unchanged
    if a.period == "holdout" and not a.verify_identical:
        attempt = begin_holdout(inputs, a.new_attempt_reason)
    ctx = P.build(prices, docs, cfg, u, make_embedder(cfg.embedding), DATA / "cache",
                  a.period, factors)
    # Save layers and the hashed candidate ledger before any outcome is computed, so
    # the ledger is fixed first and a failure in evaluation never loses a finished build.
    P.save(ctx, None, out, inputs)
    print("layers and candidate ledger saved:", out)
    res = P.evaluate(ctx, load_labels())
    manifest = P.save(ctx, res, out, inputs)
    if a.period == "holdout":
        outputs = P.output_bindings(ctx, res, manifest)
        if a.verify_identical:
            verify_holdout(inputs, outputs)
            print("holdout verified: identical inputs and outputs")
        else:
            complete_holdout(attempt, outputs)
    title = f"Theme graph · {a.period}" + ("" if _is_default(prof) else f" · {prof.name}")
    print("report:", build_report(out, u, title))


def cmd_topics(a):
    """Print topics for a few windows at one or more cluster distances."""
    import pandas as pd

    from . import ingest as I
    from . import pipeline as P
    from .data.pit import snapshot_ts
    from .text.embed import make_embedder

    cfg, u, _ = _research(a)
    late = [d for d in a.dates if pd.Timestamp(d).date() > cfg.periods.dev_end]
    if late:
        if not a.allow_holdout_dates:
            sys.exit(f"{late} fall after the development period ({cfg.periods.dev_end}). "
                     "Reading holdout topics contaminates the holdout; pass "
                     "--allow-holdout-dates to do it anyway (it is logged).")
        from .eval.freeze import _append
        _append(ROOT, {"event": "holdout_topic_inspection", "dates": late,
                       "note": "holdout topics inspected before evaluation: not clean"})
    docs = I.load_documents(_store(), universe=u)
    # Embed only what the sample windows need (each window plus the novelty filter's
    # lookback); eligibility is still decided on the full history, as in a run.
    from .text.novelty import LOOKBACK_DAYS
    ranges = []
    for d in a.dates:
        hi = snapshot_ts(pd.Timestamp(d))
        ranges.append((hi - pd.Timedelta(days=cfg.text.window_days + LOOKBACK_DAYS), hi))
    p, V = P.prepare_passages(docs, cfg, make_embedder(cfg.embedding), DATA / "cache",
                              ranges=ranges)
    for d in a.dates:
        for dist in a.distances:
            c = cfg.model_copy(update={"text": cfg.text.model_copy(
                update={"cluster_distance": dist})})
            print(P.describe_window(p, V, snapshot_ts(pd.Timestamp(d)), c, a.top))
            print()


def cmd_adjudicate(a):
    """Create/refresh a run's adjudication worksheet and print adjudicated counts."""
    from .eval import adjudication as A

    run = Path(a.run_dir)
    if a.import_file:
        out = A.import_decisions(run, Path(a.import_file), replace=a.replace)
        print(f"imported {out['applied']} decisions")
        for w in out["warnings"]:
            print("warning:", w)
    path = A.write_worksheet(run)
    res = json.loads((run / "results.json").read_text()) if (run / "results.json").exists() \
        else {}
    n = res.get("q1", {}).get("themes_evaluable", 0)
    print(path)
    print(json.dumps(A.summary(A.load(path), n), indent=1))


def cmd_review(a):
    """Serve the local review page for one or more runs' adjudication worksheets."""
    from .review.server import serve

    runs = {}
    for d in a.run_dirs:
        p = Path(d)
        if not (p / "candidate_ledger.parquet").exists():
            raise SystemExit(f"{p} is not a run directory (no candidate_ledger.parquet)")
        runs[p.name] = p
    serve(runs, port=a.port, model=a.model, open_browser=not a.no_browser)


def cmd_questions(a):
    """Share of analysts' questions in a run's Q&A text, topics, candidates and quotes."""
    from .eval.diagnostics import question_share

    for d in a.run_dirs:
        print(d)
        print(json.dumps(question_share(Path(d)), indent=1))


def _rebuild(a, prof, M) -> int:
    """Rebuild the monitor's history from scratch with today's coverage list
    (docs/OPERATIONS.md). The current registry and site are moved
    aside, never deleted; if the rebuild fails they are put back."""
    import shutil
    state, site = Path(a.state), Path(a.site)
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    keep_state, keep_site = Path(f"{state}.archive-{stamp}"), Path(f"{site}.archive-{stamp}")
    u = _load_universe(prof)
    through = u.full_history_through
    n = sum(1 for i in u.issuers if i.covered_from and through and i.covered_from <= through)
    print(f"Rebuild of profile {prof.name}: {len(u.issuers)} companies; {n} added since the "
          f"last build will be treated as covered from the start (full_history_through: "
          f"{through}).\n"
          f"- The whole history is replayed and labelled simulated; live days so far are "
          "no longer live.\n"
          f"- Theme IDs, titles and the forward-test log start again; the old ones are "
          f"kept in {keep_state}.\n"
          f"- Current state and site move to {keep_state} and {keep_site}.")
    if not a.confirm:
        print("Nothing was changed. Add --confirm to run it.")
        return 0
    for path in (keep_state, keep_site):
        if path.exists():       # never write into an existing archive
            print(f"Nothing was changed: {path} already exists. Try again in a moment.")
            return 1
    existed = {p: p.exists() for p in (state, site)}
    moved: list[tuple[Path, Path]] = []
    ok, why, stopped = False, None, False
    try:
        for src, dst in ((state, keep_state), (site, keep_site)):
            if existed[src]:
                # A rename either happens whole or not at all: no half-moved monitor.
                src.rename(dst)
                moved.append((src, dst))
        # What companies say about each other does not depend on themes: keep it.
        if (keep_state / "relations.json").exists():
            state.mkdir(parents=True, exist_ok=True)
            shutil.copy2(keep_state / "relations.json", state / "relations.json")
        as_of = dt.date.fromisoformat(a.as_of) if a.as_of else None
        st = M.refresh(state, site, fixtures=a.fixtures, as_of=as_of,
                       ingest_prices=not a.no_ingest,
                       ingest_documents=False if a.no_ingest else None, profile=prof,
                       claude=not getattr(a, "no_claude", False))
        ok, why = bool(st.get("ok")), st.get("errors")
    except KeyboardInterrupt:
        why, stopped = "stopped from the keyboard", True
    except Exception as e:  # noqa: BLE001 - put the old monitor back whatever failed
        why = f"{type(e).__name__}: {e}"
    if ok:
        print(f"Rebuilt. The previous monitor is in {keep_state} and {keep_site}.")
        return 0
    kept, problems = _undo_rebuild(existed, moved, stamp)
    print(f"The rebuild failed ({why}).")
    if not problems:
        print("The previous monitor was put back unchanged"
              + (f"; the failed attempt is in {', '.join(map(str, kept))}." if kept else "."))
    else:
        print("RECOVERY WAS NOT COMPLETE. Nothing was deleted. What happened:")
        for line in problems:
            print(f"- {line}")
        if kept:
            print(f"- The failed attempt is in {', '.join(map(str, kept))}.")
    return 130 if stopped else 1


def _undo_rebuild(existed: dict, moved: list, stamp: str) -> tuple[list, list[str]]:
    """Put a failed rebuild's folders back. Renames only, and never onto a folder that
    exists: the archive stays where it is unless it can be moved back whole. Returns
    (where the failed attempt was kept, what could not be undone)."""
    back = dict(moved)
    kept, problems = [], []
    for path, was_there in existed.items():
        archive = back.get(path)
        if was_there and archive is None:
            continue    # never moved aside: this folder is still the previous monitor
        if path.exists():           # what the failed attempt wrote
            aside = Path(f"{path}.failed-{stamp}")
            n = 1
            while aside.exists():
                n += 1
                aside = Path(f"{path}.failed-{stamp}-{n}")
            try:
                path.rename(aside)
                kept.append(aside)
            except OSError as e:
                problems.append(
                    f"{path} holds the failed attempt and could not be moved aside "
                    f"({type(e).__name__}: {e})"
                    + (f". The previous one is safe in {archive}; to restore it, move "
                       f"{path} away and rename {archive} to {path}" if archive else ""))
                continue
        if archive is not None:
            try:
                archive.rename(path)
            except OSError as e:
                problems.append(f"the previous {path.name} could not be moved back "
                                f"({type(e).__name__}: {e}). It is safe in {archive}; "
                                f"rename it to {path} to restore it")
    return kept, problems


def _load_universe(prof):
    from .config import load_universe
    return load_universe(prof.universe)


READ_ONLY = ("late", "flips", "quality", "bundle", "feed", "review")   # reports


def _write(out, text: str) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)


def cmd_monitor(a):
    """Theme monitor: refresh the inventory and data feed, or serve the dashboard."""
    from .monitor import refresh as M
    from .monitor.profiles import ACTIVE, load_profile
    prof = load_profile(a.profile or ACTIVE)
    a.state = a.state or str(prof.state)
    a.site = a.site or str(prof.site)
    if getattr(a, "no_ingest", False) and getattr(a, "documents", False):
        sys.exit("--no-ingest and --documents contradict each other: "
                 "--documents forces a download")
    if a.action in READ_ONLY and not a.fixtures and not Path(a.state).is_dir():
        # a mistyped --state must not be created empty and reported on as if it were real
        sys.exit(f"no monitor state at {a.state}")
    if a.action == "refresh":
        as_of = dt.date.fromisoformat(a.as_of) if a.as_of else None
        if a.fixtures and as_of is None:
            sys.exit("--fixtures needs --as-of (fixture data ends 2021-12-31)")
        st = M.refresh(Path(a.state), Path(a.site), fixtures=a.fixtures, as_of=as_of,
                       ingest_prices=not a.no_ingest, full_prices=a.full_prices,
                       # --documents forces a download, --prices-only (or --no-ingest)
                       # prevents one; otherwise it happens when it is due.
                       ingest_documents=True if a.documents else
                       False if (a.prices_only or a.no_ingest) else None,
                       profile=prof, claude=not a.no_claude)
        print(json.dumps({k: st.get(k) for k in ("ok", "errors", "skipped", "warnings",
                                                 "published_release", "data_as_of",
                                                 "stale", "metrics")}, indent=1,
                         default=str))
        sys.exit(0 if st["ok"] else 1)
    if a.action == "compare":
        from .monitor.compare import compare_profiles
        other = load_profile(a.against)
        out = Path(a.out) if a.out else Path(a.state) / "comparison.md"
        text = compare_profiles(prof, Path(a.state), Path(a.site), other,
                                Path(a.against_state or other.state),
                                Path(a.against_site or other.site))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text)
        print(text)
        print(f"\nwritten to {out}")
        return
    if a.action == "forward":
        from .monitor import forward_tests as FT
        from .monitor.config import load_monitor
        from .monitor.registry import Registry
        as_of = dt.date.fromisoformat(a.as_of) if a.as_of else dt.date.today()
        d = M.load_inputs(a.fixtures, as_of, profile=prof)
        book = M.price_book(d["prices"], d["universe"], load_monitor(prof.monitor))
        reg = Registry(Path(a.state), id_prefix=prof.id_prefix).data
        if a.read:
            now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
            try:
                FT.read(a.read, reg, book, Path(a.state), now)
            except RuntimeError as e:
                sys.exit(str(e))
        text = FT.report(FT.progress(reg, book, Path(a.state)))
        (Path(a.state) / "forward_tests.md").write_text(text)
        print(text)
        return
    if a.action == "rebuild":
        sys.exit(_rebuild(a, prof, M))
    if a.action == "progress":
        # Where a running refresh or rebuild is, and its memory: run it in a second
        # terminal. Reads <state>/progress.json; starts nothing.
        from . import progress
        print(progress.report(Path(a.state)))
        return
    if a.action == "relations":
        # Business relationships companies state about each other. --count shows how
        # many pairs are waiting (no calls); otherwise they are read, newest first.
        from .monitor import naming
        from .monitor import relations as R
        from .monitor.config import load_monitor
        mcfg = load_monitor(prof.monitor)
        as_of = dt.date.fromisoformat(a.as_of) if a.as_of else dt.date.today()
        d = M.load_inputs(a.fixtures, as_of, profile=prof)
        cands = M.relation_candidates(d)
        store = R.Relations(Path(a.state))
        todo = store.todo(cands)
        words = sum(len(r["text"].split()) for p in todo for r in cands[p])
        print(f"{len(cands)} pairs of companies name each other in the last "
              f"{R.LOOKBACK_MONTHS} months; {len(todo)} are waiting to be read "
              f"(about {words:,} words of passages, one Claude call per pair).")
        if a.count or not todo:
            return
        now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        names = {i.symbol: i.name for i in d["universe"].issuers if i.name}
        c = R.read_pairs(store, cands, names, naming.ClaudeNamer(mcfg.labels.model), now,
                         limit=a.limit, log=print)
        print(json.dumps({k: v for k, v in c.items() if k != "errors"}))
        for k, v in list(c["errors"].items())[:10]:
            print(f"failed {k}: {v}")
        print(f"{len(R.links(store, {i.symbol for i in d['universe'].issuers}))} links so far. "
              "Run `themegraph monitor refresh --no-ingest` to publish them.")
        return
    if a.action == "titles":
        # Written titles and summaries for themes still called by their keywords.
        # --count shows how many are waiting (no calls); otherwise they are written,
        # active themes first, all of them unless --limit is given.
        from .monitor import naming
        from .monitor.config import load_monitor
        from .monitor.registry import Registry
        mcfg = load_monitor(prof.monitor)
        reg = Registry(Path(a.state), id_prefix=prof.id_prefix)
        themes = reg.published()
        curated = naming.curated_labels()
        waiting = [t for t in themes if t["id"] not in curated
                   and naming.needs_label(t, True)]
        active = sum(t.get("status") in naming.ACTIVE for t in waiting)
        unclear = sum((t.get("label") or {}).get("status") == "ambiguous" for t in themes)
        print(f"{len(themes)} published themes; {len(waiting)} are waiting for a written "
              f"title ({active} of them active), one Claude call each. {unclear} keep "
              "their keywords because their passages were judged unclear.")
        if a.count or not waiting:
            return
        as_of = dt.date.fromisoformat(a.as_of) if a.as_of else dt.date.today()
        d = M.load_inputs(a.fixtures, as_of, profile=prof)
        now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
        c = naming.apply_labels(themes, M.coverage(d, mcfg).sector,
                                naming.ClaudeNamer(mcfg.labels.model), now=now,
                                limit=None if a.limit in (None, -1) else a.limit)
        reg.save()
        print(json.dumps({k: v for k, v in c.items() if k != "errors"}))
        for k, v in list(c["errors"].items())[:10]:
            print(f"failed {k}: {v}")
        print("Run `themegraph monitor refresh --no-ingest` to publish them.")
        return
    if a.action == "late":
        # How much late-downloaded documents matter: read-only, no download, no model.
        from .config import load_pipeline
        from .monitor import late as L
        from .monitor.registry import Registry
        as_of = dt.date.fromisoformat(a.as_of) if a.as_of else dt.date.today()
        d = M.load_inputs(a.fixtures, as_of, profile=prof, embedder=False)
        reg = Registry(Path(a.state), id_prefix=prof.id_prefix)
        days = load_pipeline(prof.pipeline).text.window_days
        history = None
        if not a.fixtures:   # tell revised copies from documents that were truly absent
            first = L.late_report(d["docs"], reg.data, days)
            ids = {x["doc_id"] for x in first.get("distinct_documents", [])}
            history = L.earlier_versions(_store(), ids) if ids else {}
        rep = L.late_report(d["docs"], reg.data, days, history=history)
        text = L.markdown(rep, {i.symbol: i.name for i in d["universe"].issuers if i.name})
        out = Path(a.out) if a.out else Path(a.state) / "late_documents.md"
        _write(out, text)
        print("\n".join(text.splitlines()[:40]))
        print(f"\nwritten to {out}")
        return
    if a.action == "flips":
        # Every status change and what a two-month-end rule would have done: read-only.
        from .monitor import flips as F
        from .monitor.registry import Registry
        text = F.write(Path(a.state), Registry(Path(a.state), id_prefix=prof.id_prefix).data)
        print("\n".join(text.splitlines()[:32]))
        print(f"\nwritten to {Path(a.state) / 'status_flips.md'}")
        return
    if a.action in ("quality", "bundle"):
        # The output scorecard: read-only, no download, no model.
        from .config import load_pipeline
        from .monitor import quality as Q
        from .monitor.registry import Registry
        as_of = dt.date.fromisoformat(a.as_of) if a.as_of else dt.date.today()
        d = M.load_inputs(a.fixtures, as_of, profile=prof, embedder=False)
        reg = Registry(Path(a.state), id_prefix=prof.id_prefix)
        sp = Path(a.site) / "data" / "status.json"
        text = Q.write(Path(a.state), reg, d["docs"], d["universe"].issuers,
                       load_pipeline(prof.pipeline).text.window_days,
                       json.loads(sp.read_text()) if sp.exists() else None)
        if a.action == "bundle":
            from .monitor import flips as F
            F.write(Path(a.state), reg.data)
            b = Q.bundle(Path(a.state), Path(a.site), reg.data,
                         Path(a.out) if a.out else Path(a.state) / "review_bundle.zip")
            print(f"{b['themes']} published themes, {b['bytes'] / 1e6:.1f} MB, no document "
                  f"text: {', '.join(b['files'])}\nwritten to {b['path']}")
            return
        print("\n".join(text.splitlines()[:45]))
        print(f"\nwritten to {Path(a.state) / 'quality.md'}")
        return
    if a.action == "feed":
        from .monitor.config import load_monitor
        from .monitor.feed import feed
        text = feed(Path(a.state), Path(a.site), mcfg=load_monitor(prof.monitor))
        out = Path(a.out) if a.out else Path(a.state) / "themes_feed.md"
        _write(out, text)
        print("\n".join(text.splitlines()[:14]))
        print(f"\nwritten to {out}")
        return
    if a.action == "review":
        from .monitor.config import load_monitor
        from .monitor.review import review_report
        text = review_report(Path(a.state), load_monitor(prof.monitor))
        out = Path(a.out) if a.out else Path(a.state) / "review.md"
        _write(out, text)
        print(text)
        print(f"\nwritten to {out}")
        return
    import functools
    import http.server
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=a.site)
    with http.server.ThreadingHTTPServer(("127.0.0.1", a.port), handler) as httpd:
        print(f"Dashboard: http://127.0.0.1:{a.port}/  (Ctrl+C to stop)")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


def cmd_compare(a):
    """Side-by-side development comparison of two runs (declared criteria)."""
    from .eval.compare import compare, render
    result = compare(Path(a.run_a), Path(a.run_b))
    print(render(result))
    if not result["comparable"]:
        sys.exit(1)


def cmd_forward(a):
    """Forward log: record as-of predictions, or append matured outcomes."""
    import pandas as pd

    from . import forward as Fw
    from . import ingest as I
    from .text.embed import make_embedder

    cfg, u, prof = _research(a)
    store = _store()
    # Each profile keeps its own prediction log; the pilot's stays where it was.
    out = ROOT / ("forward" if _is_default(prof) else f"forward-{prof.name}")
    if a.action == "predict":
        cutoff = dt.date.fromisoformat(a.cutoff) if a.cutoff else dt.date.today()
        # Only vintages downloaded by the end of the cutoff day: replaying an earlier
        # cutoff after a refresh sees what was available then, not today's revisions.
        upto = f"{cutoff:%Y%m%d}T235959Z"
        recs = Fw.predict(I.load_prices(store, upto, u), I.load_documents(store, upto, u), cfg, u,
                          make_embedder(cfg.embedding), DATA / "cache", out, cutoff)
        print(f"{len(recs)} prediction records for cutoff {cutoff} in {out / Fw.PREDICTIONS}")
        return
    prices = I.load_prices(store, universe=u)
    closes = prices.pivot_table(index="date", columns="symbol", values="close")
    closes.index = pd.DatetimeIndex(closes.index).tz_localize(None).normalize() \
        .tz_localize("UTC") + pd.Timedelta(hours=22)
    from .eval.returns import execution_context
    xc = execution_context(closes, u, cfg.market.benchmark)
    new = Fw.evaluate_outcomes(out, closes, cfg.market.sector_benchmark,
                               cfg.evaluation.forward_sessions, closes.index.max(),
                               xc["delisted"], xc["successors"], xc["calendar"], xc["venues"])
    print(f"{len(new)} new outcome records in {out / Fw.OUTCOMES}")


def cmd_freeze(a):
    from .eval.freeze import freeze
    print(json.dumps(freeze(), indent=1))


def cmd_labels(a):
    from .eval.labels import load_labels
    labels = load_labels()
    problems = labels.problems({i.symbol for i in load_universe().issuers})
    print(f"{len(labels.themes)} themes; frozen={labels.frozen}")
    print("\n".join(problems) or "no problems")


def cmd_report(a):
    from .report.build import build_report
    print(build_report(Path(a.run_dir), _research(a)[1]))


def main(argv=None):
    p = argparse.ArgumentParser(prog="themegraph")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("demo", help="run the full pipeline on synthetic planted themes")
    s.add_argument("--out", default=str(RUNS / "demo"))
    s.set_defaults(fn=cmd_demo)
    s = sub.add_parser("ingest", help="fetch data into the immutable cache and store")
    s.add_argument("source", choices=["edgar", "fmp-prices", "fmp-macro", "fmp-transcripts",
                                      "ir"])
    s.add_argument("--end", help="last date (default today)")
    s.add_argument("--symbols", nargs="*", help="EDGAR and IR: limit to these symbols")
    s.add_argument("--vintage", help="snapshot date (YYYY-MM-DD) for data that changes over "
                   "time; default today. Reuse a past date to rebuild from that snapshot "
                   "without downloading")
    s.add_argument("--profile",
                   help="configuration profile in config/profiles (default: tech-v2, all "
                        "154 companies; semis is the semiconductor-only pilot)")
    s.set_defaults(fn=cmd_ingest)
    s = sub.add_parser("coverage", help="per-issuer data coverage")
    s.add_argument("--profile",
                   help="configuration profile in config/profiles (default: tech-v2, all "
                        "154 companies; semis is the semiconductor-only pilot)")
    s.set_defaults(fn=cmd_coverage)
    s = sub.add_parser("run", help="build layers, candidates, evaluation and report")
    s.add_argument("--period", choices=["dev", "holdout"], default="dev")
    s.add_argument("--out")
    s.add_argument("--verify-identical", action="store_true",
                   help="re-run the completed holdout attempt and check every binding")
    s.add_argument("--new-attempt-reason",
                   help="required for any holdout attempt after the first; logged, not clean")
    s.add_argument("--input-vintage", help="use, per table, the latest stored vintage at "
                   "or before this ID (e.g. 20261023T120000Z); default: latest")
    s.add_argument("--topic-mode", choices=["window", "anchored"],
                   help="development runs only: override text.topic_mode to compare "
                   "methods; recorded in the manifest")
    s.add_argument("--profile",
                   help="configuration profile in config/profiles (default: tech-v2, all "
                        "154 companies; semis is the semiconductor-only pilot)")
    s.set_defaults(fn=cmd_run)
    s = sub.add_parser("topics", help="print topics for sample windows (calibration)")
    s.add_argument("--dates", nargs="+", default=["2016-06-30"])
    s.add_argument("--distances", nargs="+", type=float, default=[0.5, 0.6, 0.7])
    s.add_argument("--top", type=int, default=12)
    s.add_argument("--allow-holdout-dates", action="store_true",
                   help="inspect dates after dev_end; logged as holdout contamination")
    s.add_argument("--profile",
                   help="configuration profile in config/profiles (default: tech-v2, all "
                        "154 companies; semis is the semiconductor-only pilot)")
    s.set_defaults(fn=cmd_topics)
    s = sub.add_parser("forward", help="as-of prediction log (predict) and outcomes")
    s.add_argument("action", choices=["predict", "outcomes"])
    s.add_argument("--cutoff", help="prediction date YYYY-MM-DD (default today)")
    s.add_argument("--profile",
                   help="configuration profile in config/profiles (default: tech-v2, all "
                        "154 companies; semis is the semiconductor-only pilot)")
    s.set_defaults(fn=cmd_forward)
    s = sub.add_parser("adjudicate", help="write/refresh a run's adjudication worksheet")
    s.add_argument("run_dir")
    s.add_argument("--import", dest="import_file", metavar="FILE",
                   help="merge decisions exported by the Theme Adjudication Desk")
    s.add_argument("--replace", action="store_true",
                   help="with --import: overwrite decisions already recorded")
    s.set_defaults(fn=cmd_adjudicate)
    s = sub.add_parser("review", help="review adjudication worksheets in a local page")
    s.add_argument("run_dirs", nargs="+")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--model", default="claude-opus-5-5",
                   help="Claude model for suggestions (needs ANTHROPIC_API_KEY)")
    s.add_argument("--no-browser", action="store_true")
    s.set_defaults(fn=cmd_review)
    s = sub.add_parser("monitor", help="theme monitor: refresh the data feed or serve it")
    s.add_argument("action", choices=["refresh", "serve", "compare", "review", "forward", "feed",
                                     "relations", "rebuild", "progress", "titles", "late",
                                     "quality", "bundle", "flips"])
    s.add_argument("--read", choices=["headwind", "emergence", "tailwind"],
                   help="forward: read this test's result (once; refused until 20 events "
                        "have a completed 126-session window)")
    s.add_argument("--profile",
                   help="configuration profile in config/profiles (default: tech-v2, all "
                        "154 companies; semis is the semiconductor-only pilot)")
    s.add_argument("--state", help="registry directory (default: the profile's)")
    s.add_argument("--site", help="dashboard directory (default: the profile's)")
    s.add_argument("--against", default="semis",
                   help="compare: the other profile (default semis, the pilot)")
    s.add_argument("--against-state", help="compare: the other profile's registry directory")
    s.add_argument("--against-site", help="compare: the other profile's site directory")
    s.add_argument("--out", help="compare/review/feed: write the report here (default: "
                   "<state>/comparison.md, review.md or themes_feed.md)")
    s.add_argument("--as-of", help="data cutoff date (default: today)")
    s.add_argument("--fixtures", action="store_true",
                   help="synthetic labelled fixture data instead of the store")
    s.add_argument("--no-ingest", action="store_true",
                   help="download nothing; recompute from what is stored")
    s.add_argument("--no-claude", action="store_true",
                   help="refresh: make no Claude calls; stored titles and readings are "
                        "kept and anything waiting for one stays waiting")
    s.add_argument("--documents", action="store_true",
                   help="download transcripts and filings now (otherwise they are "
                        "downloaded when the last download is a week old or a month-end "
                        "has settled)")
    s.add_argument("--prices-only", action="store_true",
                   help="download prices only, never documents")
    s.add_argument("--full-prices", action="store_true",
                   help="download every symbol's full price history again (by default "
                        "stored history is reused unless the provider restated it)")
    s.add_argument("--confirm", action="store_true",
                   help="rebuild: actually do it (without this, only the plan is printed)")
    s.add_argument("--count", action="store_true",
                   help="relations, titles: only count what is waiting (no calls)")
    s.add_argument("--limit", type=int,
                   help="relations, titles: handle at most this many (default: all waiting)")
    s.add_argument("--port", type=int, default=8780)
    s.set_defaults(fn=cmd_monitor)
    s = sub.add_parser("questions", help="share of analyst questions in a run's text")
    s.add_argument("run_dirs", nargs="+")
    s.set_defaults(fn=cmd_questions)
    s = sub.add_parser("compare", help="compare two development runs (window vs anchored)")
    s.add_argument("run_a")
    s.add_argument("run_b")
    s.set_defaults(fn=cmd_compare)
    s = sub.add_parser("freeze", help="hash code/config/labels before the holdout run")
    s.set_defaults(fn=cmd_freeze)
    s = sub.add_parser("labels", help="validate labels/themes.yaml")
    s.set_defaults(fn=cmd_labels)
    s = sub.add_parser("report", help="rebuild report.html for a run directory")
    s.add_argument("run_dir")
    s.add_argument("--profile",
                   help="configuration profile in config/profiles (default: tech-v2, all "
                        "154 companies; semis is the semiconductor-only pilot)")
    s.set_defaults(fn=cmd_report)
    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
