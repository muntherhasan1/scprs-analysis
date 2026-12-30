# Vendor web app — static JSON export

`src/app_export.py` writes the data behind **Contract Lens**, the vendor/small-business
web app: a static site that reads precomputed JSON, so the front end never sums,
dedupes or joins. The field-level spec (schema v1) is the "Data contract" tab of
the product brief (Claude Doc, linked from the PR that added this module).

```bash
python -m src.warehouse serve-export          # the export reads the slim serve DB
python -m src.app_export                      # -> data/app/
python -m src.app_export --today 2026-07-25   # pin "open" solicitations to a snapshot date
```

| File | Contents |
| --- | --- |
| `meta.json` | freshness dates (`contracts_as_of`, `opportunities_as_of`, …) and coverage counts the UI shows beside totals; `coverage.note` (one sentence to show beside every total), `coverage.total_value` (everything registered) less `coverage.non_procurement_value` (class X) and `coverage.quarantined_value` (class Q) equals the overview's headline; all three cover every loaded year since 2026-12 (the last two used to start at FY2021-22). `coverage.documents` splits the same way into `procurement_documents` (the overview's contract count; `procurement_value` is its value), `non_procurement_documents` and `quarantined_documents`; `explore.beta` |
| `opportunities.json` | posted solicitations closing on/after the export date, soonest first. `eprocure_url` is the bid's Cal eProcure page, `https://caleprocure.ca.gov/event/{business_unit}/{event_id}` (confirmed in a browser 2026-11-15 across 8 departments and every ID shape then posted); null when the department name matched no business unit (since 2026-11 the unit eProcure confirmed on the bid's detail page counts too). From each bid's detail page (`eprocure extract-details`; `details_read` false and the fields empty until it's read; `bid_close_time`, such as "5:00 PM" Pacific, comes from the bid list instead and is null when the list gives no hour): `categories` (product-category keys from its UNSPSC codes), `work_types` (each code's class name, spelled out: "Floor laying", "Pest control"), `unspsc` [`code`, `description`], `licenses` [`code`, `description`] (CSLB classes), `service_area` (counties), `prebid_conference` (`mandatory`, `date`, `time`, `location`, `comments`; null when N/A), `published_date`, `amended` (event version > 1), `description` (first 600 characters), `bid_type` (IFB / RFP / RFQ / RFO / RFI from the title's own token; `RFQUAL` = Request for Qualifications when the title says "qualifications" or an RFQ was posted in eProcure's "Request For Information" format, as UC does; RFI from that format when the title has no token; null otherwise) and `is_information_request` (posted in that format: market research, pre-solicitation or prequalification, not a priced bid). `unspsc_families` / `unspsc_classes` (4- and 6-digit codes, for the type-of-work tree). Top level: `details_read_count`, and `facets` with `type_of_work_tree` (category → UNSPSC family → class, each `key`, `label`, `bid_count`; names spelled out from eProcure's abbreviations, the most common wording per code, sentence case with acronyms kept) and bid counts per category, work type, license class, county and bid type plus `mandatory_prebid_count`, so the app never counts. Bid text (`event_name`, `description`, pre-bid `location` and `comments`) has the "¿" PeopleSoft stores for curly quotes, apostrophes and dashes replaced by the obvious character (`restore_lost_punctuation`: "DIR¿s" → "DIR's", "Services ¿ Southern California" → a dash); department names (a join key) and SCPRS contract titles (where "¿" also stands for ™, ½ or µ) keep it. Department `open_opportunities` rows carry the same fields |
| `departments/index.json` | one row per business unit, loaded first by value |
| `departments/{bu}.json` | spend by fiscal year, acquisition mix, top canonical suppliers, canonical HHI, solicitation history, open solicitations. Since 2026-10-31 every total, share and ranking is **procurement only** (`gold_procurement`: award class X — interagency, assistance, leases, reviewed pass-throughs — excluded) and `non_procurement` reports what was set aside; `competitive_share_pct` / `leveraged_share_pct` / `noncompetitive_share_pct` are classes C / L / N over C+L+N (State Contracting Manual codes; Fair and Reasonable is N); each `acquisition_mix` row carries `award_class`, and its `competitive_flag` is derived from it (`Competitive` / `Leveraged` / `Non-Competitive` / `Other`). Supplier pages and insight pages are procurement only as well. The export stops, leaving the previous files in place, if any headline (overview, insight, department or supplier page, or the `meta.json` coverage figures) is off a complete breakdown shown with it by more than 1% or $1M, whichever is smaller (`check_headlines`), or if a figure shown on two pages differs (`check_counts`, see *The numbers gate* below). `market_concentration` has a row for every acquisition type; `supplier_count` and `market_value` include net-credit and $0 suppliers, so they add up to `acquisition_mix`, while `hhi` and `top_supplier_pct` are over positive values (null when there are none). |
| `suppliers/index.json` | one row per canonical supplier (search) |
| `suppliers/shard-{NN}.json` | supplier pages keyed by `canonical_id`; `NN` = its last two digits, `xx` for non-numeric ids. `profile.total_value` / `document_count` / `department_count` are procurement only (since 2026-12; they used to count everything registered), and `non_procurement` (class X) and `quarantined` (class Q) give the `document_count` and `total_value` left out. Each `recent_contracts` row carries `title` (SCPRS first-item title), `end_date` (term end; null when SCPRS lists none) and `department_name` beside `business_unit`; `title`/`end_date` are null when the serve DB predates them |
| `insights/overview.json` | the dashboard home: headline counts, spend by fiscal year (with `department_count` reporting each year), top departments and companies (`company_count`: companies with at least one procurement contract), acquisition / size / category mixes, solicitations closing soon |
| `insights/{acquisition,size,category}/{key}.json` | one page per vector value: totals, trend, top departments and suppliers, concentration, plus a cross-mix (size mix, acquisition mix, or top UNSPSC commodities). Trend rows carry `partial` (warehouse window, as on the overview) and `department_count` (departments reporting that year); each top supplier carries `by_fiscal_year` (`fiscal_year`, `total_value`, `share_pct` of that year's page total) so the UI can show who is gaining share — only the years that supplier has contracts in; `share_pct` is null when the year's page total is $0 or net credits (every year of the `$0 or adjustment` size page); the listed suppliers are the top 25, so their shares sum to 100 only when `top_suppliers_total_count` ≤ 25 |
| `recompetes.json` | contracts ending soon: **Active** procurement contracts (`gold_procurement`) of `min_value` ($100K) or more, Encumbrance Only funding records excluded, whose `end_date` falls in `window_from`–`window_to` (the export date + 365 days), soonest first. Each item: department, `purchase_document`, `title`, incumbent (`canonical_id`, `canonical_name`, `supplier_kind`, certification/CMAS flags), `acquisition_type`, `award_class`, `start_date`, `end_date`, `grand_total`. `active_contract_count` / `end_date_coverage_pct` say how many comparable active contracts list an end date at all (about a third of all contracts do, 2026-11), and `note` says a contract can be extended instead of rebid. `supplier_kind` is `public_agency` for a county, city, district or federal body (by name, `src/public_bodies.py`; since 2026-12, everywhere the field appears). `award_family` is the award method's family. `rebid` (`src/rebids.py`) is null outside `reviewed_departments`, the departments whose 20 largest contracts were checked by hand (`tests/fixtures/rebid_review.json`); else `status` (`to_watch`, `likely_replaced`, `one_time`, `public_agency`, `unnamed`), `route` (`bid`, `sb_dvbe`, `agreement`, `noncompetitive`, `unknown`: how it was bought last time), `follow_on` (a later contract with the same supplier for what reads as the same work: inferred, SCPRS links none), `open_bid` (an open bid that reads as the same work) and `budget_note` (a named budget item from `references/budget_notes.csv`: background, not a forecast. Department budget totals tracked contract totals no better than chance, 43 of 84 year-over-year moves, 2026-12). Absent when the serve DB predates `end_date` |
| `search.json` | small index (~60 KB) over departments (with aliases) and every vector value; suppliers stay in the lazy `suppliers/index.json` |
| `cmas/agreements.json` | the CMAS tab: every CMAS agreement (~2,500, ~1.8 MB — lazy-load on the tab), each with derived `status` (active/expired vs the export date), `enterprise_type` + `small_business`/`dvbe`, `product_service_codes`, code-family `categories`, authorized `brands` (from `BRAND-*` codes), city/state, and a `supplier` link (`canonical_id`, `shard`) when the holder also has SCPRS contracts (~40%); `facets` gives value/count lists for status, enterprise type, state, category and brand. Filtering and search are client-side. Contact name/email and company website are excluded (public slice). Absent when the build had no `cmas.db`. `meta.cmas_as_of` is the extraction date (null for a store extracted before 2026-10-31). |
| `explore/cube.json` | **Explore (beta)**: a columnar cross-filter cube over every loaded year (from FY2021-22 only, until 2026-12-30) — one row per fiscal year × department × acquisition type × size band × award family (`columns.*` arrays line up by index; `count`, `value` in dollars), with `dimensions` holding the labels. Contracts with no start date sit under a last `fiscal_year` entry whose `value` is null. Each family carries its `award_class`: C competitive, L leveraged agreement, N non-competitive, X not procurement (interagency, subvention, leases, reviewed pass-throughs), U unknown — from the governed `references/award_methods.csv` (SCM code lists 14-01/15-01/16-01). The page excludes X from totals by default. ~460 KB. |
| `explore/contracts/{bu}.json` | Explore's contract list for one loaded department: every contract of $100K or more (`contracts_listed_from`), largest first, with `title` (SCPRS first-item title), canonical company + `shard` (link to the supplier page), value, start date, `end_date` (null: none listed in SCPRS; absent when the serve DB predates it), fiscal year, acquisition type, raw `award_method`, `scm_code`, `family` (index into the cube's families), status, `line_count`, and `flag` for reviewed outliers (`references/contract_flags.csv`). Load only for departments in view; up to ~4 MB. |

Insight vectors:

- **Acquisition type** rolls any glued sub-type (`NON-IT Services_Expert Witnesses`)
  up to the base type before `_` — a guard; silver splits these since 2026-10.
- **Contract size** buckets `grand_total` (`SIZE_BUCKETS`); `$0` and credits get
  their own `adjustment` bucket so they don't read as small buys. A contract with no
  value recorded counts there too (it adds $0 to every total).
- **Product category** maps line-item UNSPSC codes to ~15 plain-language
  categories via `references/product_categories.csv` (longest prefix wins, so
  `8111` IT services beats `81` engineering). It covers only itemized contracts:
  `basis: "line_items"`, and the UI must say so.
- **Department aliases** (Caltrans, CHP, DMV, …) come from
  `references/department_aliases.csv`; add a row when a search misses.

Rules the export enforces (don't move them into the front end):

- **Canonical suppliers only.** Shares and HHI are recomputed from `gold_document`
  by `canonical_id` (the export's own computation; `gold_supplier_share` /
  `gold_market_concentration` are canonical too since 2026-10, but the app
  doesn't depend on them).
- **Null, not zero.** Unloaded departments still get a page (eProcure history and
  open solicitations cover every department) with `loaded: false` and null spend blocks.
- **`supplier_kind`** labels interagency counterparties (`DEPT…`/`UNIV…` →
  `government`) and redacted/pooled payees (`…CFD`, `…SGP`, `UNKNOWN` →
  `placeholder`) so the UI doesn't present them as competitors; totals still include them.
- **`partial` on every fiscal-year row** (department pages, the overview trend,
  supplier pages): true when the data window doesn't span the whole Jul–Jun
  year, with coverage ending at the export date — so the year in progress and
  later years (contracts entered ahead of their start date) are always partial.
  Department rows use the department's own window; overview and supplier rows
  use the warehouse's.
- **`undated` beside every `spend_by_fiscal_year`** (`document_count`, `total_value`):
  contracts SCPRS lists with no start date. They are in the page's totals but in no
  year; year rows plus `undated` equal the headline.
- **`cmas_holder`** needs a CMAS agreement still in term on the export date.
- **Public slice.** CMAS contact name/email/website are never selected.
- The output directory is rebuilt via a staging dir and swapped in, so a department
  or supplier that leaves the warehouse can't leave a stale page behind.

## The numbers gate

`check_counts` stops the export, leaving the previous files in place, when pages
disagree. Counts must match exactly and values to $1:

- the About page's contract counts split its total, and its procurement count is the overview's
- Explore's default view equals each department page, year by year, and the overview by size
- `company_count` equals the company pages with at least one procurement contract
- each insight and department page has one supplier count
- concentration by type equals the acquisition mix by type
- on every page, year rows plus `undated`, and each other complete breakdown, add up to the contract count

A failure names the page and both figures. Fix the query that disagrees; don't loosen the check.

## Publishing

`warehouse-refresh.yml` runs the export and `python -m src.data_sync publish-app`
after go-live verifies the build, so only a verified build reaches the public
slice. One commit per publish; files the export no longer writes are deleted.
The step is dormant until set up:

1. Create the **public** dataset in the HF UI (no pipeline token can create repos,
   and `publish-app` deliberately never creates one).
2. Mint a fine-grained token with write on that dataset only; add it as the
   `HF_APP_TOKEN` Actions secret.
3. Set the `APP_DATASET` Actions variable to the dataset id.

## Serving (Contract Lens)

The site is live at <https://munther-hasan-contract-lens.static.hf.space>
(Space `munther-hasan/contract-lens`, SDK static, free). Its source is the
Lovable-built front end in the private `muntherhasan1/contract-lens` repo, whose
`deploy-hf-space.yml` builds it with `VITE_STATIC_SPA=1` and replaces the Space's
files on every push to its `main`. The browser reads this dataset directly
(`…/datasets/<APP_DATASET>/resolve/main/…`), so a `publish-app` refresh reaches
the site with no redeploy. Two consequences for the export:

- **Paths and field names are the API.** Renaming a file or field here breaks the
  live site on the next publish; change the front end first or keep both.
- **Links are hash routes** (`/index.html#/department/2660`): a static Space
  answers every path but `/` with a 404, so there is no path-style deep link.
