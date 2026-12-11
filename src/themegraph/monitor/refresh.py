"""`themegraph monitor refresh`: ingest -> themes -> baskets -> export.

Steps and cadence (docs/OPERATIONS.md):
- prices     daily after the US close; fast
- documents  weekly (transcripts and filings); slow, paid API calls
- themes     when a month-end has passed that the registry has not processed
             (the topic layer works on month-end snapshots of 180-day windows)
- valuation  every run; recomputes each published basket's index from prices
- export     every run whose valuation succeeded

Idempotent: a month-end is processed once; re-running with the same data changes
nothing in the registry and republishes the same content. A failed step is
recorded in data/status.json, later steps that depend on it are skipped, and the
last published release stays current.
Credentials (FMP_API_KEY, VOYAGE_API_KEY, SEC user agent) are read from the
environment of the machine running the job; nothing secret is written to the site.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import sys
import time
import traceback
from pathlib import Path

import pandas as pd

from .. import pipeline as P
from .. import progress, usage
from ..config import file_sha256, load_pipeline, load_universe
from ..market.returns import price_panel
from . import corporate_actions, forward_tests
from .baskets import PriceBook, theme_performance
from .clusters import SnapshotReader
from .comovement import trading_together
from .config import MonitorConfig, load_monitor
from .coverage import Coverage
from .export import price_date, publish, theme_document, theme_overview, write_status
from .families import families, groups
from .market_clusters import market_clusters
from .profiles import DEFAULT, Profile, effective, load_profile
from .registry import Registry

EVALUATION_NOTE = (
    "The monitor processes data through the current date, which includes the period "
    "2022-01-01..2026-10-31 that the research design reserved as a holdout. From "
    "2026-10-27 that period counts as inspected, not untouched; clean evidence of "
    "the method's value now comes only from the forward prediction log.")


def _cut(as_of: dt.date) -> pd.Timestamp:
    from ..data.pit import snapshot_ts
    return snapshot_ts(as_of)


def _month_ends(start, end) -> list[pd.Timestamp]:
    from ..data.pit import snapshot_ts
    return [snapshot_ts(d) for d in pd.date_range(start, end, freq="ME")]


def load_inputs(fixtures: bool, as_of: dt.date, log=print,
                profile: Profile | None = None, embedder: bool = True) -> dict:
    """Data, configuration and universe for one refresh of `profile`. A report that
    only reads what is stored passes `embedder=False`: it embeds nothing, so it
    needs no embedding key."""
    profile = profile or load_profile(DEFAULT)
    if fixtures:
        from .. import synthetic as S
        from ..text.embed import HashingEmbedder
        cfg = S.demo_config(load_pipeline(profile.pipeline))
        u = S.synthetic_universe(tech=profile.fixture == "tech",
                                 expansion=profile.fork_from is not None)
        prices, docs = S.synthetic_prices(u), S.synthetic_documents(u)
        cut = _cut(as_of)
        prices = prices.loc[prices["available_at"] <= cut]
        docs = docs.loc[docs["available_at"] <= cut]
        from .macro import fixture_factors
        return {"cfg": cfg, "universe": u, "prices": prices, "docs": docs,
                "factors": fixture_factors(prices) if len(prices) else None,
                "embedder": HashingEmbedder(cfg.embedding.dimensions), "fixture": True}
    from ..cli import DATA, _store
    from ..ingest import load_documents, load_factors, load_prices
    from ..text.embed import make_embedder
    cfg, u = load_pipeline(profile.pipeline), load_universe(profile.universe)
    store = _store()
    mcfg = load_monitor(profile.monitor)
    # The store is shared by profiles: read only this universe's companies.
    prices, docs = load_prices(store, universe=u), load_documents(store, universe=u)
    # `as_of` in the past is an information cutoff, as on the fixture path: every
    # layer downstream reads these inputs only. A run dated today (the default)
    # reads the store as it is.
    past = as_of < dt.date.today()
    if past:
        prices, docs = cut_inputs(prices, docs, as_of)
    return {"cfg": cfg, "universe": u, "prices": prices,
            "docs": docs, "embedder": make_embedder(cfg.embedding) if embedder else None,
            # A month with no CPI figure counts as "nothing published" (macro.py).
            "factors": load_factors(store, cfg, fill_unpublished=3,
                                    as_of=as_of if past else None),
            "cache": DATA / "cache", "fixture": False,
            # Not cut: the watermark records when a download was made, not market data.
            "doc_watermark": document_watermark(store, u, mcfg.completeness.min_symbol_share)}


def cut_inputs(prices: pd.DataFrame, docs: pd.DataFrame,
               as_of: dt.date) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Prices and documents usable at the end of `as_of` (data/pit.py): rows whose
    `available_at` is at or before 23:59:59 UTC that day; prices also need a
    session date on or before it."""
    from ..data.pit import as_of as usable
    cut = _cut(as_of)
    if len(prices):
        prices = usable(prices, cut)
        day = pd.to_datetime(prices["date"])
        day = day.dt.tz_localize(None) if day.dt.tz is not None else day
        prices = prices.loc[day.dt.normalize() <= pd.Timestamp(as_of)]
    if len(docs):
        docs = usable(docs, cut)
    return prices.reset_index(drop=True), docs.reset_index(drop=True)


DOC_TABLES = ("documents_transcripts", "documents_edgar")


def documents_due(profile: Profile, mcfg: MonitorConfig, as_of: dt.date, now: str,
                  watermark: dict | None = None) -> str | None:
    """Why a plain refresh should download documents now, or None. Due when there is
    no full download yet, the last one is `completeness.refresh_days` old, or the
    latest month-end has settled since it (so that month-end can be processed)."""
    if watermark is None:
        from ..cli import _store
        watermark = document_watermark(_store(), load_universe(profile.universe),
                                       mcfg.completeness.min_symbol_share)
    if not watermark.get("at"):
        return "no complete document download yet"
    at, ref = pd.Timestamp(watermark["at"]), pd.Timestamp(now)
    age = (ref - at).days
    if age >= mcfg.completeness.refresh_days:
        return f"last download {age} days ago"
    ends = [t for t in _month_ends(as_of - dt.timedelta(days=70), as_of) if t <= _cut(as_of)]
    if ends:
        need = ends[-1] + pd.Timedelta(days=mcfg.completeness.settle_days)
        if at < need <= ref:
            return f"the {ends[-1].date()} month-end has settled since the last download"
    return None


def document_watermark(store, universe, min_share: float) -> dict:
    """When each document source was last downloaded for (nearly) the whole universe.

    A table's watermark is the time of its latest vintage that holds documents for
    at least `min_share` of this universe's companies that have any documents in the
    table; a partial batch (a few symbols, or another profile's smaller universe)
    does not move it. The overall watermark is the earlier of the sources', so both
    must have been downloaded. This says a download was made, not that the provider
    had published everything: see `completeness.settle_days`."""
    from ..data.store import vintage_time
    from ..ingest import universe_symbols
    want = universe_symbols(universe, benchmarks=False)
    out: dict = {"sources": {}, "at": None}
    times = []
    for table in DOC_TABLES:
        vs = store.vintages(table)
        if not vs:
            continue
        per = {v: set(store._index(table, v)["symbol"]) & want for v in vs}
        every = set().union(*per.values())
        full = [v for v in vs if every and len(per[v]) >= min_share * len(every)]
        t = vintage_time(full[-1]) if full else None
        out["sources"][table] = str(t) if t is not None else None
        times.append(t)
    if times and all(t is not None for t in times):
        out["at"] = str(min(times))
    return out


def ingest_step(kind: str, as_of: dt.date, log=print, profile: Profile | None = None,
                full: bool = False) -> str:
    from .. import ingest as I
    from ..cli import DATA, _store
    from ..data.fmp import FMPClient
    profile = profile or load_profile(DEFAULT)
    cfg, u = load_pipeline(profile.pipeline), load_universe(profile.universe)
    store = _store()
    client = FMPClient(DATA / "raw" / "fmp")
    if kind == "prices":
        failed: dict = {}
        info: dict = {}
        out = str(I.ingest_fmp_prices(client, cfg, u, store, as_of, failed=failed,
                                      full=full, info=info))
        # What was downloaded: stored history reused, or the full history again and
        # why (a restated history is how a split or dividend shows up).
        out += (f"; {info.get('reused', 0)} symbols updated from stored history, "
                f"{info.get('full', 0)} downloaded in full")
        if info.get("reloaded"):
            out += " (" + "; ".join(f"{k}: {v}" for k, v in
                                    sorted(info["reloaded"].items())[:25]) + ")"
        # Rates, oil, CPI and the dollar, for the macro sensitivity tables. Optional:
        # a failure is reported here and the tables keep the last stored series.
        try:
            from ..data.fred import FredClient
            minfo: dict = {}
            I.ingest_fmp_macro(client, cfg, store, as_of,
                               fallback=FredClient(DATA / "raw" / "fred"), info=minfo)
            out += "; macro series updated" + (f" ({minfo['cpi']})" if minfo.get("cpi") else "")
        except Exception as e:  # noqa: BLE001
            out += f"; macro series NOT updated ({type(e).__name__}: {e})"
        # A symbol the provider returned nothing for keeps its old prices: say so
        # here (status.json) instead of leaving it in the terminal log.
        return out if not failed else (
            f"{out}; {len(failed)} symbols returned no prices: " +
            "; ".join(f"{k} ({v})" for k, v in sorted(failed.items())[:25]))
    out = [str(I.ingest_fmp_transcripts(client, cfg, u, store))]
    from ..data.edgar import EdgarClient
    out.append(str(I.ingest_edgar(EdgarClient(DATA / "raw" / "edgar"), cfg, u, store,
                                  as_of, None)))
    # Company IR documents listed in config/ir_documents.yaml. Optional: an empty
    # list downloads nothing, and a failure is reported without failing the stage.
    try:
        from ..data import ir as R
        entries = R.load_manifest()
        if entries:
            got = I.ingest_ir(R.IrClient(DATA / "raw" / "ir"), cfg, u, store, entries, as_of,
                              log=log)
            out.append(f"IR documents: {got or 'nothing new'}")
    except Exception as e:  # noqa: BLE001
        out.append(f"IR documents NOT read ({type(e).__name__}: {e})")
    return "; ".join(out)


def price_book(prices: pd.DataFrame, universe, mcfg: MonitorConfig) -> PriceBook:
    panel = price_panel(prices)
    panel.index = pd.DatetimeIndex(panel.index).tz_localize(None).normalize() \
        .tz_localize("UTC") + pd.Timedelta(hours=22)
    venues = {b: "USD" for b in universe.benchmarks}
    venues.update({i.symbol: i.currency for i in universe.issuers})
    return PriceBook(panel, universe.benchmarks[0], venues,
                     {i.symbol: i.delisted for i in universe.issuers if i.delisted},
                     {i.symbol: i.successor for i in universe.issuers if i.successor},
                     mcfg.basket.stale_sessions)


def refresh(state_dir: Path, site_dir: Path, *, fixtures: bool = False,
            as_of: dt.date | None = None, ingest_prices: bool = True,
            ingest_documents: bool | None = False, now: str | None = None, log=print,
            inputs_hook=None, namer=None, profile: Profile | None = None,
            fork_state: Path | None = None, full_prices: bool = False,
            claude: bool = True) -> dict:
    """One refresh of `profile` (default: the semiconductor pilot). `fork_state`:
    where the registry to fork from lives, when the profile forks and has no
    registry yet (default: the source profile's state directory). `claude=False`
    makes no Claude calls: stored titles, group names and readings are kept and
    anything still waiting stays waiting."""
    profile = profile or load_profile(DEFAULT)
    as_of = as_of or dt.date.today()
    now = now or (f"{as_of}T23:59:59+00:00" if fixtures else
                  dt.datetime.now(dt.UTC).isoformat(timespec="seconds"))
    state_dir, site_dir = Path(state_dir), Path(site_dir)
    mcfg = load_monitor(profile.monitor)
    steps: dict[str, dict] = {}
    usage.USAGE.clear()
    started = time.perf_counter()
    # Every line gains elapsed time and memory; the position is also kept in
    # <state>/progress.json for `themegraph monitor progress` (reporting only).
    log = watch = progress.Progress(state_dir, log)
    progress.HOOK = watch.tick

    def run(name, fn):
        clock = time.perf_counter()
        watch.enter(name)
        try:
            detail = fn()
            steps[name] = {"ok": True, "at": now, "detail": detail}
            return True
        except Exception as e:  # noqa: BLE001 - every failure is recorded, none hidden
            steps[name] = {"ok": False, "at": now, "error": f"{type(e).__name__}: {e}",
                           "trace": traceback.format_exc(limit=3)}
            log(f"{name} failed: {e}")
            return False
        finally:
            steps[name]["seconds"] = round(time.perf_counter() - clock, 2)
            watch(f"{name}: {'done' if steps[name]['ok'] else 'FAILED'} in "
                  f"{progress.clock(steps[name]['seconds'])}")

    macro_note = ""
    if not fixtures and ingest_prices:
        run("ingest_prices", lambda: ingest_step("prices", as_of, log, profile,
                                                 full=full_prices))
        # A macro problem is easy to miss inside the prices detail: lift it out, so it
        # is in the command's printed result and in status.json's warnings.
        note = (steps.get("ingest_prices") or {}).get("detail") or ""
        for part in note.split("; "):
            if "macro series NOT updated" in part or "CPI" in part:
                macro_note = part
    why_docs = None
    if not fixtures and ingest_prices and ingest_documents is None:
        # Automatic: one command keeps prices and documents current, so themes are
        # not left waiting for a download nobody remembered to run.
        why_docs = documents_due(profile, mcfg, as_of, now)
        ingest_documents = why_docs is not None
    if not fixtures and ingest_documents:
        if run("ingest_documents", lambda: ingest_step("documents", as_of, log, profile)) \
                and why_docs:
            steps["ingest_documents"]["detail"] = \
                f"automatic ({why_docs}); {steps['ingest_documents']['detail']}"

    ctxd: dict = {}
    def _load():
        ctxd.update(load_inputs(fixtures, as_of, log, profile))
        if inputs_hook is not None:  # tests: change the universe or data
            ctxd.update(inputs_hook(ctxd, as_of))
        need = set(mcfg.market.benchmarks) | set(mcfg.market.sector_benchmarks.values())
        missing = sorted(need - set(ctxd["prices"]["symbol"]))
        if missing:
            raise RuntimeError(f"no prices for benchmarks {missing}: add them to the "
                               "universe's benchmarks so they are ingested")
        return f"{len(ctxd['prices'])} prices, {len(ctxd['docs'])} documents"

    # Every stage is required: a release is published only when ingestion (when
    # asked for), loading, theme processing and valuation all succeeded. Otherwise
    # the previous release stays current and status.json says what failed. A stage
    # after a failure is skipped, not run on partial results: a theme-processing
    # failure discards the in-memory registry (it is saved only at the end).
    skipped: dict[str, str] = {}
    warnings: dict[str, str] = {}
    if macro_note:
        warnings["macro"] = macro_note

    def gate(name, fn):
        bad = [k for k, v in steps.items() if not v["ok"]]
        if bad:
            skipped[name] = f"not run: {', '.join(bad)} failed"
            return False
        return run(name, fn)

    gate("load", _load)
    if profile.fork_from and not (state_dir / "registry.json").exists():
        gate("fork", lambda: fork_registry(
            Path(fork_state) if fork_state else load_profile(profile.fork_from).state,
            state_dir, profile, now))
    reg = Registry(state_dir, id_prefix=profile.id_prefix)
    if ctxd.get("universe") is not None:
        note = _history_basis(reg, ctxd)
        if note:
            warnings["history"] = note
    themes_ok = gate("themes", lambda: _themes(reg, ctxd, as_of, now, mcfg, state_dir, log))
    if themes_ok:  # optional: a failure keeps earlier or automatic labels
        warnings.update(_labels(reg, ctxd, mcfg, now, namer, log, claude=claude))
    book_box: dict = {}
    valued = gate("valuation", lambda: _value(reg, ctxd, mcfg, book_box))
    if valued and "universe" in ctxd:
        gaps = price_gaps(book_box["book"], ctxd["universe"], mcfg)
        # A covered company whose price has stopped: look for the filings that mark
        # the end of a listing, so a merger is raised at once (never applied here).
        if gaps and not fixtures and ingest_prices:
            def _look():
                book_box["gaps"] = _corporate_actions(gaps, ctxd, as_of, log)
                return f"{len(gaps)} gap(s) checked"
            run_optional("corporate_actions", _look, warnings)
        book_box.setdefault("gaps", gaps)
        found = [corporate_actions.sentence(g) for g in book_box["gaps"] if "reading" in g]
        if found:
            warnings["corporate_actions"] = " | ".join(found)
    release = None
    run_info = {"effective": effective(profile), "fork": reg.data.get("fork")}
    if valued:
        def _export():
            nonlocal release
            from ..provenance import code_version
            meta = {"generated_at": now, "fixture": ctxd["fixture"],
                    # which code built this release and its site files, so a site can
                    # be checked against the repository (`git rev-parse HEAD`)
                    "code": code_version(),
                    "data_as_of": _as_of(ctxd, reg, book_box["book"]),
                    "evaluation_note": EVALUATION_NOTE,
                    "universe": coverage(ctxd, mcfg).summary(now),
                    "company_sectors": {s: sec for s, sec in coverage(ctxd, mcfg).sector.items()
                                        if coverage(ctxd, mcfg).covered(s, now)},
                    # Display names from the coverage list (config Issuer.name).
                    "company_names": {i.symbol: i.name for i in ctxd["universe"].issuers
                                      if i.name},
                    "benchmarks": mcfg.market.benchmarks,
                    "benchmark_rule": {"sector_benchmarks": mcfg.market.sector_benchmarks,
                                       "min_share": mcfg.market.sector_benchmark_min_share},
                    "benchmark_labels": mcfg.market.benchmark_labels,
                    "families": mcfg.families.model_dump(), "tone": mcfg.tone.model_dump(),
                    "groups": mcfg.groups.model_dump(),
                    "theme_groups": book_box.get("theme_groups", []),
                    "market_clusters": book_box.get("market_clusters"),
                    "company_macro": book_box.get("company_macro"),
                    "business": _business(reg, ctxd),
                    "macro": {k: v for k, v in (book_box.get("macro") or {}).items()
                              if k != "themes"},
                    "forward_tests": book_box.get("forward_tests"),
                    "pending_snapshots": getattr(reg, "pending", []),
                    "price_gaps": book_box.get("gaps") or price_gaps(
                        book_box["book"], ctxd["universe"], mcfg),
                    "late_documents": late_documents(reg, ctxd["docs"]),
                    "source_coverage": _source_coverage(reg, ctxd),
                    "completeness": {**mcfg.completeness.model_dump(),
                                     "doc_watermark": ctxd.get("doc_watermark")},
                    "go_live": reg.data.get("go_live"),
                    "themes_processed_through": reg.data.get("last_snapshot"), **run_info}
            release = publish(site_dir, book_box["docs"], meta, mcfg,
                              reg.data.get("snapshots", []))
            return release
        run("export", _export)
    else:
        skipped.setdefault("export", "not run: an earlier stage failed")
    status = _status(site_dir, steps, now, ctxd, reg, book_box, mcfg, themes_ok)
    status["skipped"] = skipped
    status["warnings"] = warnings
    status["pending_snapshots"] = getattr(reg, "pending", [])
    status["doc_watermark"] = ctxd.get("doc_watermark")
    status["late_documents"] = late_documents(reg, ctxd["docs"]) if "docs" in ctxd else None
    status["ok"] = status["ok"] and not skipped
    status.update(run_info)
    progress.HOOK = None
    status["metrics"] = {"seconds": round(time.perf_counter() - started, 1),
                         "peak_rss_mb": peak_rss_mb(), **watch.finish(),
                         "usage": usage.snapshot()}
    if "docs" in ctxd and "prices" in ctxd:
        _coverage_report(state_dir, ctxd, now)
    if "docs" in ctxd and "universe" in ctxd:
        def _quality():   # the output scorecard (monitor/quality.py); never blocks a run
            from . import quality as Q
            Q.write(state_dir, reg, ctxd["docs"], ctxd["universe"].issuers,
                    ctxd["cfg"].text.window_days, status)
        run_optional("quality", _quality, warnings)
    write_status(site_dir, status)
    return status


def peak_rss_mb() -> float | None:
    """Peak resident memory of this process so far (whole process, not per step)."""
    try:
        import resource
    except ImportError:  # Windows
        return None
    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(r / (1024 * 1024) if sys.platform == "darwin" else r / 1024, 1)


def fork_registry(src: Path, dst: Path, profile: Profile, now: str) -> str:
    """Start `dst` as a copy of the registry in `src`: theme IDs, basket versions,
    measures and events are kept as they were; the copy records where it came from.
    Afterwards the two registries are independent."""
    src = Path(src)
    reg = src / "registry.json"
    if not reg.exists():
        raise RuntimeError(f"cannot fork: no registry in {src}; run the "
                           f"{profile.fork_from} profile first")
    dst.mkdir(parents=True, exist_ok=True)
    for name in ("registry.json", "vectors.npz", "events.jsonl"):
        if (src / name).exists():
            shutil.copyfile(src / name, dst / name)
    data = json.loads((dst / "registry.json").read_text())
    data["fork"] = {"from_profile": profile.fork_from, "at_snapshot": data.get("last_snapshot"),
                    "source_registry_sha256": file_sha256(reg), "forked_at": now,
                    "inherited_themes": sorted(k for k, t in data["themes"].items()
                                               if t["published"])}
    data["id_prefix"] = profile.id_prefix
    (dst / "registry.json").write_text(json.dumps(data, indent=1, sort_keys=True, default=str))
    return f"forked {len(data['fork']['inherited_themes'])} published themes from " \
        f"{profile.fork_from} at {data['fork']['at_snapshot']}"


def _coverage_report(state_dir: Path, d: dict, now: str) -> None:
    """Per-company document and price coverage of this run (for comparisons)."""
    docs, prices, u = d["docs"], d["prices"], d["universe"]
    rows = []
    for i in u.issuers:
        dd = docs.loc[docs["symbol"] == i.symbol] if len(docs) else docs
        pp = prices.loc[prices["symbol"] == i.symbol] if len(prices) else prices
        types = dd["doc_type"].value_counts().to_dict() if len(dd) else {}
        rows.append({"symbol": i.symbol, "segment": i.segment,
                     "covered_from": str(i.covered_from) if i.covered_from else None,
                     "documents": len(dd), "by_type": {k: int(v) for k, v in types.items()},
                     "first_document": str(pd.Timestamp(dd["available_at"].min()).date())
                     if len(dd) else None,
                     "last_document": str(pd.Timestamp(dd["available_at"].max()).date())
                     if len(dd) else None,
                     "price_sessions": len(pp),
                     "first_price": str(pd.Timestamp(pp["date"].min()).date()) if len(pp) else None,
                     "last_price": str(pd.Timestamp(pp["date"].max()).date()) if len(pp) else None})
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "coverage_report.json").write_text(
        json.dumps({"at": now, "companies": rows}, indent=1))


def _themes(reg: Registry, d: dict, as_of: dt.date, now: str, mcfg: MonitorConfig,
            state_dir: Path, log) -> str:
    cfg, u = d["cfg"], d["universe"]
    ends = [t for t in _month_ends(cfg.periods.start, as_of)
            if t <= _cut(as_of)]
    last = reg.data.get("last_snapshot")
    todo = [t for t in ends if last is None or t > pd.Timestamp(last)]
    if last is None:
        todo = todo[-mcfg.bootstrap_snapshots:]
    todo, pending = _complete(todo, d.get("doc_watermark"), mcfg)
    reg.pending = pending  # reported in status.json and the release; never saved
    if not todo:
        return "no new month-end to process" + (
            f"; {len(pending)} pending: {pending[0]['reason']}" if pending else "")
    ctx = P.build(d["prices"], d["docs"], cfg, u, d["embedder"],
                  d.get("cache", state_dir / "cache"), "forward", log=log, end=todo[-1].date())
    if ctx.vectors is None:
        raise RuntimeError("no documents: the topic layer has nothing to read")
    reader = SnapshotReader(ctx, mcfg)
    cov = coverage(d, mcfg)
    seen: dict = {}

    def history(t: pd.Timestamp):  # earlier month-ends' clusters, for the newly-covered route
        if t not in seen:
            seen[t] = reader.clusters(t) if t in set(ctx.snapshots) else []
        return seen[t]
    roles = {i.symbol: i.role for i in u.issuers}
    counts = []
    for t in progress.track(todo, "Updating themes, month-end"):
        if t not in set(ctx.snapshots):
            continue
        counts.append({"t": str(t.date()), **reg.process(
            t, reader.clusters(t), mcfg, cov, roles, now, reader.window_by_issuer(t),
            history=history)})
        # What this month-end was built from: when, and the documents' watermark.
        reg.data["snapshot_meta"][str(t)].update(
            processed_at=now, doc_watermark=(d.get("doc_watermark") or {}).get("at"))
    reg.save()
    return counts


def _complete(todo: list, watermark: dict | None, mcfg: MonitorConfig) -> tuple[list, list]:
    """Month-ends that may be processed now, and those that must wait.

    A month-end t is processed only when the documents were downloaded (the
    watermark) at or after t + `completeness.settle_days`. Otherwise it stays
    pending, with every later one: history is append-only, so processing it early
    would freeze an incomplete month. `watermark` None means the inputs carry no
    download record (fixture data, complete by construction)."""
    if watermark is None:
        return todo, []
    settle = pd.Timedelta(days=mcfg.completeness.settle_days)
    at = pd.Timestamp(watermark["at"]) if watermark.get("at") else None
    ready = [t for t in todo if at is not None and at >= t + settle]
    ready = todo[:len(ready)]  # month-ends are in order: stop at the first that waits
    pending = []
    for t in todo[len(ready):]:
        need = t + settle
        if at is None:
            missing = [k for k, v in watermark.get("sources", {}).items() if v is None]
            why = ("no complete document download yet" +
                   (f" for {', '.join(missing)}" if missing else ""))
        else:
            why = (f"documents were last downloaded on {at.date()}; this month-end needs a "
                   f"download on or after {need.date()} "
                   f"({mcfg.completeness.settle_days} days after it)")
        pending.append({"t": str(t), "needs_download_after": str(need), "reason": why})
    return ready, pending


def _source_coverage(reg: Registry, d: dict) -> dict | None:
    """Which listed companies lack a kind of document in the current window
    (monitor/quality.py `sources`). Published so the limitation is shown where the
    affected companies and themes are read; it changes no measure."""
    from .quality import sources
    snaps = reg.data.get("snapshots", [])
    if not snaps:
        return None
    return sources(d["docs"], d["universe"].issuers, pd.Timestamp(snaps[-1]),
                   d["cfg"].text.window_days)


def late_documents(reg: Registry, docs: pd.DataFrame) -> dict | None:
    """Documents that were eligible for a month-end already processed but were first
    downloaded after it was processed. History is append-only, so those month-ends
    are not rebuilt; the documents are used by every later month-end whose 180-day
    window still contains them. Reported so the loss is never silent."""
    if "first_seen_at" not in docs or not len(docs):
        return None
    meta = reg.data.get("snapshot_meta", {})
    seen = pd.to_datetime(docs["first_seen_at"], utc=True)
    avail = pd.to_datetime(docs["available_at"], utc=True)
    by, ids = {}, set()
    for ts in reg.data.get("snapshots", [])[-12:]:
        done = meta.get(ts, {}).get("processed_at")
        if not done:
            continue
        late = docs.loc[(avail <= pd.Timestamp(ts)) & (seen > pd.Timestamp(done))
                        & (avail > pd.Timestamp(ts) - pd.Timedelta(days=180))]
        if len(late):
            by[ts] = {"documents": int(len(late)), "symbols": sorted(set(late["symbol"]))[:20]}
            ids.update(late["doc_id"] if "doc_id" in late else [])
    # `total` adds the month-ends up, so one document late for six month-ends counts
    # six times; `distinct` counts each document once.
    return {"total": int(sum(v["documents"] for v in by.values())),
            "distinct": len(ids) if ids else None, "by_snapshot": by,
            "note": "eligible for these month-ends but downloaded after they were processed; "
                    "not added to them (history is append-only), included in later "
                    "month-ends while inside the 180-day window"} if by else None


def _labels(reg: Registry, d: dict, mcfg: MonitorConfig, now: str, namer, log,
            claude: bool = True) -> dict:
    """Write readable labels (monitor/naming.py). Never blocks a release: problems
    are returned as warnings and shown in status.json."""
    from . import naming
    out = {}
    if not claude:
        namer = None
        log("labels: Claude not called (--no-claude); stored titles are kept")
    elif namer is None and not d.get("fixture") and mcfg.labels.writer != "keywords":
        try:
            namer = naming.ClaudeNamer(mcfg.labels.model)
        except Exception as e:  # noqa: BLE001 - no SDK or no credentials
            if mcfg.labels.writer == "claude":
                out["labels"] = (f"Claude labels unavailable ({type(e).__name__}: {e}). "
                                 "Titles are keywords until this is fixed: run `uv sync` "
                                 "(or `pip install -e .`) for the anthropic package and "
                                 "set ANTHROPIC_API_KEY where the refresh runs")
    try:
        sectors = coverage(d, mcfg).sector
        c = naming.apply_labels(reg.published(), sectors, namer, now=now,
                                limit=mcfg.labels.max_per_refresh)
        reg.save()
    except Exception as e:  # noqa: BLE001
        return {"labels": f"{type(e).__name__}: {e}"}
    if c["errors"]:
        out["labels"] = f"{len(c['errors'])} labels failed: " + "; ".join(
            f"{k}: {v}" for k, v in list(c["errors"].items())[:3])
    log(f"labels: {({k: v for k, v in c.items() if k != 'errors'})}")
    try:  # names for groups of themes, after the titles they are named from
        gc = naming.name_groups(theme_groups(reg, mcfg), reg.published(),
                                reg.data.setdefault("group_names", {}), namer, now=now,
                                limit=mcfg.groups.max_names_per_refresh)
        reg.save()
        if gc["errors"]:
            out["group_names"] = f"{len(gc['errors'])} group names failed: " + "; ".join(
                f"{k}: {v}" for k, v in list(gc["errors"].items())[:3])
        log(f"group names: {({k: v for k, v in gc.items() if k != 'errors'})}")
    except Exception as e:  # noqa: BLE001
        out["group_names"] = f"{type(e).__name__}: {e}"
    out.update(_relations(reg, d, mcfg, now, namer, log))
    return out


def _relations(reg: Registry, d: dict, mcfg: MonitorConfig, now: str, namer, log,
               limit: int | None = -1) -> dict:
    """Read new statements companies make about each other (monitor/relations.py).
    Optional: a failure is a warning. `limit` -1 means the configured per-refresh
    number; None means everything waiting."""
    from . import relations as R
    try:
        cands = relation_candidates(d)
        store = R.Relations(reg.root)
        names = {i.symbol: i.name for i in d["universe"].issuers if i.name}
        c = R.read_pairs(store, cands, names, namer, now, log=log,
                         limit=mcfg.relations.max_per_refresh if limit == -1 else limit)
        d["relations_counts"] = c
        log(f"relations: {({k: v for k, v in c.items() if k != 'errors'})}")
        if c["errors"]:
            return {"relations": f"{len(c['errors'])} pairs failed: " + "; ".join(
                f"{k}: {v}" for k, v in list(c["errors"].items())[:3])}
    except Exception as e:  # noqa: BLE001
        return {"relations": f"{type(e).__name__}: {e}"}
    return {}


def _history_basis(reg: Registry, d: dict) -> str | None:
    """Which companies this registry treats as covered from the start
    (docs/OPERATIONS.md). Fixed when the registry is first built, from the
    universe's `full_history_through`; a registry built before the marker was set
    keeps its own basis, so its history is never silently reinterpreted. Returns a
    note when the coverage list asks for a rebuild this registry has not had."""
    from ..config import with_full_history
    want = d["universe"].full_history_through
    if not reg.data.get("snapshots"):                 # a new registry: fix its basis now
        reg.data["full_history_through"] = str(want) if want else None
    have = reg.data.get("full_history_through")
    if have:
        d["universe"] = with_full_history(d["universe"], dt.date.fromisoformat(have))
    if want and str(want) != have:
        waiting = sorted(i.symbol for i in d["universe"].issuers
                         if i.covered_from is not None and i.covered_from <= want)
        return (f"The coverage list asks for history rebuilt with companies added through "
                f"{want}; this registry was built {'through ' + have if have else 'before that'}. "
                f"{len(waiting)} companies are treated as added live until "
                "`themegraph monitor rebuild --confirm` is run.")
    return None


def relation_candidates(d: dict) -> dict:
    """Passages in which one covered company names another, up to the newest
    document in the data (so a replay at an earlier date reads that date's text)."""
    from . import relations as R
    docs = d["docs"]
    if not len(docs):
        return {}
    newest = pd.to_datetime(docs["published_at"], utc=True).max()
    return R.candidates(docs, d["universe"], newest, d["cfg"].text.chunk_words,
                        d["cfg"].text.min_chunk_words)


def _business(reg: Registry, d: dict) -> dict:
    """Business links for the release, from what has been read so far."""
    from . import relations as R
    store = R.Relations(reg.root)
    covered = {i.symbol for i in d["universe"].issuers}
    c = d.get("relations_counts") or {}
    read = sum(1 for k in store.pairs if set(k.split(">")) <= covered)
    return {"links": R.links(store, covered), "pairs_read": read,
            "pairs_waiting": c.get("waiting"), "lookback_months": R.LOOKBACK_MONTHS}


def theme_groups(reg: Registry, mcfg: MonitorConfig) -> list[dict]:
    return groups(reg.published(), reg.vectors, mcfg.groups.min_cosine,
                  mcfg.families.min_cosine)


def coverage(d: dict, mcfg: MonitorConfig) -> Coverage:
    docs = d["docs"]
    first = docs.groupby("symbol")["available_at"].min().to_dict() if len(docs) else {}
    return Coverage(d["universe"], first, mcfg.coverage.min_history_months)


def _value(reg: Registry, d: dict, mcfg: MonitorConfig, box: dict) -> str:
    book = price_book(d["prices"], d["universe"], mcfg)
    reg.annotate_observed(coverage(d, mcfg))  # rows from older registries
    snaps = reg.data.get("snapshots", [])
    docs = []
    perfs = {}
    for th in reg.published():
        sb = (th.get("sector_benchmark") or {}).get("symbol")
        bench = mcfg.market.benchmarks + ([sb] if sb and sb not in mcfg.market.benchmarks else [])
        perfs[th["id"]] = theme_performance(th, book, bench, reg.data.get("go_live"))
    c = mcfg.comovement
    together = trading_together(
        book, d["universe"],
        {k: [x["symbol"] for x in p["constituents"]] for k, p in perfs.items()
         if p.get("status") == "ok"},
        c.window_sessions, c.min_observations_share, c.null_draws, c.index)
    box["market_clusters"] = market_clusters(
        book, d["universe"],
        {k: [x["symbol"] for x in p["constituents"]] for k, p in perfs.items()
         if p.get("status") == "ok"},
        c.window_sessions, c.min_observations_share, c.index)
    box["forward_tests"] = forward_tests.progress(reg.data, book, reg.root)
    # Macro tables are descriptive extras: a failure there must not block a release.
    from .macro import company_macro, macro_table
    mc = box["market_clusters"]

    def optional(fn, *a):
        try:
            return fn(*a)
        except Exception as e:  # noqa: BLE001
            return {"available": False, "note": f"Not computed ({type(e).__name__}: {e})"}
    box["company_macro"] = optional(company_macro, book, d.get("factors"), d["universe"],
                                    c.index)
    macro = box["macro"] = optional(
        macro_table, book, d.get("factors"),
        mc.get("clusters", []) if mc.get("available") else [],
        {k: [x["symbol"] for x in p["constituents"]] for k, p in perfs.items()
         if p.get("status") == "ok"}, c.index)
    fam = families(reg.published(), reg.vectors, mcfg.families.min_cosine)
    from . import naming
    grp = theme_groups(reg, mcfg)  # names come from the registry; no call is made here
    naming.name_groups(grp, reg.published(), dict(reg.data.get("group_names", {})))
    box["theme_groups"] = grp
    group_of = {i: g for g in grp for i in g["members"]}
    for th in reg.published():
        doc = theme_document(th, perfs[th["id"]], snaps, mcfg)
        doc["family"] = fam.get(th["id"])
        g = group_of.get(th["id"])
        doc["group"] = {"id": g["id"], "name": g["name"], "members": g["members"]} if g else None
        doc["trading_together"] = together.get(th["id"])
        doc["macro"] = macro.get("themes", {}).get(th["id"])
        doc["overview"] = theme_overview(doc)
        docs.append(doc)
    box.update(book=book, docs=docs)
    return f"{len(docs)} themes valued through {price_date(book)}"


def _as_of(d: dict, reg: Registry, book) -> dict:
    docs = d["docs"]
    return {"prices": price_date(book),
            "documents": str(pd.Timestamp(docs["available_at"].max()).date())
            if len(docs) else None,
            "themes": reg.data.get("last_snapshot")}


def _status(site: Path, steps: dict, now: str, d: dict, reg: Registry, box: dict,
            mcfg: MonitorConfig, themes_ok: bool) -> dict:
    import json
    path = site / "data" / "status.json"
    prev = json.loads(path.read_text()) if path.exists() else {}
    last_ok = prev.get("last_success", {})
    for k, v in steps.items():
        if v["ok"]:
            last_ok[k] = v["at"]
    book = box.get("book")
    stale = {}
    ref = pd.Timestamp(now)
    if book is not None and book.last_date is not None:
        behind = pd.bdate_range(book.last_date.tz_convert(None).normalize()
                                + pd.Timedelta(days=1), ref.tz_convert(None).normalize())
        stale["prices"] = len(behind) > mcfg.freshness.price_stale_sessions
    gaps = (box.get("gaps") if box.get("gaps") is not None else price_gaps(
        book, d["universe"], mcfg)) if book is not None and "universe" in d else None
    if len(d.get("docs", [])):
        newest = pd.Timestamp(d["docs"]["available_at"].max())
        stale["documents"] = (ref - newest).days > mcfg.freshness.documents_stale_days
    ok = all(v["ok"] for v in steps.values())
    return {"schema_version": 1, "checked_at": now, "ok": ok,
            "fixture": d.get("fixture"),
            "last_attempt": {k: {kk: vv for kk, vv in v.items() if kk != "trace"}
                             for k, v in steps.items()},
            "errors": {k: v.get("error") for k, v in steps.items() if not v["ok"]},
            "last_success": last_ok,
            "published_release": steps.get("export", {}).get("detail")
            or prev.get("published_release"),
            "data_as_of": _as_of(d, reg, book) if book is not None and "docs" in d
            else prev.get("data_as_of"),
            "stale": stale, "price_gaps": gaps, "evaluation_note": EVALUATION_NOTE}


def run_optional(name: str, fn, warnings: dict) -> None:
    """A step that may fail without affecting the release: the failure is a warning."""
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        warnings[name] = f"{type(e).__name__}: {e}"


def _corporate_actions(gaps: list[dict], d: dict, as_of: dt.date, log) -> list[dict]:
    """Look up why covered companies' prices stopped (monitor/corporate_actions.py)."""
    from ..cli import DATA
    from ..data.edgar import EdgarClient
    from ..data.fmp import FMPClient
    edgar = rows = None
    try:
        edgar = EdgarClient(DATA / "raw" / "edgar")
    except Exception as e:  # noqa: BLE001 - no SEC contact configured
        log(f"  SEC filings not checked ({type(e).__name__}: {e})")
    try:
        rows = FMPClient(DATA / "raw" / "fmp").delisted()
    except Exception as e:  # noqa: BLE001
        log(f"  provider's delisted list not read ({type(e).__name__}: {e})")
    return corporate_actions.investigate(gaps, d["universe"], d.get("docs"), edgar=edgar,
                                         delisted_rows=rows, as_of=as_of, log=log)


def price_gaps(book, universe, mcfg: MonitorConfig) -> list[dict]:
    """Covered companies and benchmarks whose latest close is behind the calendar's
    latest session by more than `freshness.price_stale_sessions` of their own
    market's sessions, or that have no prices at all. Delisted companies are left
    out (they are held on their recorded terms)."""
    out = []
    gone = {i.symbol for i in universe.issuers if i.delisted}
    for s in list(universe.benchmarks) + [i.symbol for i in universe.issuers
                                          if i.symbol not in gone]:
        if s not in book.closes or not book.closes[s].notna().any():
            out.append({"symbol": s, "last_price": None, "sessions_behind": None,
                        "reason": "no prices stored"})
            continue
        behind = int(book.missing_sessions(s).iloc[-1])
        if behind > mcfg.freshness.price_stale_sessions:
            last = book.closes[s].dropna().index[-1]
            out.append({"symbol": s, "last_price": str(last.date()),
                        "sessions_behind": behind, "reason": "no recent close"})
    return out
