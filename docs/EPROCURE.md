# eProcure registry extractor (`src/eprocure.py`)

Pulls Cal eProcure's **SB/DVBE certified-supplier registry** from the public
search on [`caleprocure.ca.gov`](https://caleprocure.ca.gov) into a standalone
store — its own `data/eprocure.db` + a CSV. The extractor is a distinct data
source (state certifications: Micro/Small Business, DVBE, NVSA, NP), not
another SCPRS stage. A follow-up folds it into the warehouse as an **optional
side input** joined to suppliers by normalized name, like CMAS.

## Recon map (2026-07-23) — why it's a browser scrape

caleprocure.ca.gov is an **InFlight NLX** overlay on the same PeopleSoft
instance SCPRS runs on (`suppliers.fiscal.ca.gov`, portal `psfpd1/SUPPLIER/ERP`).
The overlay routes were probed and are not drivable without a browser:

| Route | Result |
|---|---|
| `caleprocure.ca.gov` page URLs (`/pages/...`) | HTML shells only; all data is fetched client-side. Curl's default UA gets **403** (WAF) — a browser UA is required even for shells. |
| InFlight relay (`/pages/ps-relay.aspx`, `/nlx3/psc/...`) | GET → empty shell / WebLogic 404. The relay's JSON capture protocol exists (`app.min.js`) but is session-bound and obfuscated. |
| Raw PeopleSoft ICAJAX POSTs | **Black-holed by the WAF at the TLS layer** for non-browser clients (curl: schannel reset; httpx: read-timeout). GETs pass, POSTs don't. |
| **Headless Playwright on `suppliers.fiscal.ca.gov`** | **Works, anonymously** — same mechanism as `src/scprs.py`. This is what the extractor uses. |

WAF etiquette: pace requests, reuse one browser context, and expect 403s if
you burst direct-link URLs (`...GBL?...&BUSINESS_UNIT=X&AUC_ID=Y`) headlessly.

## The flow (all anonymous — no login, no secret)

Component: `ZZ_PO.ZZ_PUBSRCH.GBL` ("Search Certified Firms").

1. `GET` the component → the search form. Six certification-type checkboxes
   (`ZZ_PUBSRCH1_WRK_FLAG1$0..5`): MB, SB, SB-PW, DVBE, NVSA, NP.
2. Check **all six**, verify each actually committed (silently-unchecked boxes
   would narrow the search — same failure family as SCPRS's date fields), then
   search. The result banner (class `PSGRIDCOUNTER`) reads literally
   `"1-10 of 21450"` — **not** the SCPRS grid's `"1 to 200 of 206"`; formats
   are verified against live text, never assumed (#49).
3. Click **Download-to-file** (`ZZ_PUBSRCH1_WRK_DOWNLOAD_TO_FILE`) → a
   PeopleSoft ".xls" that is really an HTML table
   (`Certification_Information_*.xls`, ~27 MB), cleaned at load time.

**The export is trustworthy** — unlike SCPRS's "Download Detail Information"
(which drops line-item dollars and is deliberately unused), this one was
reconciled field-by-field against the site's own result grid during recon
(10/10 rows, 8 fields each). It also carries *more* than the grid shows:
UNSPSC codes, keywords, NAICS, service-area counties, license classes,
industry types, and demographic fields.

## Grain and completeness

One row per **certification track**: a firm holding both SB(Micro) and DVBE
appears once per track — same `Certification ID`, different type and dates
(22,558 rows / 21,446 firms at recon). The banner counts distinct firms, so
completeness is judged on **unique Certification IDs vs the banner total**
with a 1% tolerance for live churn (recon saw a delta of 4 in 21,450);
anything short raises instead of writing — a partial export must never look
like a finished run.

## Commands

```bash
python -m src.eprocure extract-registry           # -> data/eprocure.db + CSV
python -m src.eprocure extract-registry --show    # headed browser (debug)
```

`data/eprocure.db` holds `registry` (32 export columns + `normalized_name`,
computed with `supplier_master.normalize_name` so certifications attach to the
canonical vendor entity downstream) and `extract_meta` (extraction timestamp,
banner total, row/firm counts). Full idempotent refresh — rerun any time.

## CI refresh

`.github/workflows/eprocure-refresh.yml` (weekly cron, offset from the enrich
and CMAS slots; shares the `scprs-operational-writer` concurrency group)
extracts and publishes `eprocure.db` to the private operational dataset via
`python -m src.data_sync publish-eprocure`. Gates, in order:

1. **In-extractor completeness check** — unique firms ≥ 99% of the site's own
   banner total, else the run fails before writing.
2. **Event carry-forward** — the events step may fail without discarding the
   registry. Any slice this run did not bank (failed every try or budget-skipped),
   or that shrank below its floor against the published copy (90% Historical,
   50% Posted), is replaced by the published copy (`carry_forward_events`), its
   `extracted_at` still showing its true age. The floor catches a retry that
   read the wrong result set, which the banner check can't: on 2026-11-10 the
   Historical 2025 retry wrote 385 rows against a banner of 385 (it held 5,616
   the week before; 385 was that run's Posted count). Fail-closed: if a slice
   is missing and the published store can't be fetched, nothing publishes.
3. **Shrink gate** — the new store must hold ≥ 90% of the previously
   *published* rows (first publish passes on > 0), catching a search that
   silently covered a subset.
4. **Upload-on-success** — publish only runs when the gates pass. A run that
   carried slices forward still publishes, then **ends red** naming them, so
   triage opens an issue and the pipeline monitor doesn't count it as a success.

Failures open a triage issue (`src/triage.py` hints under
"eProcure registry refresh"). Every browser failure (registry search, each
event-slice attempt, retried or not) captures what the page showed — screenshot,
page HTML, in-flight and failed requests, console errors — via
`src/failure_evidence.py`; the issue quotes the digest and links the
`failure-evidence-*` run artifact. Each slice also logs the site's own status
mix, so a slice holding another search's results is visible in the log.

**Daily Posted refresh.** `.github/workflows/eprocure-solicitations.yml` keeps
the vendor app's open solicitations current between weekly runs. It fetches the
*published* `eprocure.db` (fail-closed: a fresh runner has no store, and a
Posted-only file would wipe the registry), runs `extract-events --posted-only`,
and publishes only if (a) the registry and every Historical slice are
byte-identical to the fetched store and (b) Posted holds ≥ 50% of the previous
Posted count (open solicitations churn daily, so the 90% floor would
false-alarm). The next warehouse refresh carries it into `opportunities.json`.
The pipeline monitor alerts if it hasn't succeeded in 57h.

## Warehouse fold

**Shipped.** The warehouse ingests `data/eprocure.db` as an optional side input
(CMAS pattern): `bronze_eprocure` (certification-record grain; contact PII and
owner demographics deliberately not landed), canonical-supplier match by
normalized name, marts `gold_eprocure_certification` +
`gold_supplier_certification`. Absent the file, the build is a clean no-op.
See `docs/WAREHOUSE.md`.

The CSCR events fold is likewise shipped: `bronze_eprocure_events` (grid-row
grain; raw display strings and slice lineage stay here), deduped to
`(department_name, event_id)` in `gold_eprocure_event` (completed capture wins
over live), business unit matched by exact FI$Cal department name where
unambiguous. Marts: `gold_eprocure_posted_opportunity` (live solicitations +
bid close dates) and `gold_eprocure_event_demand` (department × year
solicitation volume with SB-only/DVBE-only set-aside counts). A registry-only
`eprocure.db` from before `extract-events` still builds cleanly.

## CSCR events (lean slices)

**Gate verdict (probed 2026-07-24): event details carry NO award/result data.**
8/8 sampled Historical event pages hold only solicitation metadata
(description, dates, buyer contact, UNSPSC, license types, attachments); no
award search surface or status filter exists; award notices appear only as
unstructured separate events ("Notification of Intent to Award" titles) or PDF
attachments. Scope is therefore **solicitation metadata**, and only the lean
slices: the live **Posted** events plus the **current and two prior Historical
years** (`default_event_years`). The 2015+ deep archive is a deliberate
non-goal until something needs it.

```bash
python -m src.eprocure extract-events                    # Posted + recent years
python -m src.eprocure extract-events --years 2023 2024  # explicit years
python -m src.eprocure extract-events --budget-minutes 35
python -m src.eprocure extract-events --posted-only      # Posted only (daily job)
```

Mechanism (recon 2026-07-24) — the overlay, not the PeopleSoft host:

- Cold direct hits on `suppliers.fiscal.ca.gov/...AUC_MANAGE_BIDS.AUC_RESP_INQ_AUC.GBL`
  get **TLS-black-holed by IP** (observed live mid-probe). The extractor drives
  the `caleprocure.ca.gov` overlay (`pages/Events-BS3/event-search.aspx`),
  which proxies the same component through its `/nlx3` relay.
- Headless Chromium's default `HeadlessChrome` UA gets a WAF **403**; a normal
  Chrome UA is set on the context.
- The overlay clones the hidden PeopleSoft DOM into a visible table — every id
  exists twice, so only `:visible` elements are driven; grid cells are read by
  their stable `data-if-label` attributes.
- The result banner is a **third** live format, `"Showing Results 1-50 of
  5702"` (see #49). Posted renders in one page; Historical chunks at 50 rows
  and is paginated with the pager (Next / Previous / Last; View All is never
  offered). The grid's Download button never produces a file (verified twice
  at 240s). Last shows a **full** window that ends at the total (`5567-5616 of
  5616`), so windows read backwards from Last don't line up with Next's
  (`5601-5616`).
- Event names carry set-aside markers (`**SB Only**`, `*DVBE Only*`,
  `**Certified SB, including MB, SB-PW, or a DVBE Only**`, `*SB/DVBE ONLY*`,
  `**Small Business Bidders ONLY**`). `eprocure.set_aside_flags` reads the
  clause before each "ONLY": SB groups only (SB, MB, SB-PW, small business) ->
  `sb_only`; DVBE only -> `dvbe_only`; both -> `sb_or_dvbe` (open to either,
  so neither "only" flag). Restricting procedure names count too (2026-11):
  "SB Option" / "Small Business Option" -> `sb_only`, "DVBE Option" -> `dvbe_only`,
  "SB/DVBE Option" -> `sb_or_dvbe` (State Contracting Manual 14.05.3), and
  Caltrans "SB Minor B" -> `sb_only` (its Minor B program is certified small
  businesses only); on 2026-11-15 these were 8 of 376 open bids, previously
  unflagged. Until 2026-10 a substring test for "DVBE ONLY"
  tagged ~258 SB-or-DVBE events as DVBE-only and missed ~111 SB-only phrasings;
  the warehouse re-derives the flags from the event name at ingest, so stored
  rows are corrected without a re-scrape.
- The Posted grid has **no Published Date column** (Historical adds it), so
  `published_date` is NULL on every `posted` row — source truth, not a bug.
- **Overlay resets** (diagnosed 2026-12-18). The relay sits behind an AWS load
  balancer (`AWSALB` cookies) and now and then answers with the component's
  **default page**: Posted, no Year select, row 1, as if the session's search
  never happened. Those answers take ~5 s, the same as building the component
  on a cold page load, where a healthy round trip takes 0.3-1 s. A reset can
  hit any request: choosing Historical, the year, the search or a page turn.
  Every weekly refresh failure from 2026-11-10 to 12-16 (5 of the 10 runs
  since 10-20) shows it: the 12-16 run lost 5 of 6 Historical attempts, and
  a live probe saw 2 resets in ~27 requests. Earlier runs mistook it for slowness. Before the
  fix, each reset either timed out waiting for a Next button or Year select
  that would never appear, or was read as the year itself.
- The page **opens with the Posted list rendered**, so a Historical search's
  first window must be a new render. Reading that list as the year is how
  2026-11-24 and 12-08 "completed" every Historical year with that run's
  Posted count (357, 353); the carry-forward floor caught both.
- How `_read_slice` copes. Each control waits for its relay answer and then
  checks the form, instead of sleeping a fixed time: the old fixed 4 s wait
  checked the form before a ~5 s reset answer had landed. A form or grid that
  reverts to Posted is a reset. Rows are banked **by position**, and a reset
  resumes in a new session from whichever end is nearer the unread gap: Next
  from row 1, or Last then Previous. Restarting from the top re-crosses every
  page already read, and each turn is another chance of a reset. Where two
  reads overlap they must hold the same event, and a changed total starts the
  slice over. Up to 12 resets per slice, and none after the run budget is
  spent. In a simulation at ~2% of requests (the rate that fits the record),
  resuming from the nearer end read a 113-page year in full in 99.9% of
  trials; restarting from the top with one retry, about 1 in 5.
- A page turn occasionally sticks: the final 1-row page of a Historical year,
  or a mid-walk pager that never renders. It gets one re-click; a stuck turn
  within the >=99% tolerance keeps the slice, otherwise it resumes like a
  reset. A slice that still fails is retried at the back of the queue, up to
  3 tries in all, before it can fail the run.
- A **dropped connection** (`net::ERR_CONNECTION_TIMED_OUT` ended the
  2026-12-29 re-run on its first page) is retried up to 3 times, stopping after
  ~3 minutes, for the registry and for each event session.

Store semantics: `events` holds **exactly the slices of the latest run**
(idempotent per-slice replace; a year outside `--years` ages out on the next
run). Each slice gates on >=99% of the site's own banner total before writing;
`--budget-minutes` stops cleanly *between* slices, so a banked slice is always
complete. `events_meta` records per-slice banner totals. The
`eprocure-refresh` workflow extracts events after the registry and the shrink
gate covers both tables. One exception to "exactly the latest run": a slice in
the run's window that did not refresh is carried forward from the published
store (see **CI refresh**), so its rows can be a week or more older than the
rest — read `events_meta.extracted_at` per slice, never one run timestamp.

## Bid detail pages

Each open bid's detail page carries what the event grid doesn't. Per bid:

- **Type of work:** UNSPSC codes, each with its description.
- **Contractor license classes:** CSLB classes such as `B` or `C-15`.
- **Service-area counties.**
- **A pre-bid conference:** Mandatory / Non Mandatory, with date, time,
  location and comments. Some say attendance is required to bid.
- **The rest:** the description, the published date (the Posted grid has
  none), the event version and Format/Type ("Sell Event / RFx").

`python -m src.eprocure extract-details [--budget-minutes N] [--limit N]`
reads them into `event_details` and three child tables
(`event_detail_unspsc`, `event_detail_licenses`,
`event_detail_service_areas`), one row per code, class or county. Bids no
department code would load for are recorded in `event_detail_misses` and
retried after 7 days.

Mechanism (recon 2026-11-15, all verified live):

- **Direct link works headless.**
  `https://caleprocure.ca.gov/event/{business unit}/{event id}` loads with
  the normal Chrome UA (HeadlessChrome gets the WAF 403). It 302s to
  `pages/Events-BS3/event-details.aspx?…&BUSINESS_UNIT=…`. A wrong unit or id
  lands on `pages/error.aspx` ("Oops!"), so a candidate unit is tested against
  the site itself.
- **Stable field labels.** Fields render under stable `data-if-label`s
  (`eventId`, `unspscClassification`, `contractorTblType`,
  `serviceAreaCounty`, `conferenceText`, …).
- **Speed.** Pages render in 1.5–4 s, and one context serves many in
  sequence. All ~376 Posted bids take under 10 minutes.
- **Department codes.** The grid carries no business unit, and a grid row
  doesn't navigate when clicked headless. So candidates come from
  `references/departments.csv` by exact name, and every unit a name maps to
  is tried, because some names map to several: Franchise Tax Board
  1730/7730, Department of Education 6100/6110, Resources Recycling &
  Recovery 3500/3970. `references/eprocure_department_aliases.csv` covers
  eProcure spellings with no FI$Cal match: California Military Department →
  8940, Covered California → 4800, Bus & Consumer Services Agency →
  0515/1000. The unit that loaded is stored on the read, and the warehouse
  can use it where the name match is ambiguous or absent. DAAs have no FI$Cal
  unit and stay unread.
- **No buyer contact.** Name, phone and email are on the page but never
  stored (public slice, same as CMAS).

Contract:

- **Idempotent per bid:** one transaction replaces that bid's rows.
- **Order:** never-read bids first, then the oldest reads.
- **Budget:** `--budget-minutes` stops cleanly between pages (exit 0,
  `complete: False`).
- **Failure stop:** 8 page loads in a row failing raises (the site or WAF
  refusing us), and failure evidence is captured per failed page.

Workflows:

- **Daily (`eprocure-solicitations.yml`).** Reads detail pages after the
  Posted slice, with a 25-minute budget and `continue-on-error`. The gate
  refuses to publish if a read for a still-open bid disappeared. The last
  step fails the run if reading failed: the Posted slice and banked reads
  are still published.
- **Weekly (`eprocure-refresh.yml`).** Rebuilds `eprocure.db` from empty, so
  its carry step copies the published reads for bids still open
  (`carry_forward_event_details`).

## Follow-ups (tracked, not in this change)

- **Deep Historical archive (2015+)**: would need fetch-then-mutate publishes
  (compare-and-swap via `parent_commit`) so old slices accumulate instead of
  aging out; deferred until an analysis needs it.
