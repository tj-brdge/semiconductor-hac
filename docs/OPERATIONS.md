# Operations: running the monitor

How to install, refresh, view and repair the monitor as it works today. What the
measures mean is in [METHOD.md](METHOD.md); the plain-language overview is in
[HOW_IT_WORKS.md](HOW_IT_WORKS.md).

Run every command in Terminal from the repository folder. Without `--profile`,
commands use the one monitor, `tech-v2` (154 companies): working files in
`monitor_state-tech-v2/` (`<state>` below), website in `site-tech-v2/` (`<site>`).

## Install

You need [uv](https://docs.astral.sh/uv/), which also installs the right Python
(3.12 or later). Repeat `uv sync` after every code update.

```bash
cd /path/to/semiconductor-hac
uv sync
```

## Credentials

Credentials are environment variables. Nothing secret is written to the website.

| Variable | Used for | Needed |
|---|---|---|
| `FMP_API_KEY` | Prices, macro series and call transcripts (Financial Modeling Prep) | Always, for live data |
| `VOYAGE_API_KEY` | Turning new passages into vectors (Voyage) | For a refresh or rebuild on live data, even with `--no-ingest`. Not needed by the read-only reports (`late`, `quality`, `flips`, `bundle`, `feed`, `review`) |
| `EDGAR_USER_AGENT` | SEC filings. The SEC requires a name and a contact email in every request; without an `@` in this value the download refuses to start | Whenever documents are downloaded |
| `ANTHROPIC_API_KEY` | Written titles, summaries, topic names and business relationships (Claude) | Optional; without it titles stay as keywords |

Put them in a text file, `~/.themegraph.env`, which the scheduled job also
reads. Use plain quotes, not curly ones:

```bash
export FMP_API_KEY='your-fmp-key'
export VOYAGE_API_KEY='your-voyage-key'
export ANTHROPIC_API_KEY='your-anthropic-key'
export EDGAR_USER_AGENT='Your Name you@example.com'
```

Then run `chmod 600 ~/.themegraph.env` once, and `source ~/.themegraph.env` in
each new Terminal window before a refresh.

## Everyday: refresh and view

```bash
uv run themegraph monitor refresh     # update everything that is due, then publish
uv run themegraph monitor serve       # http://127.0.0.1:8780/  (Ctrl+C stops it)
```

The refresh prints a short result (`ok`, `errors`, `warnings`). Variants:

```bash
uv run themegraph monitor refresh --documents     # download documents now, due or not
uv run themegraph monitor refresh --prices-only   # prices only, never documents
uv run themegraph monitor refresh --no-ingest     # download nothing; recompute and publish
uv run themegraph monitor refresh --full-prices   # download every price history again
```

To try synthetic sample data, give it its own folders so it never touches the
live monitor. `--fixtures` needs `--as-of` (the sample data ends on 2021-12-31),
costs nothing and needs no credentials:

```bash
uv run themegraph monitor refresh --fixtures --as-of 2021-12-31 \
    --state monitor_state-sample --site site-sample
uv run themegraph monitor serve --site site-sample
```

## What a refresh does

In order, each stage recorded in `<site>/data/status.json`:

1. **Prices**, every run, with the macro series (rates, oil, inflation, the
   dollar). Stored history is reused unless the provider restated it, which is
   how a split or dividend shows up.
2. **Documents** (transcripts, SEC filings, listed IR documents), when due: no
   full download yet, the last one is 7 days old, or a month-end has settled.
3. **Themes**, only when an unprocessed month-end is ready, which needs a
   document download made at least 5 days after it. Until then it is *pending*:
   prices still update and the site shows a notice. The very first run replays
   the last 120 month-ends (simulated history).
4. **Titles, topic names and relationships**, if a Claude key is present. A
   failure here is only a warning.
5. **Valuation and export**: every basket is revalued, then a complete release
   is written, checked and made current. The last five releases are kept.

If a required stage fails, the later ones are skipped, nothing is published and
the previous release stays on the site. A second refresh with the same data
changes nothing. Processed month-ends are never rewritten; a document that
arrives later is counted as late and used in later months. The settings quoted
(7 days, 5 days, 120 month-ends) are in `config/monitor.yaml`.

## Titles and summaries

A theme's title comes from the first that applies: a hand-written entry in
`config/theme_labels.yaml` (by theme ID, with `title` and `summary`), Claude
(from the theme's quoted passages), or automatic keywords. With
`ANTHROPIC_API_KEY` set, each refresh writes every waiting title, one Claude
call each, and again only if the theme's keywords change. Without a refresh:

```bash
uv run themegraph monitor titles --count        # how many are waiting; no calls
uv run themegraph monitor titles                # write them all (add --limit N to cap)
uv run themegraph monitor refresh --no-ingest   # publish them
uv run themegraph monitor feed                  # every theme, as text for a reviewer
```

The feed says at the top whether the key is present on this machine.

## Business relationships

Which covered companies say they supply, buy from, partner with, compete with or
own each other, read by Claude from the last 24 months of their own statements.
Each refresh reads up to 50 new pairs; a pair is read again only when a newer
passage appears. Results are in `<state>/relations.json` and survive a rebuild.
For the first, large batch:

```bash
uv run themegraph monitor relations --count     # how many pairs are waiting; no calls
uv run themegraph monitor relations             # read them (add --limit N to cap)
uv run themegraph monitor refresh --no-ingest   # publish
```

## Company IR documents

For a company with few transcripts and filings, documents on its own site can
be listed by hand in `config/ir_documents.yaml` (the file explains the format;
the list is empty as shipped). Each link is read once, by any refresh that
downloads documents or by `uv run themegraph ingest ir`. Month-ends already
processed are not changed.

## Adding companies and rebuilding history

Companies are listed in `config/tech_v2/universe.yaml`. A company added there
with a `covered_from` date is followed from that date; the past is not changed.

A **rebuild** is the other choice: start again and replay ten years with today's
list. In the universe file, set `full_history_through` to the date of the latest
addition (it is currently `2026-11-20`), then:

```bash
uv run themegraph monitor rebuild             # prints the plan; changes nothing
uv run themegraph monitor rebuild --confirm   # does it
```

The current folders are renamed to `monitor_state-tech-v2.archive-<time>` and
`site-tech-v2.archive-<time>`, never deleted, and a fresh refresh runs. Until
then each refresh warns that a rebuild is waiting (`warnings.history`).

The cost: the whole history becomes simulated, built with today's company list;
live days are no longer live. Theme IDs, titles (one Claude call each) and the
forward-test log start again. It takes hours and a lot of memory.

## Watching a long run

Every printed line starts with elapsed time and memory, for example
`[1:42:10 | memory 9.6 GB, peak 10.8 GB]   Text clustering: 61/120, about 0:48:00 left`.
The time-left estimate tends to run short early on. From a second Terminal
window, `uv run themegraph monitor progress` prints the stage, the position,
memory now and the peak so far; it starts nothing. If the run was killed it says
"Stopped without finishing".

## Scheduling

On the Mac, one script installs a job that runs the refresh every weekday:

```bash
scripts/install_schedule.sh            # weekdays at 19:00 local time
scripts/install_schedule.sh 21 30      # weekdays at 21:30
scripts/install_schedule.sh remove
```

Choose a time an hour or two after the US market close. The job reads
`~/.themegraph.env` and appends to `logs/refresh.log`. If the Mac is asleep, it
runs when the Mac next wakes.

### Sharing the site

The site is a folder of static files with no login of its own: anyone who can
reach the address can read everything in it. For a small beta, put it behind
something that asks who the visitor is. Any of these works with the folder as it
is; none is set up by this repository:

- a static host with access control in front (for example Cloudflare Pages with
  Access, or Netlify with password protection): invited emails or one password;
- a private network between your devices and your friends' (for example
  Tailscale) with `uv run themegraph monitor serve` on your machine;
- sending the folder as a zip, to be opened with
  `python3 -m http.server` in it.

**Recommended for the beta: a static host with invited-email access in front.**
It behaves like the public site will, on phones as well, and nobody uninvited
can open it. In outline, with Cloudflare (follow its current documentation for
the exact screens):

1. Create a Pages project by direct upload and upload the `site-tech-v2/` folder.
2. In Zero Trust, add an Access application for the project's address with a
   policy that allows the email addresses you invite. Visitors get a one-time
   code by email.
3. Open the address in a private window: it should ask for an email before
   showing anything. Check the project's other addresses (preview links) are
   covered by the same policy.
4. After each refresh, upload the folder again.

Going public later is removing the Access application; nothing in the site
changes.

Upload the whole `site-tech-v2/` folder after each refresh, including a failed
one, so that visitors see the failure notice beside the last good release. The
pages ask search engines not to index them, which is a request and not a lock.

**Transcript text.** Passages from earnings-call transcripts come from a
commercial data provider. If its terms do not allow showing them to other
people, set this in the profile's `monitor.yaml` and republish:

```yaml
site:
  transcript_excerpts: false
```

Transcript passages then carry company, date and speaker role and no words;
filing and company-site passages are unchanged. Nothing stored is altered.
Earlier releases in the site folder still hold the text, so publishing with the
text withheld removes them and keeps only the new release. Titles and summaries
are still written from all passages.

## When something goes wrong

Start with `<site>/data/status.json`. The fields to read:

| Field | Meaning |
|---|---|
| `ok` | `false` if any required stage failed or was skipped |
| `errors`, `skipped` | Which stage failed and why; which stages did not run because of it |
| `warnings` | Optional parts that failed: `labels`, `group_names`, `relations`, `macro`, `history` |
| `last_attempt` | Each stage's detail and seconds; the prices stage names symbols that returned nothing |
| `published_release`, `data_as_of` | The release on the site, and the dates prices, documents and themes run to |
| `stale`, `price_gaps` | Prices or documents that are out of date, and the symbols behind |
| `pending_snapshots`, `late_documents` | Month-ends waiting for a document download; documents that arrived too late for theirs |
| `metrics` | Total seconds, `peak_total_mb`, `peak_mb_by_stage`, and counts of provider requests |

**A refresh failed.** The previous release is still on the site. Read `errors`,
fix the cause and run it again. A missing key is reported by name, for example
"FMP_API_KEY is not set". If themes lag behind prices, read `pending_snapshots`
and run `uv run themegraph monitor refresh --documents`.

**The site looks unchanged after a code update.** The site's page files are
copied into `<site>` only when a refresh publishes a release. Run
`uv run themegraph monitor refresh --no-ingest`, then hard-refresh the browser
(Cmd+Shift+R). Methodology and data → Freshness shows "Built by code": the commit
that built the release, to compare with `git rev-parse --short HEAD`. If it is still unchanged, the program may have been installed as
a fixed copy rather than from this folder: run `uv sync` and refresh again.

**Titles are still keywords.** Either `ANTHROPIC_API_KEY` was not in the
environment where the refresh ran (`warnings.labels` says so; for the scheduled
job it must be in `~/.themegraph.env` with `export`), or Claude judged the
theme's passages unclear: those themes keep their keywords and are not asked
again. `uv run themegraph monitor titles --count` shows both numbers.

**Macro tables are unavailable.** They need the macro series, which arrive with
prices; `warnings.macro` reports a failed download. A month with no published
inflation (CPI) figure counts as no change, and a short CPI history from the
provider is replaced from FRED. A factor still too short is left out and named
on the page; the others are shown. Macro never blocks a release.

**A rebuild failed.** The command puts the previous monitor back and moves the
failed attempt to `monitor_state-tech-v2.failed-<time>` and
`site-tech-v2.failed-<time>`. If it prints "RECOVERY WAS NOT COMPLETE", it lists
which folder to rename; nothing has been deleted. If the process was killed
outright, nothing is put back: move the half-built folders away and rename the
two `.archive-<time>` folders to their original names.

**The Mac ran out of memory.** The run is killed and `monitor progress` says it
stopped. An ordinary refresh loses nothing: the last release stays current.
Close other applications and run it again; text already embedded is not paid
for twice. For a rebuild, see above. The last full build (127 companies) peaked
near 11 GB; a ten-year build of 154 has not been measured here.

### Do status changes last?

The status changes as soon as the three-month comparison crosses a line, so one unusual month
can move it twice. `uv run themegraph monitor flips` writes `<state>/status_flips.md`: every
change between stable, strengthening and cooling since each theme was published, how long it
held, and whether it reversed within three month-ends. Beside it the report replays a
**shadow rule** (a change is shown only once the same status has been computed at two
month-ends running) and says, change by change, whether that rule would have shown it a month
late or never shown it. The shadow rule is not in use: the report is computed from the
status history each time, stores nothing and changes no status. Changes are judged by
whether the status lasted, never by basket returns, and almost all of the record is
simulated. `monitor bundle` includes it. The median months held is the true median (the
mean of the two middle values when the count is even); reports written before 11 Dec 2026
used the upper of the two, so their median can read higher on the same data. A change made
at the go-live moment counts as live.

Many changes happen at a month-end where the theme was not found at all (its share is
zero, which is what moves the comparison). Such a month has no passages, so the share of
filing text **at the change** is unknown and is left unknown. The report records, under a
separate name, the mix at the last earlier month-end where the theme was found, with that
month and its age in month-ends, and summarises those changes in their own rows ("theme not
found; ... when last found"). A later month is never read back into an earlier change.

### "Documents downloaded late"

A document was public in an earlier month's window but was downloaded only after that
month-end had been processed. Processed months are never rebuilt, so they were measured
without it; it counts only in later month-ends whose window still reaches back to it. The
notice gives two numbers: distinct documents, and month-end counts (a document is counted once
for every month-end whose window held it). To see how much that matters:

```
uv run themegraph monitor late
```

It reads only what is stored (no download, no model) and writes
`<state>/late_documents.md`: the distinct documents, their share of each month's text and of
each company's own text, and the themes where the company's passage count rose once they
arrived. The report describes; it does not attribute. Processed month-ends are append-only and
are not rewritten, and a rise in a company's passage count after its late documents arrived
is not shown to be caused by them: that month's newly published documents count too.

### Is the output good enough to build on?

Every refresh writes `<state>/quality.md` (and `quality.json`): a review queue. It lists
active themes that match a stated pattern, for a person to read: shown under keywords (a
title was attempted and the subject judged unclear, or no title attempted yet),
filing-heavy, possible overlaps, recent status reversals, one-company themes, and themes
whose latest month could not be observed. Themes on more than one list come first, with
the reasons side by side. It also lists, company by company, which listed companies lack
a kind of document in the current window or have a short filing history, and what failed
in the last run. An item on a list is not an error, and there is no score. The
definitions and cut-offs are printed in the report; they choose what is listed and are not
rules of the monitor. The same source coverage is published with the release and shown on
the site's method page, on the affected companies and on the themes that hold them. To
write the report without a refresh:

```
uv run themegraph monitor quality
```

To hand the output to a reviewer, `uv run themegraph monitor bundle` writes the scorecard and
then packs it into `<state>/review_bundle.zip` with every published theme's title, status and
monthly measures, the last run's status and the coverage and late-document reports. The
bundle holds no document text.

### A company "appears to have stopped trading"

The refresh found that a covered company has had no price for more than the stale limit and
that an SEC filing or the price provider says its listing ended. The warning names the filing.
Baskets holding it stay at its last close until its terms are recorded:

1. Open the linked filing (usually a Form 8-K, item 2.01) and read what one share became:
   how many shares of the acquirer and how much cash.
2. In the coverage list (`config/universe.yaml`, or `config/tech_v2/universe.yaml` for the
   companies added there), add `delisted: <closing date>` and
   `successor: {symbol: <acquirer>, shares: <ratio>, cash: <dollars>, source: "<filing link>"}`
   to the company's line, and a dated line under `changes`. The Qorvo entry is the pattern.
3. Refresh. From the closing date the holding is valued as what its shareholders received.

If nothing explains the gap, the warning says so: it may be a halt or a provider problem, and
no record should be added.

## Command reference

"Paid" means the command can make charged or metered calls: FMP downloads,
Voyage embeddings for text not yet embedded, or Claude calls. Downloads and
embeddings are cached. Every `monitor` command takes `--profile`, `--state` and
`--site`; `uv run themegraph <command> --help` lists every option. The read-only
reports stop with "no monitor state at ..." when `--state` names a folder that does
not exist, so a mistyped path is not reported on as an empty monitor; `--out` creates
its folder. `--no-ingest` and `--documents` together are refused, because
`--documents` forces a download. The last four
rows are the earlier research study ([DESIGN.md](DESIGN.md)), not the monitor.

| Command | What it does | Paid |
|---|---|---|
| `monitor refresh` | Update prices, documents when due, themes, titles, baskets; publish | Yes: FMP, Voyage, Claude |
| `monitor refresh --no-ingest` | Recompute and publish from stored data | Claude for waiting titles and pairs; Voyage only if a month-end is processed |
| `monitor refresh --no-ingest --no-claude` | The same with no Claude calls: stored titles and readings are kept, anything waiting stays waiting | Voyage only if a month-end is processed |
| `monitor refresh --fixtures --as-of DATE` | The same on synthetic sample data | No |
| `monitor serve` | Show the site at `http://127.0.0.1:8780/` (`--port`) | No |
| `monitor progress` | Where a running refresh or rebuild is, and its memory | No |
| `monitor titles` | Write waiting titles (`--count`, `--limit N`) | Yes: Claude (`--count`: no) |
| `monitor relations` | Read waiting company pairs (`--count`, `--limit N`) | Yes: Claude (`--count`: no) |
| `monitor late` | Write `<state>/late_documents.md`: how much late-downloaded documents matter | No |
| `monitor quality` | Write `<state>/quality.md`: counts of weaknesses in the current output | No |
| `monitor flips` | Write `<state>/status_flips.md`: every status change, whether it lasted, and what a two-month-end rule would have done | No |
| `monitor bundle` | Write `<state>/review_bundle.zip`: themes, measures, scorecard and run status, no document text | No |
| `monitor feed`, `monitor review` | Write `<state>/themes_feed.md`; write `<state>/review.md` (similar themes, families, tone) | No |
| `monitor forward` | Write `<state>/forward_tests.md`: progress of the three forward tests. `--read NAME` reads one result, once, and is refused before 20 events are complete | No |
| `monitor rebuild` | Print the rebuild plan; with `--confirm`, rebuild. `--no-claude` makes no Claude call (titles and pairs stay waiting) | With `--confirm`: FMP, Voyage, Claude (not with `--no-claude`) |
| `monitor compare` | Compare this monitor with another profile (`--against`, default `semis`) | No |
| `ingest fmp-prices`, `fmp-macro`, `fmp-transcripts` | Download one source by hand | Yes: FMP |
| `ingest edgar`, `ingest ir` | SEC filings; listed company IR documents (`--symbols`) | No |
| `coverage`, `demo` | Table of stored data per company; research pipeline on synthetic data, into `runs/demo/` | No |
| `run`, `topics`, `forward predict` | Research runs on stored data | Voyage, for text not yet embedded |
| `forward outcomes`, `report`, `adjudicate`, `questions`, `compare`, `freeze`, `labels` | Research bookkeeping on existing runs | No |
| `review RUN...` | Local page for reviewing research candidates | Claude, if a key is set |
