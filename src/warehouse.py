"""Medallion data warehouse for SCPRS (Bronze -> Silver -> Gold).

Reads the operational store (data/scprs.db) and builds a layered analytical
warehouse in data/warehouse.db, following data-warehousing best practices:

  bronze_*  Raw, append-shaped snapshot of each source table, untransformed,
            stamped with load lineage (_batch_id, _loaded_at, _source).
  silver_*  Cleaned + conformed + typed + deduplicated. Amounts/dates cast,
            acquisition strings parsed, NULLs defaulted to explicit "Unknown"
            members, data-quality flags computed. One row per business entity.
  gold      Kimball star schema: conformed dimensions with surrogate keys
            (dim_*) and fact tables at declared grains (fact_*), plus mart
            views for common analysis.

Control/audit: every build is a batch logged in `dw_batch`; data-quality
results land in `dw_dq_results`. Rebuilds are idempotent (full refresh of
bronze/silver/gold from source); the control tables are append-only history.

Grains:
  fact_document      one row per purchase document (all documents)
  fact_line          one row per document line item (enriched documents only)
  fact_associated_po one row per associated PO transaction (enriched only)

CLI:
  python -m src.warehouse build     # build all layers from data/scprs.db
  python -m src.warehouse dq         # run data-quality checks
  python -m src.warehouse info       # layer table row counts + last batch
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from . import eprocure, registrations, scprs, supplier_master


class DwBuildError(RuntimeError):
    """An error-severity data-quality check failed; the build is gated so the bad
    warehouse is never exported/published downstream."""


SOURCE_DB = scprs.DATA_DIR / "scprs.db"
WAREHOUSE_DB = scprs.DATA_DIR / "warehouse.db"
SERVE_DB = scprs.DATA_DIR / "warehouse-serve.db"  # slim, serving-only copy (gold + star)
# dw_document_history alone, persisted between CI rebuilds (export_history / seed_history)
HISTORY_DB = scprs.DATA_DIR / "warehouse-history.db"
ENRICHMENT_DB = scprs.DATA_DIR / "supplier_enrichment.db"  # web-researched supplier profiles
CMAS_DB = scprs.DATA_DIR / "cmas.db"  # CMAS master-agreement contractors (src/cmas.py)
EPROCURE_DB = (
    scprs.DATA_DIR / "eprocure.db"
)  # SB/DVBE certified-supplier registry (src/eprocure.py)
DEPARTMENTS_CSV = Path(__file__).resolve().parent.parent / "references" / "departments.csv"
ABBREVIATIONS_CSV = Path(__file__).resolve().parent.parent / "references" / "abbreviations.csv"


def load_abbreviations(path: Path = ABBREVIATIONS_CSV) -> dict[str, str]:
    """Load the term->abbreviation dictionary that standardizes gold physical names."""
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as fh:
        return {
            r["term"].strip().lower(): r["abbreviation"].strip().lower()
            for r in csv.DictReader(fh)
            if r.get("term") and r.get("abbreviation")
        }


def abbreviate(name: str, abbr: dict[str, str]) -> str:
    """Return the standardized physical form of a snake_case column name.

    A full-name match wins first (so multi-word phrases like `business_unit -> bu`
    apply), otherwise each `_`-separated token is abbreviated independently and
    unknown tokens pass through unchanged. Deterministic and dictionary-driven.
    """
    key = name.strip().lower()
    if key in abbr:
        return abbr[key]
    return "_".join(abbr.get(tok, tok) for tok in key.split("_"))


_BRONZE_SOURCES = {
    "bronze_purchases": "purchases",
    "bronze_document_details": "document_details",
    "bronze_document_lines": "document_lines",
    "bronze_document_pos": "document_pos",
}


def _connect(wh_path: Path = WAREHOUSE_DB, source_path: Path = SOURCE_DB) -> sqlite3.Connection:
    con = sqlite3.connect(wh_path, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("ATTACH DATABASE ? AS src", (str(source_path),))
    return con


def _src_has(con: sqlite3.Connection, table: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM src.sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _count(con: sqlite3.Connection, table: str) -> int:
    return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608


# --------------------------------------------------------------------------- #
# Bronze: raw snapshot + lineage
# --------------------------------------------------------------------------- #
def build_bronze(
    con: sqlite3.Connection,
    batch: str,
    ts: str,
    enrichment_db: Path = ENRICHMENT_DB,
    cmas_db: Path = CMAS_DB,
    eprocure_db: Path = EPROCURE_DB,
) -> dict:
    counts = {}
    for bronze, source in _BRONZE_SOURCES.items():
        con.execute(f"DROP TABLE IF EXISTS {bronze}")
        if _src_has(con, source):
            con.execute(
                f"CREATE TABLE {bronze} AS "  # noqa: S608 - table names are internal constants
                f"SELECT *, ? AS _batch_id, ? AS _loaded_at, ? AS _source FROM src.{source}",
                (batch, ts, f"scprs.db:{source}"),
            )
        counts[bronze] = _count(con, bronze) if _src_has_local(con, bronze) else 0

    # web-researched supplier profiles (kept in a separate enrichment store; read
    # with its own connection to avoid cross-database attach locks).
    con.execute("DROP TABLE IF EXISTS bronze_supplier_web")
    web_cols, web_rows = None, []
    if enrichment_db.exists():
        enr = sqlite3.connect(enrichment_db, timeout=30)
        try:
            if enr.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='supplier_web_profile'"
            ).fetchone():
                cur = enr.execute("SELECT * FROM supplier_web_profile")
                web_cols = [d[0] for d in cur.description]
                web_rows = cur.fetchall()
        finally:
            enr.close()
    if web_cols:
        defs = ", ".join(f"{c} {'REAL' if c == 'confidence' else 'TEXT'}" for c in web_cols)
        con.execute(
            f"CREATE TABLE bronze_supplier_web ({defs}, _batch_id TEXT, _loaded_at TEXT, _source TEXT)"
        )
        ph = ", ".join("?" * (len(web_cols) + 3))
        con.executemany(
            f"INSERT INTO bronze_supplier_web VALUES ({ph})",
            [[*r, batch, ts, "supplier_enrichment.db"] for r in web_rows],
        )
    else:
        con.execute(
            "CREATE TABLE bronze_supplier_web (supplier_name TEXT, description TEXT, "
            "org_type TEXT, hq_city TEXT, hq_state TEXT, website TEXT, parent_affiliation TEXT, "
            "sb_dvbe TEXT, confidence REAL)"
        )
    counts["bronze_supplier_web"] = _count(con, "bronze_supplier_web")

    # CMAS master-agreement contractors (separate standalone store, src/cmas.py) —
    # a side input like supplier_enrichment.db: optional, skipped if absent.
    counts["bronze_cmas"] = _ingest_cmas(con, cmas_db, batch, ts)

    # Cal eProcure SB/DVBE certified-supplier registry (standalone store,
    # src/eprocure.py) — same optional side-input contract as cmas.db.
    counts["bronze_eprocure"] = _ingest_eprocure(con, eprocure_db, batch, ts)

    # Cal eProcure CSCR solicitation events (same store, `extract-events`) —
    # optional like the registry; a pre-events eprocure.db (no events table)
    # just yields an empty bronze table.
    counts["bronze_eprocure_events"] = _ingest_eprocure_events(con, eprocure_db, batch, ts)

    # Each open bid's detail page (same store, `extract-details`): UNSPSC codes,
    # license classes, service areas, pre-bid conference. Optional like events.
    counts.update(_ingest_eprocure_event_details(con, eprocure_db, batch, ts))
    return counts


# Bid detail pages (src/eprocure.py `extract-details`): bronze table -> (source
# table in eprocure.db, columns). One row per event read, plus one child row per
# UNSPSC code / license class / service-area county. Buyer contact details are
# never in the store.
_EPROCURE_DETAIL_TABLES: dict[str, tuple[str, dict[str, str]]] = {
    "bronze_eprocure_event_details": (
        "event_details",
        {
            "department_name": "TEXT",
            "event_id": "TEXT",
            "business_unit": "TEXT",
            "format_type": "TEXT",
            "published_date": "TEXT",
            "event_version": "INTEGER",
            "end_text": "TEXT",
            "description": "TEXT",
            "prebid_mandatory": "INTEGER",
            "prebid_date": "TEXT",
            "prebid_time": "TEXT",
            "prebid_location": "TEXT",
            "prebid_comments": "TEXT",
            "fetched_at": "TEXT",
        },
    ),
    "bronze_eprocure_event_unspsc": (
        "event_detail_unspsc",
        {
            "department_name": "TEXT",
            "event_id": "TEXT",
            "ord": "INTEGER",
            "unspsc": "TEXT",
            "unspsc_description": "TEXT",
        },
    ),
    "bronze_eprocure_event_licenses": (
        "event_detail_licenses",
        {
            "department_name": "TEXT",
            "event_id": "TEXT",
            "ord": "INTEGER",
            "license_type": "TEXT",
            "license_description": "TEXT",
        },
    ),
    "bronze_eprocure_event_service_areas": (
        "event_detail_service_areas",
        {
            "department_name": "TEXT",
            "event_id": "TEXT",
            "ord": "INTEGER",
            "area_id": "TEXT",
            "county": "TEXT",
        },
    ),
}


def _ingest_eprocure_event_details(
    con: sqlite3.Connection, eprocure_db: Path, batch: str, ts: str
) -> dict[str, int]:
    """Land the bid detail-page reads into their bronze tables (own store/connection).

    Optional: an absent eprocure.db, or a store from before `extract-details`,
    yields empty tables and the build proceeds unaffected."""
    counts: dict[str, int] = {}
    src = sqlite3.connect(eprocure_db, timeout=30) if eprocure_db.exists() else None
    try:
        for bronze, (source, cols) in _EPROCURE_DETAIL_TABLES.items():
            con.execute(f"DROP TABLE IF EXISTS {bronze}")  # noqa: S608 - internal constants
            defs = ", ".join(f"{c} {t}" for c, t in cols.items())
            con.execute(
                f"CREATE TABLE {bronze} ({defs}, "  # noqa: S608 - internal constants
                "_batch_id TEXT, _loaded_at TEXT, _source TEXT)"
            )
            if (
                src is not None
                and src.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (source,)
                ).fetchone()
            ):
                rows = src.execute(f"SELECT {', '.join(cols)} FROM {source}").fetchall()  # noqa: S608 - internal constants
                ph = ", ".join("?" * (len(cols) + 3))
                con.executemany(
                    f"INSERT INTO {bronze} VALUES ({ph})",  # noqa: S608 - fixed arity
                    [(*r, batch, ts, "eprocure.db") for r in rows],
                )
            counts[bronze] = _count(con, bronze)
    finally:
        if src is not None:
            src.close()
    return counts


# CMAS side input: landed bronze column -> its source column in cmas.db's
# Approved_Applications. `supplier_norm` / `matched_canonical_*` are derived, not
# copied (normalized name; canonical id stamped later in _resolve_cmas_suppliers).
_CMAS_SOURCE = {
    "agreement_number": "CMAS Agreement Number",
    "supplier_name": "CMAS Supplier Name",
    "base_schedule_number": "Base Schedule Number",
    "base_schedule_holder": "base_schedule_company_name",
    "business_enterprise_type": "Business Enterprise Type",
    "term_start_date": "base_schedule_term_start_date",
    "term_end_date": "base_schedule_term_end_date",
    "product_service_codes": "select_applicable_product_service_codes",
    "city": "Contractor Location (City)",
    "state_or_country": "State or Country",
    "contact_email": "contact_email",
    "contact_name": "contact_name",
    "company_website": "company_website",
}
_CMAS_COLUMNS = (
    *_CMAS_SOURCE.keys(),
    "supplier_norm",
    "matched_canonical_id",
    "matched_canonical_name",
)


def _ingest_cmas(con: sqlite3.Connection, cmas_db: Path, batch: str, ts: str) -> int:
    """Land CMAS agreements into bronze_cmas (its own store, its own connection).

    Adds a `supplier_norm` (normalized supplier name) at ingest so gold can join to
    warehouse suppliers on a plain equality of normalized names — the warehouse's
    own UPPER()-only joins miss CMAS punctuation / legal-suffix variants. The
    canonical id is stamped later, once dim_supplier exists (_resolve_cmas_suppliers).
    Optional: an absent cmas.db just yields an empty table, so the build never
    depends on the standalone extractor having run.
    """
    con.execute("DROP TABLE IF EXISTS bronze_cmas")
    defs = ", ".join(f"{c} TEXT" for c in _CMAS_COLUMNS)
    con.execute(
        f"CREATE TABLE bronze_cmas ({defs}, "  # noqa: S608 - column names are internal constants
        "_batch_id TEXT, _loaded_at TEXT, _source TEXT)"
    )
    rows = []
    if cmas_db.exists():
        src = sqlite3.connect(cmas_db, timeout=30)
        try:
            if src.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='Approved_Applications'"
            ).fetchone():
                src_cols = list(_CMAS_SOURCE.keys())
                sel = ", ".join(f'"{_CMAS_SOURCE[c]}"' for c in src_cols)
                cur = src.execute(f'SELECT {sel} FROM "Approved_Applications"')  # noqa: S608
                for r in cur.fetchall():
                    d = dict(zip(src_cols, r, strict=True))
                    norm = supplier_master.normalize_name(d.get("supplier_name") or "")
                    rows.append([d[c] for c in src_cols] + [norm, None, None, batch, ts, "cmas.db"])
        finally:
            src.close()
    if rows:
        ph = ", ".join("?" * (len(_CMAS_COLUMNS) + 3))
        con.executemany(f"INSERT INTO bronze_cmas VALUES ({ph})", rows)  # noqa: S608 - fixed arity
    return _count(con, "bronze_cmas")


# eProcure side input: landed bronze column -> its source column in eprocure.db's
# registry. Same contract as _CMAS_SOURCE: `supplier_norm` / `matched_canonical_*`
# are derived, not copied. The registry's contact PII (names, emails, phones,
# street addresses) and owner-demographic columns deliberately stay in
# eprocure.db — the warehouse only needs the certification facts.
_EPROCURE_SOURCE = {
    "cert_id": "Certification ID",
    "supplier_name": "Legal Business Name",
    "doing_business_as": "Doing Business As 1",
    "certification_type": "Certification Type",
    "cert_start_date": "Start Date",
    "cert_end_date": "End Date",
    "city": "City",
    "state": "State",
    "postal_code": "Postal Code",
    "unspsc": "UNSPSC",
    "naics": "NAICS",
    "service_areas": "Service Areas",
    "industry_type": "Industry Type",
    "diversity_certs": "Supplier Diversity Certs",
}
_EPROCURE_COLUMNS = (
    *_EPROCURE_SOURCE.keys(),
    "supplier_norm",
    "matched_canonical_id",
    "matched_canonical_name",
)


def _ingest_eprocure(con: sqlite3.Connection, eprocure_db: Path, batch: str, ts: str) -> int:
    """Land the SB/DVBE registry into bronze_eprocure (own store, own connection).

    Grain: one row per certification record — a firm (cert_id) can hold several
    rows, e.g. separate SB and DVBE certifications with different date ranges.
    `supplier_norm` is recomputed here from the legal name (not copied from the
    source's normalized_name column) so the join key always matches this
    warehouse's supplier_master version. Optional: absent eprocure.db => empty
    table, build unaffected.
    """
    con.execute("DROP TABLE IF EXISTS bronze_eprocure")
    defs = ", ".join(f"{c} TEXT" for c in _EPROCURE_COLUMNS)
    con.execute(
        f"CREATE TABLE bronze_eprocure ({defs}, "  # noqa: S608 - column names are internal constants
        "_batch_id TEXT, _loaded_at TEXT, _source TEXT)"
    )
    rows = []
    if eprocure_db.exists():
        src = sqlite3.connect(eprocure_db, timeout=30)
        try:
            if src.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='registry'"
            ).fetchone():
                src_cols = list(_EPROCURE_SOURCE.keys())
                sel = ", ".join(f'"{_EPROCURE_SOURCE[c]}"' for c in src_cols)
                cur = src.execute(f'SELECT {sel} FROM "registry"')  # noqa: S608
                for r in cur.fetchall():
                    d = dict(zip(src_cols, r, strict=True))
                    norm = supplier_master.normalize_name(str(d.get("supplier_name") or ""))
                    rows.append(
                        [d[c] for c in src_cols] + [norm, None, None, batch, ts, "eprocure.db"]
                    )
        finally:
            src.close()
    if rows:
        ph = ", ".join("?" * (len(_EPROCURE_COLUMNS) + 3))
        con.executemany(f"INSERT INTO bronze_eprocure VALUES ({ph})", rows)  # noqa: S608 - fixed arity
    return _count(con, "bronze_eprocure")


# eProcure events side input: columns copied 1:1 from eprocure.db's events table
# (already snake_case; written by src/eprocure.py extract-events). The raw display
# string published_raw and per-slice lineage stay in eprocure.db; end_raw comes along
# because it alone carries the closing hour ("01/15/2025 5:00PM PST"). No supplier key exists on events, so this
# table is NOT in _SIDE_INPUT_TABLES; the department name is the only join handle.
_EPROCURE_EVENT_COLUMNS = {
    "event_id": "TEXT",
    "event_name": "TEXT",
    "department_name": "TEXT",
    "published_date": "TEXT",
    "end_date": "TEXT",
    "status": "TEXT",
    "sb_only": "INTEGER",
    "dvbe_only": "INTEGER",
    "search_status": "TEXT",
    "search_year": "INTEGER",
    "end_raw": "TEXT",
}
# Set-aside flags are re-derived from event_name at ingest (eprocure.set_aside_flags)
# rather than trusted from the store, so a classifier fix reaches every stored row
# without a re-scrape. sb_or_dvbe is warehouse-only (not a column in eprocure.db).
_EPROCURE_EVENT_BRONZE = {**_EPROCURE_EVENT_COLUMNS, "sb_or_dvbe": "INTEGER"}


def _ingest_eprocure_events(con: sqlite3.Connection, eprocure_db: Path, batch: str, ts: str) -> int:
    """Land CSCR solicitation events into bronze_eprocure_events (own store/connection).

    Grain: one grid row; `(department_name, event_id)` is the business key — bare
    event ids collide across departments (several agencies issue a "25-007").
    Posted rows have NULL published_date by source design (the Posted grid carries
    no Published Date column). `sb_only`/`dvbe_only` are title-derived set-aside
    flags re-derived from the event name (eprocure.set_aside_flags) — a floor,
    not a census; `sb_or_dvbe` marks a set-aside open to either group.
    Optional: an absent eprocure.db, or a pre-events store without the events
    table, yields an empty table and the build proceeds unaffected.
    """
    con.execute("DROP TABLE IF EXISTS bronze_eprocure_events")
    defs = ", ".join(f"{c} {t}" for c, t in _EPROCURE_EVENT_BRONZE.items())
    con.execute(
        f"CREATE TABLE bronze_eprocure_events ({defs}, "  # noqa: S608 - column names are internal constants
        "_batch_id TEXT, _loaded_at TEXT, _source TEXT)"
    )
    rows = []
    if eprocure_db.exists():
        src = sqlite3.connect(eprocure_db, timeout=30)
        try:
            if src.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
            ).fetchone():
                cols = list(_EPROCURE_EVENT_COLUMNS)
                sel = ", ".join(cols)
                cur = src.execute(f"SELECT {sel} FROM events")  # noqa: S608 - internal constants
                name_at, sb_at = cols.index("event_name"), cols.index("sb_only")
                for r in cur.fetchall():
                    r = list(r)
                    sb, dvbe, either = eprocure.set_aside_flags(r[name_at])
                    r[sb_at : sb_at + 2] = [sb, dvbe]
                    rows.append([*r, either, batch, ts, "eprocure.db"])
        finally:
            src.close()
    if rows:
        ph = ", ".join("?" * (len(_EPROCURE_EVENT_BRONZE) + 3))
        con.executemany(
            f"INSERT INTO bronze_eprocure_events VALUES ({ph})",  # noqa: S608 - fixed arity
            rows,
        )
    return _count(con, "bronze_eprocure_events")


# Side-input bronze tables that carry a supplier_norm join key and receive a
# canonical-supplier stamp after gold is built.
_SIDE_INPUT_TABLES = ("bronze_cmas", "bronze_eprocure")

# Supplier ids that are not companies: the UNKNOWN bucket, interagency
# departments/campuses (DEPT518000, DEPT7300W0, UNIV678000) and pooled or
# redacted payees (0820CFD, 4500SGP). Same families as app_export's kinds.
_NON_COMPANY_ID = re.compile(r"^(UNKNOWN|(DEPT|UNIV)\w+|\d+(CFD|SGP))$")

# The canonical name of the UNKNOWN bucket. Its rows keep whatever vendor name
# the summary carried (4 names in 2026-10), so MAX(canonical_name) labelled
# PINNACLE PETROLEUM's spend "WW GRAINGER INC"; one fixed label instead.
UNKNOWN_SUPPLIER_NAME = "Unknown supplier"


def _resolve_side_input_suppliers(con: sqlite3.Connection) -> None:
    """Stamp each side-input row (CMAS agreement, eProcure certification) with the
    warehouse canonical supplier it matches, by normalized name. All fuzzy matching
    stays in Python (reusing supplier_master.normalize_name) so the gold marts are
    plain equality joins.

    Runs after dim_supplier + _abbreviate_gold, so it reads canonical identity via
    the logical-named lv_dim_supplier view.
    """
    # normalized canonical name -> every canonical (id, name) carrying it. A name
    # shared by 2+ canonical ids is an uncurated duplicate registration: matching
    # it would pin the side-input row to one arbitrary registration (and its
    # partial spend), so it stays unmatched until references/supplier_master.csv
    # unifies the ids. Ambiguous names land in dw_supplier_name_collision, which
    # the canonical_crosswalk_gaps / side_input_ambiguous_names checks count.
    # Only company suppliers are match candidates: the UNKNOWN bucket (summary
    # rows with no supplier id keep their vendor's NAME, e.g. WW GRAINGER) and
    # government/placeholder ids would otherwise read as a rival canonical and
    # make the real company's name ambiguous.
    by_key: dict[str, dict[str, str]] = {}
    for cid, cname in con.execute(
        "SELECT DISTINCT canonical_id, canonical_name FROM lv_dim_supplier "
        "WHERE canonical_name IS NOT NULL ORDER BY canonical_id"
    ):
        key = supplier_master.normalize_name(cname)
        if key and not _NON_COMPANY_ID.match(cid):
            by_key.setdefault(key, {}).setdefault(cid, cname)
    lookup = {k: next(iter(v.items())) for k, v in by_key.items() if len(v) == 1}
    con.execute("DROP TABLE IF EXISTS dw_supplier_name_collision")
    con.execute(
        "CREATE TABLE dw_supplier_name_collision (name_norm TEXT PRIMARY KEY, "
        "canonical_count INTEGER, canonical_ids TEXT)"
    )
    con.executemany(
        "INSERT INTO dw_supplier_name_collision VALUES (?, ?, ?)",
        [(k, len(v), ",".join(sorted(v))) for k, v in by_key.items() if len(v) > 1],
    )
    # The same rule from the other side: 2+ distinct eProcure firms (cert_id)
    # whose names normalize alike (INC/LLC stripped: BLACKBIRD INDUSTRIES Inc.
    # in Fresno vs BlackBird Industries LLC in Elk Grove) can't all be our
    # supplier; OR-ing their flags onto one canonical would claim a DVBE status
    # only one of them holds. Left unmatched and listed for curation.
    con.execute("DROP TABLE IF EXISTS dw_side_input_name_collision")
    con.execute(
        "CREATE TABLE dw_side_input_name_collision (source TEXT, name_norm TEXT, "
        "firm_count INTEGER, PRIMARY KEY (source, name_norm))"
    )
    if _src_has_local(con, "bronze_eprocure"):
        con.execute(
            "INSERT INTO dw_side_input_name_collision "
            "SELECT 'eprocure', supplier_norm, COUNT(DISTINCT cert_id) FROM bronze_eprocure "
            "WHERE supplier_norm <> '' GROUP BY supplier_norm HAVING COUNT(DISTINCT cert_id) > 1"
        )
    side_ambiguous = {
        r[0] for r in con.execute("SELECT name_norm FROM dw_side_input_name_collision")
    }
    for table in _SIDE_INPUT_TABLES:
        if not _src_has_local(con, table):
            continue
        updates = [
            (*lookup[norm], rowid)
            for rowid, norm in con.execute(
                f"SELECT rowid, supplier_norm FROM {table}"  # noqa: S608 - internal constant
            )
            if norm in lookup and not (table == "bronze_eprocure" and norm in side_ambiguous)
        ]
        con.executemany(
            f"UPDATE {table} SET matched_canonical_id = ?, "  # noqa: S608 - internal constant
            "matched_canonical_name = ? WHERE rowid = ?",
            updates,
        )


def _src_has_local(con: sqlite3.Connection, table: str) -> bool:
    return (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


# --------------------------------------------------------------------------- #
# Silver: clean, conform, type, default, flag
# --------------------------------------------------------------------------- #
def _clean(expr: str) -> str:
    """SQL: blank and the PO Details page's literal "N/A" placeholder -> NULL.

    The drill-down stores "N/A" for an absent end date, LPA or buyer (199K end
    dates in 2026-10); left as text it beat real values in COALESCE and sorted
    above every ISO date. `expr` is an internal column reference, never input.
    """
    return f"NULLIF(NULLIF(TRIM({expr}), ''), 'N/A')"


def _acq_type(expr: str) -> str:
    """SQL: the type half of a combined "Type_SubType" acquisition string."""
    return (
        f"CASE WHEN instr({expr}, '_') > 0 THEN substr({expr}, 1, instr({expr}, '_') - 1) "
        f"ELSE {expr} END"
    )


def _acq_sub_type(expr: str) -> str:
    """SQL: the sub-type half of a combined "Type_SubType" string (NULL if none)."""
    return f"CASE WHEN instr({expr}, '_') > 0 THEN substr({expr}, instr({expr}, '_') + 1) END"


# Line content: two drill rows equal on all of these are the same-looking line.
_LINE_CONTENT = (
    "line_number, item_id, item_description, unspsc, unspsc_description, "
    "unit_of_measure, quantity, unit_price, line_status"
)
_SL_TEMPS = ("_sl_cur", "_sl_doc", "_sl_bad", "_sl_mode")


def _build_silver_line(con: sqlite3.Connection) -> None:
    """silver_line: the current version's drill lines, with repeat drills removed.

    Two things put identical rows in one document's lines, and they need
    opposite treatment:
    * the SAME document drilled more than once into one load (the results grid
      listing it on two pages) appends the whole line set again, so the rows
      are one block repeated k times. Collapse to the first block.
    * PO Details genuinely lists a line several times (separate schedules with
      the same content). Keep every row.
    A content-level DISTINCT (the old rule) did the first and broke the second:
    234 docs / $8.46M of real lines lost on the 2026-10 snapshot. Here a doc is
    collapsed only when its rows, in load order, are an exact repetition of a
    leading block (rowid periodicity). The header's merchandise_amount then
    settles the rare ambiguous doc (one line repeated k times looks the same
    either way): keep the first of structural / all rows / distinct rows that
    reconciles to it within $1, else structural. All passes are window
    functions, aggregates and one indexed self-join -- linear, no correlated
    subqueries (the PR #139 lesson).
    """
    for t in _SL_TEMPS:
        con.execute(f"DROP TABLE IF EXISTS temp.{t}")
    con.execute(
        f"""
        CREATE TEMP TABLE _sl_cur AS
        SELECT *,
               ROW_NUMBER() OVER (PARTITION BY business_unit, purchase_document
                                  ORDER BY _rid) - 1 AS _ord,
               COUNT(*) OVER (PARTITION BY business_unit, purchase_document) AS _n,
               COUNT(*) OVER (PARTITION BY business_unit, purchase_document,
                              {_LINE_CONTENT}) AS _k,
               ROW_NUMBER() OVER (PARTITION BY business_unit, purchase_document,
                                  {_LINE_CONTENT} ORDER BY _rid) AS _occ
        FROM (
          SELECT business_unit, purchase_document,
                 CAST(line_number AS INTEGER) AS line_number,
                 {_clean("item_id")} AS item_id,
                 item_description,
                 COALESCE({_clean("unspsc")}, 'UNKNOWN') AS unspsc,
                 COALESCE({_clean("unspsc_description")}, 'Unknown') AS unspsc_description,
                 unit_of_measure,
                 CAST(quantity AS REAL) AS quantity,
                 CAST(unit_price AS REAL) AS unit_price,
                 ROUND(CAST(quantity AS REAL) * CAST(unit_price AS REAL), 2) AS line_amount,
                 line_status,
                 rowid AS _rid,
                 CAST(COALESCE(document_version, '-1') AS INTEGER) AS _v,
                 MAX(CAST(COALESCE(document_version, '-1') AS INTEGER))
                   OVER (PARTITION BY business_unit, purchase_document) AS _maxv
          FROM bronze_document_lines
        )
        WHERE _v = _maxv
        """
    )
    con.execute("CREATE INDEX temp._sl_cur_ix ON _sl_cur(business_unit, purchase_document, _ord)")
    # candidate period: n rows made of kmin copies of an n/kmin-row block
    con.execute(
        """
        CREATE TEMP TABLE _sl_doc AS
        SELECT business_unit, purchase_document, MAX(_n) AS n,
               CASE WHEN MIN(_k) > 1 AND MAX(_n) % MIN(_k) = 0
                    THEN MAX(_n) / MIN(_k) ELSE MAX(_n) END AS per
        FROM _sl_cur GROUP BY business_unit, purchase_document
        """
    )
    same = " AND ".join(f"b.{c} IS b0.{c}" for c in _LINE_CONTENT.split(", "))
    con.execute(
        f"""
        CREATE TEMP TABLE _sl_bad AS
        SELECT DISTINCT b.business_unit, b.purchase_document
        FROM _sl_doc p
        JOIN _sl_cur b ON b.business_unit = p.business_unit
             AND b.purchase_document = p.purchase_document AND b._ord >= p.per
        JOIN _sl_cur b0 ON b0.business_unit = b.business_unit
             AND b0.purchase_document = b.purchase_document AND b0._ord = b._ord % p.per
        WHERE p.per < p.n AND NOT ({same})
        """
    )
    con.execute(
        """
        CREATE TEMP TABLE _sl_mode AS
        WITH d AS (
          SELECT p.business_unit, p.purchase_document, p.per,
                 (p.per < p.n AND x.business_unit IS NULL) AS periodic
          FROM _sl_doc p
          LEFT JOIN _sl_bad x ON x.business_unit = p.business_unit
               AND x.purchase_document = p.purchase_document),
        t AS (
          SELECT d.business_unit, d.purchase_document, d.per, d.periodic,
                 SUM(CASE WHEN NOT d.periodic OR c._ord < d.per
                          THEN c.line_amount ELSE 0 END) AS structural,
                 SUM(c.line_amount) AS raw,
                 SUM(CASE WHEN c._occ = 1 THEN c.line_amount ELSE 0 END) AS dist
          FROM d JOIN _sl_cur c ON c.business_unit = d.business_unit
               AND c.purchase_document = d.purchase_document
          GROUP BY d.business_unit, d.purchase_document)
        SELECT t.business_unit, t.purchase_document, t.per, t.periodic,
               CASE WHEN COALESCE(s.merchandise_amount, 0) = 0 THEN 's'
                    WHEN ABS(COALESCE(t.structural, 0) - s.merchandise_amount) < 1 THEN 's'
                    WHEN ABS(COALESCE(t.raw, 0) - s.merchandise_amount) < 1 THEN 'r'
                    WHEN ABS(COALESCE(t.dist, 0) - s.merchandise_amount) < 1 THEN 'd'
                    ELSE 's' END AS mode
        FROM t LEFT JOIN silver_document s ON s.business_unit = t.business_unit
             AND s.purchase_document = t.purchase_document
        """
    )
    con.execute(
        """
        CREATE TABLE silver_line AS
        SELECT c.business_unit, c.purchase_document, c.line_number, c.item_id,
               c.item_description, c.unspsc, c.unspsc_description, c.unit_of_measure,
               c.quantity, c.unit_price, c.line_amount, c.line_status
        FROM _sl_cur c JOIN _sl_mode m ON m.business_unit = c.business_unit
             AND m.purchase_document = c.purchase_document
        WHERE m.mode = 'r'
           OR (m.mode = 's' AND (NOT m.periodic OR c._ord < m.per))
           OR (m.mode = 'd' AND c._occ = 1)
        ORDER BY c.business_unit, c.purchase_document, c._ord
        """
    )
    for t in _SL_TEMPS:
        con.execute(f"DROP TABLE temp.{t}")


# Drill-down text columns cleaned of sentinels before the merge.
_DETAIL_TEXT_COLS = (
    "department_name",
    "bill_code",
    "status",
    "acquisition_type",
    "acquisition_method",
    "start_date",
    "end_date",
    "lpa_contract_id",
    "supplier_name",
    "buyer_name",
    "buyer_email",
)


def build_silver(con: sqlite3.Connection, batch: str, ts: str) -> dict:
    # Drop derived views up front: they are rebuilt in gold, and leaving stale ones
    # would let a broken view block the ALTER ... RENAME steps in _finalize below.
    for (v,) in con.execute(
        "SELECT name FROM sqlite_master WHERE type='view' AND (name LIKE 'gold_%' OR name LIKE 'lv_%')"
    ).fetchall():
        con.execute(f"DROP VIEW IF EXISTS {v}")  # noqa: S608 - internal view names
    have_details = _src_has_local(con, "bronze_document_details")
    have_lines = _src_has_local(con, "bronze_document_lines")
    have_pos = _src_has_local(con, "bronze_document_pos")

    # -- silver_department: conformed reference dimension from references/ + data
    con.execute("DROP TABLE IF EXISTS silver_department")
    con.execute(
        "CREATE TABLE silver_department (business_unit TEXT PRIMARY KEY, department_name TEXT, "
        "dw_loaded_at TEXT)"
    )
    if DEPARTMENTS_CSV.exists():
        with DEPARTMENTS_CSV.open(encoding="utf-8") as fh:
            rows = [(r["code"], r["name"], ts) for r in csv.DictReader(fh)]
        con.executemany("INSERT OR IGNORE INTO silver_department VALUES (?, ?, ?)", rows)
    # add any business units present in data but missing from the reference list
    con.execute(
        "INSERT OR IGNORE INTO silver_department "
        "SELECT DISTINCT business_unit, MAX(department_name), ? FROM bronze_purchases "
        "GROUP BY business_unit",
        (ts,),
    )

    # -- silver_document: one row per (business_unit, purchase_document); merges the
    #    authoritative drill-down (document_details) over the summary (purchases).
    #    The drill-down wins only while it is at least as new as the summary row:
    #    a document amended after it was drilled keeps a stale drill (old value,
    #    version, status) until re-drilled, and the summary -- refreshed daily --
    #    is then the current truth for every field it carries. Drill-only fields
    #    (bill code, merchandise / freight amounts) still come from the drill.
    det = "bronze_document_details" if have_details else None
    con.execute("DROP TABLE IF EXISTS silver_document")
    fresh = "(p.version IS NULL OR d.version >= CAST(p.version AS INTEGER))"
    d_col = (lambda c: f"CASE WHEN {fresh} THEN d.{c} END") if det else (lambda c: "NULL")
    d_raw = (lambda c: f"d.{c}") if det else (lambda c: "NULL")
    # Source grain is (document, version): collapse to the current (latest) version
    # so silver_document is one row per document. Details are deduped the same way
    # (the results grid can list a document once per version -> repeated drills).
    rank = (
        "ROW_NUMBER() OVER (PARTITION BY business_unit, purchase_document "
        "ORDER BY CAST(version AS INTEGER) DESC, rowid DESC)"
    )
    ctes = f"WITH pur AS (SELECT *, {rank} AS _rn FROM bronze_purchases)"
    from_clause = "FROM pur p"
    where_clause = "WHERE p._rn = 1"
    if det:
        cleaned = ", ".join(f"{_clean(c)} AS {c}" for c in _DETAIL_TEXT_COLS)
        ctes += (
            f", det AS (SELECT business_unit, purchase_document, "
            f"CAST(version AS INTEGER) AS version, {cleaned}, merchandise_amount, "
            f"freight_tax_misc, grand_total, {rank} AS _rn FROM {det})"
        )
        from_clause += (
            " LEFT JOIN det d ON d.business_unit = p.business_unit "
            "AND d.purchase_document = p.purchase_document AND d._rn = 1"
        )
    con.execute(
        f"""
        CREATE TABLE silver_document AS
        {ctes}
        SELECT
          p.business_unit,
          p.purchase_document,
          COALESCE({d_col("department_name")}, p.department_name, 'Unknown') AS department_name,
          COALESCE(p.supplier_id, 'UNKNOWN')                                 AS supplier_id,
          -- Name from the summary, which carries exactly one per supplier_id;
          -- the drill-down's name varies per document (DBAs, remit-to names) and
          -- split 65 canonical suppliers into several rows (LA County showed as
          -- "CA COURT ASSOCIATION INC" on its app page, 2026-10 review).
          COALESCE(p.supplier_name, {d_col("supplier_name")}, 'Unknown')     AS supplier_name,
          COALESCE({d_col("buyer_name")}, p.buyer_name, 'Unknown')           AS buyer_name,
          COALESCE({d_col("buyer_email")}, p.buyer_email, '')                AS buyer_email,
          -- acquisition type: prefer drill-down; else the summary. BOTH can carry
          -- the combined "Type_SubType" string (the drill-down does for every
          -- NON-IT Services doc), so both are split -- the unsplit drill value hid
          -- 42% of contract value from acquisition_type filters (2026-10).
          COALESCE(
            {_acq_type(d_col("acquisition_type"))},
            {_acq_type("p.acquisition_type_sub_type")},
            'Unknown') AS acquisition_type,
          COALESCE(
            {_acq_sub_type(d_col("acquisition_type"))},
            {_acq_sub_type("p.acquisition_type_sub_type")},
            'N/A') AS acquisition_sub_type,
          COALESCE({d_col("acquisition_method")}, p.acquisition_method, 'Unknown') AS acquisition_method,
          CASE
            WHEN COALESCE({d_col("acquisition_method")}, p.acquisition_method) LIKE '%NON-COMPETITIVELY BID%'
              THEN 'Non-Competitive'
            WHEN COALESCE({d_col("acquisition_method")}, p.acquisition_method) LIKE '%COMPETITIVE%'
              THEN 'Competitive'
            ELSE 'Other' END AS competitive_flag,
          COALESCE({d_col("status")}, p.status)               AS status,
          CAST(COALESCE({d_col("version")}, p.version) AS INTEGER) AS version,
          {d_raw("bill_code")}                                AS bill_code,
          COALESCE({d_col("lpa_contract_id")}, p.lpa_contract_id) AS lpa_contract_id,
          COALESCE({d_col("start_date")}, p.start_date)       AS start_date,
          COALESCE({d_col("end_date")}, p.end_date)           AS end_date,
          -- What the contract is for: the summary's title for its first item, on
          -- every document (line items exist only for drilled ones). Current
          -- version's title, like every other summary field here.
          NULLIF(TRIM(p.first_item_title), '')                AS first_item_title,
          {d_raw("merchandise_amount")}                       AS merchandise_amount,
          {d_raw("freight_tax_misc")}                         AS freight_tax_misc,
          -- Contract value: the summary's figure, which is what an SCPRS search
          -- returns, at every version. Even at the SAME version the PO Details
          -- header can disagree (live-checked 2026-10-29: 3 of 8 drills were
          -- simply out of date, and 5 had the site's two pages disagreeing,
          -- 2 of them showing $0.00 on PO Details). The drill only fills a gap.
          COALESCE(p.grand_total, {d_col("grand_total")})     AS grand_total,
          CASE WHEN {("d.purchase_document" if det else "NULL")} IS NOT NULL THEN 1 ELSE 0 END
                                                              AS is_enriched,
          -- drilled at an older version than the summary now shows (re-drill due)
          CASE WHEN {("d.purchase_document" if det else "NULL")} IS NOT NULL
                    AND NOT {fresh if det else "1"} THEN 1 ELSE 0 END
                                                              AS detail_is_stale,
          -- classification available for ALL docs (drill-down POs are enriched-only)
          CASE WHEN p.associated_pos IS NOT NULL AND TRIM(p.associated_pos) <> ''
               THEN 1 ELSE 0 END                              AS has_associated_pos
        {from_clause}
        {where_clause}
        """
    )

    # -- silver_line
    con.execute("DROP TABLE IF EXISTS silver_line")
    if have_lines:
        _build_silver_line(con)
    else:  # no enriched lines yet: empty table with the full schema downstream expects
        con.execute(
            "CREATE TABLE silver_line (business_unit TEXT, purchase_document TEXT, "
            "line_number INTEGER, item_id TEXT, item_description TEXT, unspsc TEXT, "
            "unspsc_description TEXT, unit_of_measure TEXT, quantity REAL, unit_price REAL, "
            "line_amount REAL, line_status TEXT)"
        )

    # -- silver_associated_po
    con.execute("DROP TABLE IF EXISTS silver_associated_po")
    if have_pos:
        con.execute(
            """
            CREATE TABLE silver_associated_po AS
            SELECT DISTINCT business_unit, purchase_document, po_id, buyer, start_date,
                   po_total, po_status
            FROM (
              SELECT business_unit, purchase_document, po_id,
                     COALESCE(NULLIF(NULLIF(TRIM(buyer), ''), 'N/A'), 'Unknown') AS buyer,
                     start_date,
                     CAST(po_total AS REAL) AS po_total, po_status,
                     CAST(COALESCE(document_version, '-1') AS INTEGER) AS _v,
                     MAX(CAST(COALESCE(document_version, '-1') AS INTEGER))
                       OVER (PARTITION BY business_unit, purchase_document) AS _maxv
              FROM bronze_document_pos
            )
            WHERE _v = _maxv
            """
        )
    else:  # no enriched POs yet: empty table with the full schema downstream expects
        con.execute(
            "CREATE TABLE silver_associated_po (business_unit TEXT, purchase_document TEXT, "
            "po_id TEXT, buyer TEXT, start_date TEXT, po_total REAL, po_status TEXT)"
        )

    # attach line/PO counts from the deduped, version-correct silver tables in one
    # pass each (UPDATE ... FROM aggregate; avoids a per-row correlated subquery)
    for col, tbl in (
        ("line_count", "silver_line"),
        ("associated_po_count", "silver_associated_po"),
    ):
        con.execute(f"ALTER TABLE silver_document ADD COLUMN {col} INTEGER DEFAULT 0")
        con.execute(
            f"UPDATE silver_document SET {col} = c.n FROM "
            f"(SELECT business_unit, purchase_document, COUNT(*) AS n FROM {tbl} "
            f"GROUP BY business_unit, purchase_document) c "
            f"WHERE silver_document.business_unit = c.business_unit "
            f"AND silver_document.purchase_document = c.purchase_document"
        )

    # data-quality flag: enriched line items should reconcile to merchandise amount.
    # Only checked when the header reports a non-zero merchandise amount -- some
    # older contracts carry $0 header totals with the value in the line items, so
    # there is nothing to reconcile against (flag stays NULL, not a failure).
    # Checked only for enriched documents with a non-zero merchandise amount
    # (others keep the column's NULL default -- nothing to reconcile). Two
    # linear passes (aggregate-once + UPDATE ... FROM, same shape as the
    # line_count update above): the old per-row correlated subquery got no
    # automatic index, so SQLite re-scanned silver_line for every enriched
    # document -- O(enriched docs x lines), both of which grow with every
    # enrich run. That term alone pushed the silver build past the refresh
    # backstop in 2026-08. Pass 1 also covers docs with NO silver_line rows
    # (old COALESCE(subquery, 0) semantics: reconcile against 0).
    con.execute("ALTER TABLE silver_document ADD COLUMN dq_line_reconciles INTEGER")
    con.execute(
        """UPDATE silver_document SET dq_line_reconciles =
             CASE WHEN ABS(merchandise_amount) < 1 THEN 1 ELSE 0 END
           WHERE is_enriched = 1 AND COALESCE(merchandise_amount, 0) <> 0"""
    )
    con.execute(
        """UPDATE silver_document SET dq_line_reconciles =
             CASE WHEN ABS(COALESCE(s.line_total, 0) - merchandise_amount) < 1
                  THEN 1 ELSE 0 END
           FROM (SELECT business_unit, purchase_document,
                        SUM(line_amount) AS line_total
                 FROM silver_line
                 GROUP BY business_unit, purchase_document) s
           WHERE silver_document.business_unit = s.business_unit
             AND silver_document.purchase_document = s.purchase_document
             AND silver_document.is_enriched = 1
             AND COALESCE(silver_document.merchandise_amount, 0) <> 0"""
    )
    # surrogate key + audit columns (+ CLOB on the long free-text line columns)
    _finalize(con, "silver_document", "document_sk", batch, ts)
    _finalize(
        con,
        "silver_line",
        "line_sk",
        batch,
        ts,
        clob_cols=("item_description", "unspsc_description"),
    )
    _finalize(con, "silver_associated_po", "po_sk", batch, ts)
    return {
        t: _count(con, t)
        for t in ("silver_department", "silver_document", "silver_line", "silver_associated_po")
    }


# --------------------------------------------------------------------------- #
# Gold: Kimball star schema (surrogate-keyed dims + facts + marts)
# --------------------------------------------------------------------------- #
REFERENCES_DIR = Path(__file__).resolve().parent.parent / "references"
AWARD_METHODS_CSV = REFERENCES_DIR / "award_methods.csv"
CONTRACT_FLAGS_CSV = REFERENCES_DIR / "contract_flags.csv"
# Rules that reclassify a whole pattern rather than one reviewed contract: a department,
# an SCM code and a public-recipient name pattern (e.g. the Department of Education's
# K-12 apportionments paid to county treasurers) -> a class, each with its evidence.
ASSISTANCE_RULES_CSV = REFERENCES_DIR / "assistance_rules.csv"


def _load_award_references(con: sqlite3.Connection) -> None:
    """TEMP tables from the governed references: every SCPRS acquisition method's State
    Contracting Manual code, family and class (C competitive, L leveraged agreement,
    N non-competitive, X not procurement, U unknown), and reviewed outliers' class override.
    TEMP so they never reach the warehouse file; the classes land on dim_acquisition and
    fact_document instead (both copied to the serve DB)."""
    import csv

    con.execute("DROP TABLE IF EXISTS temp.ref_award_method")
    con.execute(
        "CREATE TEMP TABLE ref_award_method (acquisition_method TEXT PRIMARY KEY, "
        "scm_code TEXT, award_family TEXT, award_class TEXT)"
    )
    with open(AWARD_METHODS_CSV, encoding="utf-8", newline="") as f:
        con.executemany(
            "INSERT INTO temp.ref_award_method VALUES (?, ?, ?, ?)",
            [
                (r["acquisition_method"], r["scm_code"] or None, r["family"], r["award_class"])
                for r in csv.DictReader(f)
            ],
        )
    con.execute("DROP TABLE IF EXISTS temp.ref_contract_flag")
    con.execute(
        "CREATE TEMP TABLE ref_contract_flag (business_unit TEXT, purchase_document TEXT, "
        "award_class TEXT, flag TEXT, PRIMARY KEY (business_unit, purchase_document))"
    )
    with open(CONTRACT_FLAGS_CSV, encoding="utf-8", newline="") as f:
        con.executemany(
            "INSERT INTO temp.ref_contract_flag VALUES (?, ?, ?, ?)",
            [
                (r["business_unit"], r["purchase_document"], r["award_class"], r["flag"])
                for r in csv.DictReader(f)
            ],
        )
    _apply_assistance_rules(con)


def _apply_assistance_rules(con: sqlite3.Connection) -> None:
    """Add rule-matched documents to temp.ref_contract_flag. A reviewed per-contract flag
    (inserted first) always wins; the rule only fills documents that have none. Matching is
    on the silver document's business unit, its method's SCM code and its supplier name."""
    if not ASSISTANCE_RULES_CSV.exists():
        return
    with open(ASSISTANCE_RULES_CSV, encoding="utf-8", newline="") as f:
        rules = list(csv.DictReader(f))
    for r in rules:
        include = re.compile(r["payee_pattern"])
        exclude = re.compile(r["exclude_pattern"]) if r["exclude_pattern"] else None
        rows = con.execute(
            "SELECT s.purchase_document, s.supplier_name FROM silver_document s "
            "JOIN temp.ref_award_method m ON m.acquisition_method = s.acquisition_method "
            "WHERE s.business_unit = ? AND m.scm_code = ?",
            (r["business_unit"], r["scm_code"]),
        ).fetchall()
        hits = [
            (r["business_unit"], doc, r["award_class"], r["flag"])
            for doc, name in rows
            if include.search((name or "").upper())
            and not (exclude and exclude.search((name or "").upper()))
        ]
        con.executemany("INSERT OR IGNORE INTO temp.ref_contract_flag VALUES (?, ?, ?, ?)", hits)


def _build_superseded(con: sqlite3.Connection) -> None:
    """gold_superseded_registration: legacy documents re-registered under a prefixed number
    (src/registrations.py). They are kept here, labelled with what supersedes them, and left
    out of every fact so no total counts the agreement twice. A TABLE, not a view, so it
    reaches the serve DB (silver is not copied there)."""
    rows = [
        dict(
            zip(
                ("business_unit", "purchase_document", "supplier_name", "start_date"),
                r,
                strict=True,
            )
        )
        for r in con.execute(
            "SELECT business_unit, purchase_document, supplier_name, start_date FROM silver_document"
        )
    ]
    pairs = registrations.superseded_pairs(rows)
    con.execute("DROP TABLE IF EXISTS temp.ref_superseded")
    con.execute(
        "CREATE TEMP TABLE ref_superseded (business_unit TEXT, purchase_document TEXT, "
        "superseded_by TEXT, rule TEXT, PRIMARY KEY (business_unit, purchase_document))"
    )
    con.executemany(
        "INSERT INTO temp.ref_superseded VALUES (?, ?, ?, ?)",
        [
            (p["business_unit"], p["purchase_document"], p["superseded_by"], p["rule"])
            for p in pairs
        ],
    )
    con.execute("DROP TABLE IF EXISTS gold_superseded_registration")
    con.execute(
        """
        CREATE TABLE gold_superseded_registration AS
        SELECT s.business_unit, s.department_name, s.purchase_document, s.version,
               s.supplier_name, s.acquisition_method, s.start_date, s.status,
               s.first_item_title, s.grand_total,
               x.superseded_by, k.version AS superseded_by_version,
               k.grand_total AS superseded_by_total, x.rule
        FROM temp.ref_superseded x
        JOIN silver_document s ON s.business_unit = x.business_unit
             AND s.purchase_document = x.purchase_document
        JOIN silver_document k ON k.business_unit = x.business_unit
             AND k.purchase_document = x.superseded_by
        """
    )


def build_gold(con: sqlite3.Connection, batch: str, ts: str) -> dict:
    _load_award_references(con)
    _build_superseded(con)
    # -- dim_date (spine over the observed date range, plus an Unknown member)
    con.execute("DROP TABLE IF EXISTS dim_date")
    con.execute(
        "CREATE TABLE dim_date (date_key INTEGER PRIMARY KEY, full_date TEXT, year INTEGER, "
        "quarter INTEGER, month INTEGER, month_name TEXT, day INTEGER, day_of_week TEXT, "
        "fiscal_year INTEGER, fiscal_quarter INTEGER)"
    )
    con.execute(
        "INSERT INTO dim_date VALUES (0, NULL, NULL, NULL, NULL, 'Unknown', NULL, NULL, NULL, NULL)"
    )
    bounds = con.execute(
        "SELECT MIN(d), MAX(d) FROM ("
        "  SELECT start_date d FROM silver_document WHERE start_date LIKE '____-__-__'"
        "  UNION SELECT start_date FROM silver_associated_po WHERE start_date LIKE '____-__-__')"
    ).fetchone()
    if bounds and bounds[0]:
        con.execute(
            """
            WITH RECURSIVE dates(dt) AS (
              SELECT ? UNION ALL SELECT date(dt, '+1 day') FROM dates WHERE dt < ?
            )
            INSERT INTO dim_date
            SELECT CAST(strftime('%Y%m%d', dt) AS INTEGER), dt,
                   CAST(strftime('%Y', dt) AS INTEGER),
                   (CAST(strftime('%m', dt) AS INTEGER) + 2) / 3,
                   CAST(strftime('%m', dt) AS INTEGER),
                   CASE strftime('%m', dt)
                     WHEN '01' THEN 'Jan' WHEN '02' THEN 'Feb' WHEN '03' THEN 'Mar'
                     WHEN '04' THEN 'Apr' WHEN '05' THEN 'May' WHEN '06' THEN 'Jun'
                     WHEN '07' THEN 'Jul' WHEN '08' THEN 'Aug' WHEN '09' THEN 'Sep'
                     WHEN '10' THEN 'Oct' WHEN '11' THEN 'Nov' ELSE 'Dec' END,
                   CAST(strftime('%d', dt) AS INTEGER),
                   CASE strftime('%w', dt)
                     WHEN '0' THEN 'Sun' WHEN '1' THEN 'Mon' WHEN '2' THEN 'Tue'
                     WHEN '3' THEN 'Wed' WHEN '4' THEN 'Thu' WHEN '5' THEN 'Fri' ELSE 'Sat' END,
                   -- California fiscal year runs Jul 1 - Jun 30; FY label = the
                   -- calendar year it ends in (so Jul 2021 -> FY2022).
                   CAST(strftime('%Y', dt) AS INTEGER)
                     + (CASE WHEN CAST(strftime('%m', dt) AS INTEGER) >= 7 THEN 1 ELSE 0 END),
                   (((CAST(strftime('%m', dt) AS INTEGER) + 5) % 12) / 3) + 1
            FROM dates
            """,
            (bounds[0], bounds[1]),
        )

    # -- conformed dimensions with surrogate keys
    _build_dim(
        con,
        "dim_department",
        "dept_key",
        ["business_unit", "department_name"],
        "SELECT business_unit, department_name FROM silver_department",
        ts,
    )
    _build_dim(
        con,
        "dim_supplier",
        "supplier_key",
        ["supplier_id", "supplier_name"],
        "SELECT DISTINCT supplier_id, supplier_name FROM silver_document",
        ts,
    )
    _apply_supplier_master(con)  # canonical entity + parent attributes on dim_supplier
    _build_dim(
        con,
        "dim_buyer",
        "buyer_key",
        ["buyer_name", "buyer_email"],
        "SELECT DISTINCT buyer_name, buyer_email FROM silver_document",
        ts,
    )
    _build_dim(
        con,
        "dim_acquisition",
        "acq_key",
        [
            "acquisition_type",
            "acquisition_sub_type",
            "acquisition_method",
            "competitive_flag",
            "scm_code",
            "award_family",
            "award_class",
        ],
        # competitive_flag is the legacy string match (it calls Fair and Reasonable
        # competitive); award_class is the governed one (SCM code lists 14-01/15-01/16-01,
        # references/award_methods.csv). An unmapped method is class U, caught by DQ.
        "SELECT DISTINCT s.acquisition_type, s.acquisition_sub_type, s.acquisition_method, "
        "s.competitive_flag, r.scm_code AS scm_code, "
        "COALESCE(r.award_family, 'Unknown') AS award_family, "
        "COALESCE(r.award_class, 'U') AS award_class FROM silver_document s "
        "LEFT JOIN temp.ref_award_method r ON r.acquisition_method = s.acquisition_method",
        ts,
    )
    _build_dim(
        con,
        "dim_unspsc",
        "unspsc_key",
        ["unspsc", "unspsc_description"],
        "SELECT DISTINCT unspsc, unspsc_description FROM silver_line",
        ts,
        clob_cols=("unspsc_description",),
    )

    # -- fact_document (grain: one purchase document)
    con.execute("DROP TABLE IF EXISTS fact_document")
    con.execute(
        """
        CREATE TABLE fact_document AS
        SELECT
          s.business_unit || '|' || s.purchase_document AS document_bk,   -- degenerate key
          s.purchase_document, s.bill_code, s.status, s.version, s.is_enriched,
          s.has_associated_pos,
          s.first_item_title,                                  -- degenerate attribute
          -- Term end, degenerate too: dim_date spans the observed START dates only,
          -- and terms run years past them, so a key would collapse to Unknown.
          -- Non-ISO text (DQ document_end_date_not_iso) becomes NULL.
          CASE WHEN s.end_date LIKE '____-__-__' THEN s.end_date END AS end_date,
          COALESCE(dt.date_key, 0)  AS start_date_key,
          dep.dept_key, sup.supplier_key, buy.buyer_key, acq.acq_key,
          s.merchandise_amount, s.freight_tax_misc, s.grand_total,
          s.line_count, s.associated_po_count, s.dq_line_reconciles,
          cf.award_class AS award_class_override,   -- references/contract_flags.csv
          cf.flag AS contract_flag
        FROM silver_document s
        LEFT JOIN temp.ref_contract_flag cf ON cf.business_unit = s.business_unit
             AND cf.purchase_document = s.purchase_document
        LEFT JOIN dim_date dt  ON dt.full_date = s.start_date
        LEFT JOIN dim_department dep ON dep.business_unit = s.business_unit
        LEFT JOIN dim_supplier sup ON sup.supplier_id = s.supplier_id AND sup.supplier_name = s.supplier_name
        LEFT JOIN dim_buyer buy ON buy.buyer_name = s.buyer_name AND buy.buyer_email = s.buyer_email
        LEFT JOIN dim_acquisition acq ON acq.acquisition_type = s.acquisition_type
             AND acq.acquisition_sub_type = s.acquisition_sub_type
             AND acq.acquisition_method = s.acquisition_method
             AND acq.competitive_flag = s.competitive_flag
        WHERE NOT EXISTS (SELECT 1 FROM temp.ref_superseded x   -- counted once, see
             WHERE x.business_unit = s.business_unit         -- gold_superseded_registration
               AND x.purchase_document = s.purchase_document)
        """
    )

    # -- fact_line (grain: one document line item; doc-level dims inherited from parent)
    con.execute("DROP TABLE IF EXISTS fact_line")
    con.execute(
        """
        CREATE TABLE fact_line AS
        SELECT
          l.business_unit || '|' || l.purchase_document AS document_bk,
          l.purchase_document, l.line_number, l.line_status,
          l.item_description,   -- degenerate attribute: free-text line description
          COALESCE(dt.date_key, 0) AS start_date_key,
          dep.dept_key, sup.supplier_key, buy.buyer_key, acq.acq_key, uns.unspsc_key,
          l.quantity, l.unit_price, l.line_amount
        FROM silver_line l
        JOIN silver_document s ON s.business_unit = l.business_unit
             AND s.purchase_document = l.purchase_document
        LEFT JOIN dim_date dt  ON dt.full_date = s.start_date
        LEFT JOIN dim_department dep ON dep.business_unit = s.business_unit
        LEFT JOIN dim_supplier sup ON sup.supplier_id = s.supplier_id AND sup.supplier_name = s.supplier_name
        LEFT JOIN dim_buyer buy ON buy.buyer_name = s.buyer_name AND buy.buyer_email = s.buyer_email
        LEFT JOIN dim_acquisition acq ON acq.acquisition_type = s.acquisition_type
             AND acq.acquisition_sub_type = s.acquisition_sub_type
             AND acq.acquisition_method = s.acquisition_method
             AND acq.competitive_flag = s.competitive_flag
        LEFT JOIN dim_unspsc uns ON uns.unspsc = l.unspsc AND uns.unspsc_description = l.unspsc_description
        WHERE NOT EXISTS (SELECT 1 FROM temp.ref_superseded x   -- counted once, see
             WHERE x.business_unit = l.business_unit         -- gold_superseded_registration
               AND x.purchase_document = l.purchase_document)
        """
    )

    # -- fact_associated_po (grain: one associated PO transaction)
    con.execute("DROP TABLE IF EXISTS fact_associated_po")
    con.execute(
        """
        CREATE TABLE fact_associated_po AS
        SELECT
          a.business_unit || '|' || a.purchase_document AS document_bk,
          a.purchase_document, a.po_id, a.po_status,
          COALESCE(dt.date_key, 0) AS start_date_key,
          dep.dept_key,
          a.po_total
        FROM silver_associated_po a
        -- same population as fact_line: drill rows whose document is no longer in
        -- the summary are orphans (counted by the orphan_drill_rows check)
        JOIN silver_document s ON s.business_unit = a.business_unit
             AND s.purchase_document = a.purchase_document
        LEFT JOIN dim_date dt ON dt.full_date = a.start_date
        LEFT JOIN dim_department dep ON dep.business_unit = a.business_unit
        WHERE NOT EXISTS (SELECT 1 FROM temp.ref_superseded x   -- counted once, see
             WHERE x.business_unit = a.business_unit         -- gold_superseded_registration
               AND x.purchase_document = a.purchase_document)
        """
    )

    # surrogate key + audit columns on the facts (CLOB on the free-text line desc)
    _finalize(con, "fact_document", "document_sk", batch, ts)
    _finalize(con, "fact_line", "line_sk", batch, ts, clob_cols=("item_description",))
    _finalize(con, "fact_associated_po", "po_sk", batch, ts)
    _abbreviate_gold(con, load_abbreviations())  # abbreviate physical cols + build lv_ views
    _resolve_side_input_suppliers(con)  # stamp CMAS/eProcure rows with canonical suppliers
    _build_marts(con)
    return {
        t: _count(con, t)
        for t in (
            "dim_date",
            "dim_department",
            "dim_supplier",
            "dim_buyer",
            "dim_acquisition",
            "dim_unspsc",
            "fact_document",
            "fact_line",
            "fact_associated_po",
        )
    }


def _apply_supplier_master(con, master: dict | None = None) -> None:
    """Add canonical-entity attributes to dim_supplier from the curated crosswalk.

    Every supplier defaults to being its own canonical entity; the crosswalk
    (references/supplier_master.csv) remaps duplicate registrations of one vendor
    to a shared canonical_id/canonical_name and tags corporate parents. The parent
    is then propagated to every registration of the same canonical entity so any
    grouping by canonical_id sees it. A canonical entity has one name: the canonical
    registration itself is often not in the crosswalk, and its own spelling would split
    the entity in every mart grouped by id and name.
    """
    master = supplier_master.load_master() if master is None else master
    for col in ("canonical_id", "canonical_name", "parent_name"):
        con.execute(f"ALTER TABLE dim_supplier ADD COLUMN {col} TEXT")  # noqa: S608 - constants
    con.execute(
        "UPDATE dim_supplier SET canonical_id = supplier_id, canonical_name = "
        "CASE WHEN supplier_id = 'UNKNOWN' THEN ? ELSE supplier_name END",
        (UNKNOWN_SUPPLIER_NAME,),
    )
    con.execute(
        "CREATE TEMP TABLE _xref (supplier_id TEXT PRIMARY KEY, canonical_id TEXT, "
        "canonical_name TEXT, parent_name TEXT)"
    )
    con.executemany(
        "INSERT OR REPLACE INTO _xref VALUES (?, ?, ?, ?)",
        [
            (sid, v["canonical_id"], v["canonical_name"] or None, v["parent_name"])
            for sid, v in master.items()
        ],
    )
    # Remap the registrations named in the crosswalk (values bound; names literal).
    con.execute(
        "UPDATE dim_supplier SET "
        "  canonical_id = COALESCE("
        "    (SELECT x.canonical_id FROM _xref x WHERE x.supplier_id = dim_supplier.supplier_id),"
        "    canonical_id), "
        "  canonical_name = COALESCE("
        "    (SELECT x.canonical_name FROM _xref x WHERE x.supplier_id = dim_supplier.supplier_id),"
        "    canonical_name), "
        "  parent_name = "
        "    (SELECT x.parent_name FROM _xref x WHERE x.supplier_id = dim_supplier.supplier_id) "
        "WHERE supplier_id IN (SELECT supplier_id FROM _xref)"
    )
    # Propagate a parent to every sibling registration of the same canonical
    # entity. Aggregated once and joined: the per-row correlated MAX over an
    # unindexed canonical_id was quadratic (95s at 62.6K suppliers, 2026-10).
    con.execute(
        "UPDATE dim_supplier SET parent_name = p.parent_name "
        "FROM (SELECT canonical_id, MAX(parent_name) AS parent_name FROM dim_supplier "
        "      WHERE parent_name IS NOT NULL GROUP BY canonical_id) AS p "
        "WHERE dim_supplier.canonical_id = p.canonical_id AND dim_supplier.parent_name IS NULL"
    )
    # The curated spelling wins where there is one.
    con.execute(
        "UPDATE dim_supplier SET canonical_name = n.canonical_name "
        "FROM (SELECT d.canonical_id, "
        "      COALESCE(MAX(x.canonical_name), MAX(d.canonical_name)) AS canonical_name "
        "      FROM dim_supplier d LEFT JOIN _xref x ON x.supplier_id = d.supplier_id "
        "      GROUP BY d.canonical_id HAVING COUNT(DISTINCT d.canonical_name) > 1) AS n "
        "WHERE dim_supplier.canonical_id = n.canonical_id"
    )
    con.execute("DROP TABLE _xref")


def _build_dim(con, table, key, natural_cols, distinct_sql, ts, clob_cols=()):
    con.execute(f"DROP TABLE IF EXISTS {table}")
    cols = ", ".join(natural_cols)
    # Explicit typed DDL (not CREATE AS SELECT) so the surrogate key is a real
    # INTEGER PRIMARY KEY and long-text columns can be declared CLOB.
    coldefs = ", ".join(f"{c} {'CLOB' if c in clob_cols else 'TEXT'}" for c in natural_cols)
    con.execute(
        f"CREATE TABLE {table} ({key} INTEGER PRIMARY KEY, {coldefs}, "  # noqa: S608 - constants
        "dw_loaded_at TEXT)"
    )
    con.execute(
        f"INSERT INTO {table} ({key}, {cols}, dw_loaded_at) "  # noqa: S608 - internal constants
        f"SELECT ROW_NUMBER() OVER (ORDER BY {cols}), {cols}, ? FROM ({distinct_sql})",
        (ts,),
    )
    con.execute(f"CREATE UNIQUE INDEX ix_{table} ON {table}({cols})")  # noqa: S608


def _finalize(con, table, sk, batch, ts, clob_cols=()):
    """Rebuild a full-refresh table with a surrogate PK + audit + CLOB long-text.

    Adds an INTEGER PRIMARY KEY `sk` (auto-assigned), `dw_batch_id`/`dw_loaded_at`
    audit columns, and re-declares any `clob_cols` as CLOB (TEXT affinity in SQLite;
    portable to Oracle/Postgres). Every other column keeps its existing declared
    type, so numeric affinity is preserved. Call before the abbreviation pass.
    """
    info = con.execute(f'PRAGMA table_info("{table}")').fetchall()  # cid,name,type,notnull,dflt,pk
    names = [r[1] for r in info]
    defs = [f"{sk} INTEGER PRIMARY KEY"]
    for _cid, name, typ, *_rest in info:
        col_type = "CLOB" if name in clob_cols else typ
        defs.append(f'"{name}" {col_type}'.rstrip())
    defs += ["dw_batch_id TEXT", "dw_loaded_at TEXT"]
    collist = ", ".join(f'"{n}"' for n in names)
    con.execute(f"DROP TABLE IF EXISTS {table}__new")
    con.execute(f"CREATE TABLE {table}__new ({', '.join(defs)})")  # noqa: S608 - internal constants
    con.execute(
        f"INSERT INTO {table}__new ({collist}, dw_batch_id, dw_loaded_at) "  # noqa: S608
        f"SELECT {collist}, ?, ? FROM {table}",
        (batch, ts),
    )
    con.execute(f"DROP TABLE {table}")
    con.execute(f"ALTER TABLE {table}__new RENAME TO {table}")


# Physical gold tables whose columns are abbreviated. Marts and DQ read them via
# the friendly-named lv_ views (see _to_logical_views), so their SQL stays logical.
_GOLD_TABLES = (
    "dim_date",
    "dim_department",
    "dim_supplier",
    "dim_buyer",
    "dim_acquisition",
    "dim_unspsc",
    "fact_document",
    "fact_line",
    "fact_associated_po",
)


def _to_logical_views(sql: str) -> str:
    """Point a query at the friendly lv_ views instead of the abbreviated tables.

    Replaces each gold table name with its lv_ alias as a whole word. The table
    names are distinctive tokens (columns never share them), so this is safe and
    lets marts / DQ keep referencing logical column names.
    """
    for t in _GOLD_TABLES:
        sql = re.sub(rf"\b{t}\b", f"lv_{t}", sql)
    return sql


def _abbreviate_gold(con, abbr: dict[str, str]) -> None:
    """Abbreviate physical columns of the gold dim_/fact_ tables per the dictionary.

    Renames each column to its standardized form, then (re)creates a friendly-named
    view `lv_<table>` that aliases the abbreviated columns back to their logical
    names for the marts / DQ to read, and records the full mapping in
    `gold_data_dictionary`. Dependent views are dropped first so the renames (which
    SQLite would otherwise reject for breaking a view) have nothing to break.
    """
    for (view,) in con.execute(
        "SELECT name FROM sqlite_master WHERE type='view' "
        "AND (name LIKE 'gold_%' OR name LIKE 'lv_%')"
    ).fetchall():
        con.execute(f"DROP VIEW IF EXISTS {view}")  # noqa: S608 - internal view names
    con.execute("DROP TABLE IF EXISTS gold_data_dictionary")
    con.execute(
        "CREATE TABLE gold_data_dictionary (table_name TEXT, logical_name TEXT, physical_name TEXT)"
    )
    dd_rows = []
    for t in _GOLD_TABLES:
        logical_cols = [r[1] for r in con.execute(f"PRAGMA table_info({t})")]
        physical = {}
        for c in logical_cols:
            p = abbreviate(c, abbr)
            if p != c and p in physical.values():
                raise ValueError(f"abbreviation collision in {t}: '{c}' and another map to '{p}'")
            if p != c:
                con.execute(f'ALTER TABLE {t} RENAME COLUMN "{c}" TO "{p}"')  # noqa: S608
            physical[c] = p
            dd_rows.append((t, c, p))
        select = ", ".join(f'"{physical[c]}" AS "{c}"' for c in logical_cols)
        con.execute(f"DROP VIEW IF EXISTS lv_{t}")
        con.execute(f"CREATE VIEW lv_{t} AS SELECT {select} FROM {t}")  # noqa: S608
    con.executemany("INSERT INTO gold_data_dictionary VALUES (?, ?, ?)", dd_rows)


def _build_marts(con):
    marts = {
        "gold_supplier_spend": """
            SELECT sup.supplier_id, sup.supplier_name,
                   COUNT(*) AS document_count, SUM(f.grand_total) AS total_value
            FROM fact_document f JOIN dim_supplier sup ON sup.supplier_key = f.supplier_key
            GROUP BY sup.supplier_id, sup.supplier_name""",
        "gold_monthly_spend": """
            SELECT d.year, d.month, d.month_name,
                   COUNT(*) AS document_count, SUM(f.grand_total) AS total_value
            FROM fact_document f JOIN dim_date d ON d.date_key = f.start_date_key
            GROUP BY d.year, d.month, d.month_name""",
        "gold_acquisition_spend": """
            SELECT a.acquisition_type, a.acquisition_method, a.competitive_flag,
                   COUNT(*) AS document_count, SUM(f.grand_total) AS total_value
            FROM fact_document f JOIN dim_acquisition a ON a.acq_key = f.acq_key
            GROUP BY a.acquisition_type, a.acquisition_method, a.competitive_flag""",
        "gold_unspsc_spend": """
            SELECT u.unspsc, u.unspsc_description,
                   COUNT(*) AS line_count, SUM(f.line_amount) AS total_value
            FROM fact_line f JOIN dim_unspsc u ON u.unspsc_key = f.unspsc_key
            GROUP BY u.unspsc, u.unspsc_description""",
        "gold_contract_vs_standalone": """
            SELECT CASE WHEN has_associated_pos = 1 THEN 'contract (has POs)'
                        ELSE 'standalone' END AS document_type,
                   COUNT(*) AS document_count, SUM(grand_total) AS total_value,
                   ROUND(AVG(grand_total), 0) AS avg_value
            FROM fact_document GROUP BY document_type""",
        # -- competitive intelligence --------------------------------------- #
        # Vendor scorecard: volume, reach, and how "captured" the awards are.
        "gold_supplier_profile": """
            SELECT s.supplier_id, s.supplier_name,
                   COUNT(*) AS award_count,
                   ROUND(SUM(f.grand_total), 0) AS total_value,
                   ROUND(AVG(f.grand_total), 0) AS avg_award,
                   COUNT(DISTINCT f.dept_key) AS department_count,
                   MIN(dd.full_date) AS first_award, MAX(dd.full_date) AS last_award,
                   SUM(f.has_associated_pos) AS contract_count,
                   -- Governed classes (SCM code lists): non-competitive value over
                   -- procurement value (classes C, L, N); class X and U are neither.
                   ROUND(100.0 * SUM(CASE WHEN COALESCE(f.award_class_override, a.award_class)
                         = 'N' THEN f.grand_total ELSE 0 END)
                         / NULLIF(SUM(CASE WHEN COALESCE(f.award_class_override, a.award_class)
                         IN ('C', 'L', 'N') THEN f.grand_total ELSE 0 END), 0), 1)
                         AS pct_noncompetitive_value
            FROM fact_document f
            JOIN dim_supplier s ON s.supplier_key = f.supplier_key
            JOIN dim_acquisition a ON a.acq_key = f.acq_key
            LEFT JOIN dim_date dd ON dd.date_key = f.start_date_key
            GROUP BY s.supplier_id, s.supplier_name""",
        # Spend rolled up to the canonical vendor (merges duplicate supplier_ids).
        # registration_count > 1 means several SCPRS ids were consolidated here.
        "gold_canonical_supplier_spend": """
            SELECT s.canonical_id, s.canonical_name,
                   COUNT(DISTINCT s.supplier_id) AS registration_count,
                   COUNT(*) AS document_count, ROUND(SUM(f.grand_total), 0) AS total_value
            FROM fact_document f JOIN dim_supplier s ON s.supplier_key = f.supplier_key
            GROUP BY s.canonical_id, s.canonical_name""",
        # Canonical vendor scorecard: deduped metrics + parent + web firmographics.
        # award_count / total_value cover everything registered in SCPRS; procurement_*
        # leave out award classes X and Q (the gold_procurement rule) and are the headline
        # to show beside a breakdown of gold_procurement (check supplier_headline_reconciles).
        "gold_supplier_master": """
            WITH agg AS (
              SELECT s.canonical_id, s.canonical_name, MAX(s.parent_name) AS parent_name,
                     COUNT(DISTINCT s.supplier_id) AS registration_count,
                     COUNT(*) AS award_count, ROUND(SUM(f.grand_total), 0) AS total_value,
                     COUNT(DISTINCT f.dept_key) AS department_count,
                     SUM(CASE WHEN COALESCE(f.award_class_override, a.award_class)
                         NOT IN ('X', 'Q') THEN 1 ELSE 0 END) AS procurement_count,
                     ROUND(SUM(CASE WHEN COALESCE(f.award_class_override, a.award_class)
                         NOT IN ('X', 'Q') THEN f.grand_total ELSE 0 END), 2)
                         AS procurement_value,
                     COUNT(DISTINCT CASE WHEN COALESCE(f.award_class_override, a.award_class)
                         NOT IN ('X', 'Q') THEN f.dept_key END) AS procurement_department_count,
                     ROUND(100.0 * SUM(CASE WHEN COALESCE(f.award_class_override,
                           a.award_class) = 'N' THEN f.grand_total ELSE 0 END)
                           / NULLIF(SUM(CASE WHEN COALESCE(f.award_class_override,
                           a.award_class) IN ('C', 'L', 'N') THEN f.grand_total ELSE 0 END), 0),
                           1) AS pct_noncompetitive_value
              FROM fact_document f
              JOIN dim_supplier s ON s.supplier_key = f.supplier_key
              JOIN dim_acquisition a ON a.acq_key = f.acq_key
              GROUP BY s.canonical_id, s.canonical_name)
            SELECT agg.canonical_id, agg.canonical_name, agg.parent_name,
                   agg.registration_count, agg.award_count, agg.total_value,
                   agg.department_count, agg.procurement_count, agg.procurement_value,
                   agg.procurement_department_count, agg.pct_noncompetitive_value,
                   w.org_type, w.hq_city, w.hq_state, w.sb_dvbe, w.website,
                   w.confidence AS profile_confidence
            FROM agg
            LEFT JOIN bronze_supplier_web w
              ON UPPER(w.supplier_name) = UPPER(agg.canonical_name)""",
        # -- CMAS integration ------------------------------------------------- #
        # Every CMAS master agreement, flagged with the warehouse canonical supplier
        # it maps to (matched on normalized name; NULL = a CMAS holder we have no
        # SCPRS spend record for). Standalone CMAS data + the bridge in one view.
        "gold_cmas_agreement": """
            SELECT agreement_number, supplier_name, base_schedule_number,
                   base_schedule_holder, business_enterprise_type,
                   term_start_date, term_end_date, product_service_codes,
                   city, state_or_country, contact_email, contact_name, company_website,
                   matched_canonical_id, matched_canonical_name,
                   CASE WHEN matched_canonical_id IS NOT NULL THEN 1 ELSE 0 END
                        AS matched_to_supplier
            FROM bronze_cmas""",
        # The integration payoff: our canonical suppliers that also hold a CMAS
        # master agreement — their SCPRS spend beside their CMAS terms / SB-DVBE
        # status / product-service reach. Intersection only (INNER on the match).
        "gold_supplier_cmas": """
            WITH c AS (
              SELECT matched_canonical_id AS canonical_id,
                     COUNT(*) AS cmas_agreement_count,
                     COUNT(DISTINCT base_schedule_number) AS base_schedule_count,
                     MAX(CASE WHEN business_enterprise_type LIKE '%SB%' THEN 1 ELSE 0 END)
                        AS cmas_small_business,
                     MAX(CASE WHEN business_enterprise_type LIKE '%DVBE%' THEN 1 ELSE 0 END)
                        AS cmas_dvbe,
                     MIN(term_start_date) AS earliest_term_start,
                     MAX(term_end_date) AS latest_term_end,
                     GROUP_CONCAT(DISTINCT agreement_number) AS cmas_agreement_numbers
              FROM bronze_cmas
              WHERE matched_canonical_id IS NOT NULL
              GROUP BY matched_canonical_id)
            SELECT sp.canonical_id, sp.canonical_name,
                   sp.registration_count, sp.document_count,
                   sp.total_value AS scprs_total_value,
                   c.cmas_agreement_count, c.base_schedule_count,
                   c.cmas_small_business, c.cmas_dvbe,
                   c.earliest_term_start, c.latest_term_end, c.cmas_agreement_numbers
            FROM c
            JOIN gold_canonical_supplier_spend sp ON sp.canonical_id = c.canonical_id""",
        # -- eProcure SB/DVBE certification integration ----------------------- #
        # Every certification record in Cal eProcure's registry, flagged with the
        # warehouse canonical supplier it maps to (matched on normalized name;
        # NULL = a certified firm we have no SCPRS spend record for). Grain: one
        # row per certification record — a firm (cert_id) can hold several, e.g.
        # separate SB and DVBE certifications with different date ranges.
        "gold_eprocure_certification": """
            SELECT cert_id, supplier_name, doing_business_as, certification_type,
                   cert_start_date, cert_end_date, city, state, postal_code,
                   unspsc, naics, service_areas, industry_type, diversity_certs,
                   CASE WHEN certification_type LIKE '%SB%' THEN 1 ELSE 0 END
                        AS cert_small_business,
                   CASE WHEN certification_type LIKE '%SB(Micro)%' THEN 1 ELSE 0 END
                        AS cert_micro_business,
                   CASE WHEN certification_type LIKE '%DVBE%' THEN 1 ELSE 0 END
                        AS cert_dvbe,
                   matched_canonical_id, matched_canonical_name,
                   CASE WHEN matched_canonical_id IS NOT NULL THEN 1 ELSE 0 END
                        AS matched_to_supplier
            FROM bronze_eprocure""",
        # The integration payoff: our canonical suppliers that hold a current
        # SB/DVBE/micro certification — their SCPRS spend beside their certified
        # status. Intersection only (INNER on the match). State-certified status
        # here is authoritative (the registry) vs. the self-reported/derived
        # flags on CMAS agreements.
        "gold_supplier_certification": """
            WITH e AS (
              SELECT matched_canonical_id AS canonical_id,
                     COUNT(*) AS cert_record_count,
                     MAX(CASE WHEN certification_type LIKE '%SB%' THEN 1 ELSE 0 END)
                        AS cert_small_business,
                     MAX(CASE WHEN certification_type LIKE '%SB(Micro)%' THEN 1 ELSE 0 END)
                        AS cert_micro_business,
                     MAX(CASE WHEN certification_type LIKE '%DVBE%' THEN 1 ELSE 0 END)
                        AS cert_dvbe,
                     MIN(cert_start_date) AS earliest_cert_start,
                     MAX(cert_end_date) AS latest_cert_end,
                     GROUP_CONCAT(DISTINCT certification_type) AS certification_types
              FROM bronze_eprocure
              WHERE matched_canonical_id IS NOT NULL
              GROUP BY matched_canonical_id)
            SELECT sp.canonical_id, sp.canonical_name,
                   sp.registration_count, sp.document_count,
                   sp.total_value AS scprs_total_value,
                   e.cert_record_count, e.cert_small_business, e.cert_micro_business,
                   e.cert_dvbe, e.earliest_cert_start, e.latest_cert_end,
                   e.certification_types
            FROM e
            JOIN gold_canonical_supplier_spend sp ON sp.canonical_id = e.canonical_id""",
        # -- eProcure CSCR solicitation events -------------------------------- #
        # One row per solicitation event; (department_name, event_id) is the key
        # (bare event ids collide across departments). An event captured both
        # live (Posted) and completed (Historical) resolves to the completed row
        # — the same current-state discipline as document versions. business_unit
        # is the unit eProcure itself confirmed when the bid's detail page was read
        # (bronze_eprocure_event_details), else the FI$Cal department reference by
        # exact name where that name maps to a single BU (NULL for DAAs, superior
        # courts, and ambiguous reference names like "Transportation").
        # business_unit_source (appended last) says which: 'eprocure' / 'name'.
        "gold_eprocure_event": """
            WITH dept AS (
              SELECT UPPER(TRIM(department_name)) AS dept_norm,
                     MIN(business_unit) AS business_unit
              FROM silver_department
              GROUP BY UPPER(TRIM(department_name))
              HAVING COUNT(DISTINCT business_unit) = 1),
            ev AS (
              SELECT *, ROW_NUMBER() OVER (
                       PARTITION BY department_name, event_id
                       ORDER BY CASE WHEN search_status = 'historical' THEN 0 ELSE 1 END,
                                rowid) AS _rn
              FROM bronze_eprocure_events)
            SELECT e.event_id, e.event_name, e.department_name,
                   COALESCE(det.business_unit, d.business_unit) AS business_unit,
                   CASE WHEN COALESCE(det.business_unit, d.business_unit) IS NOT NULL
                        THEN 1 ELSE 0 END AS matched_to_department,
                   e.published_date, e.end_date, e.status,
                   e.sb_only, e.dvbe_only, e.search_status, e.search_year, e.sb_or_dvbe,
                   CASE WHEN det.business_unit IS NOT NULL THEN 'eprocure'
                        WHEN d.business_unit IS NOT NULL THEN 'name' END
                        AS business_unit_source,
                   e.end_raw
            FROM ev e
            LEFT JOIN dept d ON d.dept_norm = UPPER(TRIM(e.department_name))
            LEFT JOIN bronze_eprocure_event_details det
                   ON det.department_name = e.department_name AND det.event_id = e.event_id
            WHERE e._rn = 1""",
        # Live procurement opportunities: solicitations open for bid as of the
        # last events extraction, with the bid close date and SB/DVBE set-aside
        # flags. published_date is always NULL here by source design (the Posted
        # grid has no Published Date column).
        # The detail-page columns (appended after the grid's, so earlier positions
        # hold) are NULL for a bid not yet read: published_date (the Posted grid
        # has none), event_version (>1 = amended), format_type and
        # is_information_request ("Request For Information / RFx": not a bid),
        # the pre-bid conference (prebid_mandatory 1/0, NULL when N/A) and the
        # description. Codes, licenses and counties are in the child marts below.
        # bid_close_raw is the grid's own closing text, the only place with the hour.
        "gold_eprocure_posted_opportunity": """
            SELECT e.event_id, e.event_name, e.department_name, e.business_unit,
                   e.end_date AS bid_close_date, e.sb_only, e.dvbe_only, e.sb_or_dvbe,
                   det.published_date, det.event_version, det.format_type,
                   CASE WHEN det.event_id IS NULL THEN NULL
                        WHEN det.format_type LIKE 'Request For Information%' THEN 1
                        ELSE 0 END AS is_information_request,
                   det.prebid_mandatory, det.prebid_date, det.prebid_time,
                   det.prebid_location, det.prebid_comments, det.description,
                   det.fetched_at AS details_read_at,
                   e.end_raw AS bid_close_raw
            FROM gold_eprocure_event e
            LEFT JOIN bronze_eprocure_event_details det
                   ON det.department_name = e.department_name AND det.event_id = e.event_id
            WHERE e.status = 'Posted'""",
        # One row per UNSPSC code on a bid's detail page (type of work), in page
        # order; join to gold_eprocure_event / _posted_opportunity on
        # (department_name, event_id).
        "gold_eprocure_event_unspsc": """
            SELECT u.department_name, u.event_id, e.business_unit, u.ord,
                   u.unspsc, u.unspsc_description
            FROM bronze_eprocure_event_unspsc u
            LEFT JOIN gold_eprocure_event e
                   ON e.department_name = u.department_name AND e.event_id = u.event_id""",
        # Contractor license classes a bid requires (CSLB classes: A, B, C-10, ...).
        "gold_eprocure_event_license": """
            SELECT l.department_name, l.event_id, e.business_unit, l.ord,
                   l.license_type, l.license_description
            FROM bronze_eprocure_event_licenses l
            LEFT JOIN gold_eprocure_event e
                   ON e.department_name = l.department_name AND e.event_id = l.event_id""",
        # Counties a bid's work covers (the page's Service Area table).
        "gold_eprocure_event_service_area": """
            SELECT a.department_name, a.event_id, e.business_unit, a.ord,
                   a.area_id, a.county
            FROM bronze_eprocure_event_service_areas a
            LEFT JOIN gold_eprocure_event e
                   ON e.department_name = a.department_name AND e.event_id = a.event_id""",
        # Set-aside demand: each department's solicitation volume per calendar
        # year (year of bid close) and how much of it is SB-only / DVBE-only set
        # aside (or open to either: sb_or_dvbe_count, appended last so existing
        # column positions hold) — the demand-side companion to
        # gold_supplier_certification's supply side. The set-aside flags are
        # title-derived (eprocure.set_aside_flags over the event name's
        # "... ONLY" clause), so these counts are a floor, not a census. Coverage: Posted plus the recent Historical years extracted —
        # not the full archive.
        "gold_eprocure_event_demand": """
            SELECT department_name, business_unit,
                   CAST(strftime('%Y', end_date) AS INTEGER) AS event_year,
                   COUNT(*) AS event_count,
                   SUM(sb_only) AS sb_only_count,
                   SUM(dvbe_only) AS dvbe_only_count,
                   ROUND(100.0 * (SUM(sb_only) + SUM(dvbe_only) + SUM(sb_or_dvbe)) / COUNT(*), 1)
                         AS set_aside_pct,
                   SUM(sb_or_dvbe) AS sb_or_dvbe_count
            FROM gold_eprocure_event
            GROUP BY department_name, business_unit, event_year""",
        # Supplier share of each department's total spend, per CANONICAL supplier
        # (a company's several registrations are one competitor): supplier_id /
        # supplier_name carry the canonical id / name (= the registration's own
        # for the uncurated majority), so the output columns are unchanged.
        "gold_supplier_share": """
            WITH v AS (
              SELECT dep.business_unit, s.canonical_id, SUM(f.grand_total) AS val
              FROM fact_document f
              JOIN dim_department dep ON dep.dept_key = f.dept_key
              JOIN dim_supplier s ON s.supplier_key = f.supplier_key
              GROUP BY dep.business_unit, s.canonical_id),
            n AS (
              SELECT canonical_id, MAX(canonical_name) AS canonical_name
              FROM dim_supplier GROUP BY canonical_id)
            SELECT v.business_unit, v.canonical_id AS supplier_id,
                   n.canonical_name AS supplier_name,
                   ROUND(v.val, 0) AS total_value,
                   ROUND(100.0 * v.val / SUM(v.val) OVER (PARTITION BY v.business_unit), 2)
                         AS share_pct
            FROM v JOIN n ON n.canonical_id = v.canonical_id
            WHERE v.val > 0""",
        # Market concentration (HHI) per department x acquisition type, over
        # CANONICAL suppliers: splitting one company across its registrations
        # understates concentration and overstates supplier_count, which now
        # counts companies (2026-10 snapshot: 20 of 183 cells moved, by <= 20).
        # HHI: <1500 competitive, 1500-2500 moderate, >2500 concentrated.
        "gold_market_concentration": """
            WITH v AS (
              SELECT dep.business_unit, a.acquisition_type, s.canonical_id,
                     SUM(f.grand_total) AS val
              FROM fact_document f
              JOIN dim_department dep ON dep.dept_key = f.dept_key
              JOIN dim_acquisition a ON a.acq_key = f.acq_key
              JOIN dim_supplier s ON s.supplier_key = f.supplier_key
              GROUP BY 1, 2, 3),
            sh AS (
              SELECT business_unit, acquisition_type, val,
                     val / SUM(val) OVER (PARTITION BY business_unit, acquisition_type) AS share
              FROM v WHERE val > 0)
            SELECT business_unit, acquisition_type,
                   COUNT(*) AS supplier_count,
                   ROUND(SUM(share * share) * 10000, 0) AS hhi,
                   ROUND(MAX(share) * 100, 1) AS top_supplier_pct,
                   ROUND(SUM(val), 0) AS market_value
            FROM sh GROUP BY business_unit, acquisition_type""",
        # Unit-price spread per UNSPSC where 2+ suppliers compete (enriched lines).
        "gold_price_benchmark": """
            SELECT u.unspsc, u.unspsc_description,
                   COUNT(DISTINCT f.supplier_key) AS supplier_count, COUNT(*) AS line_count,
                   ROUND(MIN(f.unit_price), 2) AS min_price,
                   ROUND(AVG(f.unit_price), 2) AS avg_price,
                   ROUND(MAX(f.unit_price), 2) AS max_price
            FROM fact_line f JOIN dim_unspsc u ON u.unspsc_key = f.unspsc_key
            WHERE f.unit_price > 0
            GROUP BY u.unspsc, u.unspsc_description
            HAVING COUNT(DISTINCT f.supplier_key) >= 2""",
        # -- supplier category profiles (what each vendor actually supplies) -- #
        # Supplier x UNSPSC footprint with the category's share of the supplier's
        # enriched line spend (needs drill-down lines, so grows with enrichment).
        "gold_supplier_unspsc_profile": """
            WITH sc AS (
              SELECT f.supplier_key, u.unspsc, u.unspsc_description,
                     COUNT(*) AS line_count, SUM(f.line_amount) AS category_value
              FROM fact_line f JOIN dim_unspsc u ON u.unspsc_key = f.unspsc_key
              GROUP BY f.supplier_key, u.unspsc, u.unspsc_description)
            SELECT s.supplier_id, s.supplier_name, sc.unspsc, sc.unspsc_description,
                   sc.line_count, ROUND(sc.category_value, 0) AS category_value,
                   ROUND(100.0 * sc.category_value
                         / NULLIF(SUM(sc.category_value) OVER (PARTITION BY sc.supplier_key), 0), 1)
                         AS pct_of_supplier
            FROM sc JOIN dim_supplier s ON s.supplier_key = sc.supplier_key""",
        # One row per supplier: category breadth, primary category, specialization.
        "gold_supplier_specialization": """
            WITH sc AS (
              SELECT f.supplier_key, u.unspsc_description AS category, SUM(f.line_amount) AS val
              FROM fact_line f JOIN dim_unspsc u ON u.unspsc_key = f.unspsc_key
              GROUP BY f.supplier_key, u.unspsc_description),
            ranked AS (
              SELECT supplier_key, category, val,
                     SUM(val) OVER (PARTITION BY supplier_key) AS total,
                     COUNT(*) OVER (PARTITION BY supplier_key) AS category_count,
                     ROW_NUMBER() OVER (PARTITION BY supplier_key ORDER BY val DESC) AS rn
              FROM sc)
            SELECT s.supplier_id, s.supplier_name, r.category_count,
                   r.category AS primary_category, ROUND(r.total, 0) AS enriched_line_value,
                   ROUND(100.0 * r.val / NULLIF(r.total, 0), 1) AS primary_category_pct
            FROM ranked r JOIN dim_supplier s ON s.supplier_key = r.supplier_key
            WHERE r.rn = 1""",
        # Broad-coverage version from document-level acquisition type (all docs),
        # per CANONICAL supplier like gold_supplier_share (supplier_id /
        # supplier_name carry the canonical id / name; columns unchanged).
        "gold_supplier_acquisition_profile": """
            WITH n AS (
              SELECT canonical_id, MAX(canonical_name) AS canonical_name
              FROM dim_supplier GROUP BY canonical_id)
            SELECT s.canonical_id AS supplier_id, n.canonical_name AS supplier_name,
                   a.acquisition_type,
                   COUNT(*) AS document_count, ROUND(SUM(f.grand_total), 0) AS total_value
            FROM fact_document f
            JOIN dim_supplier s ON s.supplier_key = f.supplier_key
            JOIN n ON n.canonical_id = s.canonical_id
            JOIN dim_acquisition a ON a.acq_key = f.acq_key
            GROUP BY s.canonical_id, n.canonical_name, a.acquisition_type""",
        # Vendor scorecard + web-researched firmographics (with confidence).
        "gold_supplier_enriched": """
            SELECT p.supplier_id, p.supplier_name, p.award_count, p.total_value,
                   p.pct_noncompetitive_value,
                   w.org_type, w.hq_city, w.hq_state, w.sb_dvbe, w.website,
                   w.parent_affiliation, w.description, w.confidence AS profile_confidence
            FROM gold_supplier_profile p
            LEFT JOIN bronze_supplier_web w
              ON UPPER(w.supplier_name) = UPPER(p.supplier_name)""",
        # Denormalized documents (current version) with COMPLETE coverage — one row
        # per purchase document, carrying grand_total + supplier (raw & canonical) +
        # acquisition taxonomy + department + fiscal year. This is the authoritative
        # source for spend / supplier / category / time questions: every document has
        # a grand_total, whereas gold_line_item only covers the ~13% of documents that
        # were line-enriched (top vendors often have 0 lines), so line-level sums
        # badly undercount. Use gold_line_item only for genuine item-level detail.
        "gold_document": """
            SELECT dep.business_unit, dep.department_name,
                   s.supplier_id, s.supplier_name, s.canonical_id, s.canonical_name,
                   aq.acquisition_type, aq.acquisition_sub_type, aq.acquisition_method,
                   aq.scm_code, aq.award_family,
                   COALESCE(f.award_class_override, aq.award_class) AS award_class,
                   f.contract_flag,
                   f.purchase_document, f.first_item_title, f.status,
                   dd.full_date AS start_date, f.end_date,
                   dd.year AS calendar_year, dd.fiscal_year,
                   f.grand_total, f.line_count, f.associated_po_count
            FROM fact_document f
            JOIN dim_supplier s ON s.supplier_key = f.supplier_key
            JOIN dim_department dep ON dep.dept_key = f.dept_key
            JOIN dim_acquisition aq ON aq.acq_key = f.acq_key
            LEFT JOIN dim_date dd ON dd.date_key = f.start_date_key""",
        # Procurement only: gold_document minus award class X (interagency agreements,
        # subvention / local assistance, leases and real estate, and reviewed pass-throughs
        # such as a payment agent) and class Q (a reviewed contract whose registered value is
        # implausible, quarantined until corrected; references/contract_flags.csv). Those are
        # registered in SCPRS but not counted; totals, shares and rankings of "what the state
        # buys" read from here.
        "gold_procurement": """
            SELECT * FROM gold_document WHERE award_class NOT IN ('X', 'Q')""",
        # Denormalized line items: free-text description + category + price + vendor.
        # COVERS ONLY LINE-ENRICHED DOCUMENTS (~13%) — for item-level detail, not spend
        # totals (use gold_document for those). item_description is a degenerate
        # attribute on fact_line (79% unique, kept on the fact, not a dimension).
        "gold_line_item": """
            SELECT dep.business_unit, s.supplier_id, s.supplier_name,
                   f.purchase_document, f.line_number, f.item_description,
                   u.unspsc, u.unspsc_description AS category,
                   aq.acquisition_type, aq.acquisition_sub_type,
                   dd.full_date AS start_date, dd.fiscal_year, dd.year AS calendar_year,
                   f.quantity, f.unit_price, f.line_amount, f.line_status
            FROM fact_line f
            JOIN dim_supplier s ON s.supplier_key = f.supplier_key
            JOIN dim_department dep ON dep.dept_key = f.dept_key
            JOIN dim_unspsc u ON u.unspsc_key = f.unspsc_key
            JOIN dim_acquisition aq ON aq.acq_key = f.acq_key
            LEFT JOIN dim_date dd ON dd.date_key = f.start_date_key""",
        # Crosswalk: which UNSPSC line codes flow through each acquisition
        # type/sub-type. The acquisition type/sub-type is the curated procurement
        # taxonomy (document level, e.g. "IT Services") and is often a cleaner
        # category than the granular, free-coded UNSPSC on the line -- this bridges
        # the two, with line counts and spend.
        "gold_acquisition_unspsc": """
            SELECT aq.acquisition_type, aq.acquisition_sub_type,
                   u.unspsc, u.unspsc_description,
                   COUNT(*) AS line_count, ROUND(SUM(f.line_amount), 0) AS total_value
            FROM fact_line f
            JOIN dim_acquisition aq ON aq.acq_key = f.acq_key
            JOIN dim_unspsc u ON u.unspsc_key = f.unspsc_key
            GROUP BY aq.acquisition_type, aq.acquisition_sub_type,
                     u.unspsc, u.unspsc_description""",
        # -- contract change capture (from the append-only dw_document_history) -- #
        # One row per observed transition of a document: version bump, value change,
        # status change, term extension -- with a human-readable summary.
        "gold_contract_change_log": """
            WITH ordered AS (
              SELECT business_unit, purchase_document, version, grand_total, status,
                     end_date, supplier_name, observed_at,
                     LAG(version) OVER w AS prev_version,
                     LAG(grand_total) OVER w AS prev_grand_total,
                     LAG(status) OVER w AS prev_status,
                     LAG(end_date) OVER w AS prev_end_date
              FROM dw_document_history
              WINDOW w AS (PARTITION BY business_unit, purchase_document
                           ORDER BY CAST(version AS INTEGER), observed_at, rowid))
            SELECT business_unit, purchase_document,
                   prev_version AS from_version, version AS to_version,
                   ROUND(prev_grand_total, 2) AS from_value, ROUND(grand_total, 2) AS to_value,
                   ROUND(grand_total - prev_grand_total, 2) AS value_delta,
                   ROUND(100.0 * (grand_total - prev_grand_total)
                         / NULLIF(prev_grand_total, 0), 1) AS value_pct_change,
                   prev_status AS from_status, status AS to_status,
                   prev_end_date AS from_end_date, end_date AS to_end_date, observed_at,
                   TRIM(
                     CASE WHEN version <> prev_version
                          THEN 'v' || prev_version || '->' || version || ' ' ELSE '' END ||
                     CASE WHEN COALESCE(grand_total,0) <> COALESCE(prev_grand_total,0)
                          THEN 'value ' || printf('%+.0f', COALESCE(grand_total,0)
                               - COALESCE(prev_grand_total,0)) || ' ' ELSE '' END ||
                     CASE WHEN COALESCE(status,'') <> COALESCE(prev_status,'')
                          THEN 'status ' || COALESCE(prev_status,'?') || '->'
                               || COALESCE(status,'?') || ' ' ELSE '' END ||
                     CASE WHEN COALESCE(end_date,'') <> COALESCE(prev_end_date,'')
                          THEN CASE WHEN end_date > prev_end_date THEN 'term extended'
                                    ELSE 'term changed' END || ' ' ELSE '' END
                   ) AS change_summary
            FROM ordered
            WHERE prev_version IS NOT NULL""",
        # One row per contract: amendment count (= current version), value growth
        # where multiple snapshots were captured, and observation window.
        "gold_contract_amendments": """
            WITH h AS (
              SELECT business_unit, purchase_document, CAST(version AS INTEGER) AS v,
                     grand_total, observed_at,
                     ROW_NUMBER() OVER w_asc AS rn_first,
                     ROW_NUMBER() OVER w_desc AS rn_last
              FROM dw_document_history
              WINDOW w_asc AS (PARTITION BY business_unit, purchase_document
                               ORDER BY CAST(version AS INTEGER), observed_at, rowid),
                     w_desc AS (PARTITION BY business_unit, purchase_document
                                ORDER BY CAST(version AS INTEGER) DESC, observed_at DESC, rowid DESC))
            SELECT business_unit, purchase_document,
                   MAX(v) AS amendment_count,
                   COUNT(*) AS snapshots_captured,
                   ROUND(MAX(CASE WHEN rn_last = 1 THEN grand_total END), 2) AS current_value,
                   ROUND(MAX(CASE WHEN rn_last = 1 THEN grand_total END)
                         - MAX(CASE WHEN rn_first = 1 THEN grand_total END), 2) AS value_growth,
                   MIN(observed_at) AS first_observed, MAX(observed_at) AS last_observed
            FROM h
            GROUP BY business_unit, purchase_document
            HAVING MAX(v) > 0 OR COUNT(*) > 1""",
    }
    for name, sql in marts.items():
        con.execute(f"DROP VIEW IF EXISTS {name}")
        con.execute(f"CREATE VIEW {name} AS {_to_logical_views(sql)}")
    # Guard: every gold view must be queryable (catches a missed column reference).
    for (view,) in con.execute(
        "SELECT name FROM sqlite_master WHERE type='view' AND name LIKE 'gold_%'"
    ).fetchall():
        con.execute(f"SELECT * FROM {view} LIMIT 0")  # noqa: S608 - internal view names


# --------------------------------------------------------------------------- #
# Data quality + batch control
# --------------------------------------------------------------------------- #
def _ensure_control(con: sqlite3.Connection) -> None:
    con.execute(
        "CREATE TABLE IF NOT EXISTS dw_batch (batch_id TEXT PRIMARY KEY, started_at TEXT, "
        "finished_at TEXT, status TEXT, row_counts TEXT)"
    )
    # Self-heal a legacy dw_dq_results created before the severity column existed:
    # its column layout differs, so the positional-era inserts would misalign. Drop
    # the stale table (audit history only) so it is recreated with the current schema.
    if con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dw_dq_results'"
    ).fetchone() and "severity" not in {
        r[1] for r in con.execute("PRAGMA table_info(dw_dq_results)")
    }:
        con.execute("DROP TABLE dw_dq_results")
    con.execute(
        "CREATE TABLE IF NOT EXISTS dw_dq_results (batch_id TEXT, check_name TEXT, scope TEXT, "
        "severity TEXT, failed_count INTEGER, passed INTEGER, run_at TEXT)"
    )
    # Append-only snapshot history of each document's tracked attributes, so
    # amendments and value/status/term changes are captured over time. Unlike the
    # full-refresh bronze/silver/gold, this table is never dropped — it accumulates.
    # Migrate a legacy copy (created before history_sk) by copying its rows across.
    migrate_history = bool(
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dw_document_history'"
        ).fetchone()
    ) and "history_sk" not in {r[1] for r in con.execute("PRAGMA table_info(dw_document_history)")}
    if migrate_history:
        # drop views over the table first, else RENAME rewrites them to the temp name
        for v in ("gold_contract_change_log", "gold_contract_amendments"):
            con.execute(f"DROP VIEW IF EXISTS {v}")
        con.execute("ALTER TABLE dw_document_history RENAME TO dw_document_history__old")
    _HISTORY_COLS = (
        "business_unit, purchase_document, version, grand_total, status, start_date, "
        "end_date, supplier_id, supplier_name, acquisition, content_sig, batch_id, observed_at"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS dw_document_history ("
        "history_sk INTEGER PRIMARY KEY AUTOINCREMENT, "
        "business_unit TEXT, purchase_document TEXT, version INTEGER, grand_total REAL, "
        "status TEXT, start_date TEXT, end_date TEXT, "
        "supplier_id TEXT, supplier_name TEXT, acquisition TEXT, "
        "content_sig TEXT, batch_id TEXT, observed_at TEXT)"
    )
    if migrate_history:
        con.execute(
            f"INSERT INTO dw_document_history ({_HISTORY_COLS}) "  # noqa: S608 - fixed constant list
            f"SELECT {_HISTORY_COLS} FROM dw_document_history__old"
        )
        con.execute("DROP TABLE dw_document_history__old")
    con.execute(
        "CREATE INDEX IF NOT EXISTS ix_doc_history ON "
        "dw_document_history(business_unit, purchase_document, version)"
    )


# A headline may differ from the sum of its breakdown by at most this share, never by more
# than HEADLINE_CAP (1% of the statewide total would still be over $1B), and by $1 at least,
# so cent rounding on a tiny supplier is not a failure. app_export applies the same rule to
# the finished pages.
HEADLINE_TOLERANCE = 0.01
HEADLINE_CAP = 1_000_000.0
HEADLINE_FLOOR = 1.0


def headline_limit(total: float) -> float:
    """The most a headline may differ from a breakdown that adds up to ``total``."""
    return max(HEADLINE_FLOOR, min(HEADLINE_CAP, HEADLINE_TOLERANCE * abs(total)))


def _headline_check_sql(headline_sql: str, key: str) -> str:
    """Count the entities whose headline is off from gold_procurement's breakdowns.

    ``headline_sql`` yields (id, headline). ``by_all`` is what any complete breakdown (by
    type, department or supplier) adds up to; ``by_year`` leaves out undated contracts,
    as the fiscal-year breakdown does."""

    def off(col: str) -> str:
        return (
            f"ABS(COALESCE(h.headline, 0) - COALESCE(b.{col}, 0)) > "
            f"MAX({HEADLINE_FLOOR}, MIN({HEADLINE_CAP}, "
            f"{HEADLINE_TOLERANCE} * ABS(COALESCE(b.{col}, 0))))"
        )

    return (
        f"WITH h AS ({headline_sql}), b AS (SELECT {key} AS id, SUM(grand_total) AS by_all, "
        "SUM(CASE WHEN fiscal_year IS NOT NULL THEN grand_total ELSE 0 END) AS by_year "
        f"FROM gold_procurement GROUP BY {key}) "
        f"SELECT COUNT(*) FROM h LEFT JOIN b ON b.id = h.id WHERE {off('by_all')} "
        f"OR {off('by_year')}"
    )


# (name, severity, scope, sql-returning-a-failure-count). severity 'error' gates
# the build; 'warn' is an informational finding (e.g. real negative amounts).
_DQ_CHECKS = [
    (
        "no_null_document_key",
        "error",
        "silver_document",
        "SELECT COUNT(*) FROM silver_document WHERE purchase_document IS NULL OR business_unit IS NULL",
    ),
    (
        "unique_document_grain",
        "error",
        "silver_document",
        "SELECT COUNT(*) FROM (SELECT business_unit, purchase_document FROM silver_document "
        "GROUP BY business_unit, purchase_document HAVING COUNT(*) > 1)",
    ),
    (
        # Bronze -> gold end to end: every summary document lands in fact_document
        # exactly once, or in gold_superseded_registration (a legacy duplicate of a
        # document that is in the fact). (Comparing against silver_document could never
        # fail -- silver is built from that very set; a dim join that fans out or drops a
        # document only shows up in the fact.)
        "document_grain_parity",
        "error",
        "distinct bronze docs vs fact_document + gold_superseded_registration",
        "SELECT ABS((SELECT COUNT(*) FROM (SELECT DISTINCT business_unit, purchase_document "
        "FROM bronze_purchases)) - (SELECT COUNT(*) FROM fact_document) "
        "- (SELECT COUNT(*) FROM gold_superseded_registration))",
    ),
    (
        # 2026-12: supplier pages showed everything registered ($28.2B for one payment
        # agent) above procurement-only breakdowns ($638M).
        "supplier_headline_reconciles",
        "error",
        "gold_supplier_master.procurement_value vs gold_procurement breakdowns (1%, $1M cap)",
        _headline_check_sql(
            "SELECT canonical_id AS id, procurement_value AS headline FROM gold_supplier_master",
            "canonical_id",
        ),
    ),
    (
        # The headline is summed from the fact, not from gold_procurement, so a change to
        # either side's class rule shows up as a difference.
        "department_headline_reconciles",
        "error",
        "fact_document procurement value vs gold_procurement breakdowns (1%, $1M cap)",
        _headline_check_sql(
            "SELECT dep.business_unit AS id, SUM(CASE WHEN COALESCE(f.award_class_override, "
            "a.award_class) NOT IN ('X', 'Q') THEN f.grand_total ELSE 0 END) AS headline "
            "FROM fact_document f JOIN dim_department dep ON dep.dept_key = f.dept_key "
            "JOIN dim_acquisition a ON a.acq_key = f.acq_key GROUP BY dep.business_unit",
            "business_unit",
        ),
    ),
    (
        # A superseded legacy record is dropped only because its re-registration is
        # counted instead: that document must be in the fact.
        "superseded_target_present",
        "error",
        "gold_superseded_registration",
        "SELECT COUNT(*) FROM gold_superseded_registration x WHERE NOT EXISTS "
        "(SELECT 1 FROM gold_document g WHERE g.business_unit = x.business_unit "
        "AND g.purchase_document = x.superseded_by)",
    ),
    (
        "fact_document_dept_fk",
        "error",
        "fact_document",
        "SELECT COUNT(*) FROM fact_document WHERE dept_key IS NULL",
    ),
    (
        "fact_document_supplier_fk",
        "error",
        "fact_document",
        "SELECT COUNT(*) FROM fact_document WHERE supplier_key IS NULL",
    ),
    (
        "fact_document_acq_fk",
        "error",
        "fact_document",
        "SELECT COUNT(*) FROM fact_document WHERE acq_key IS NULL",
    ),
    (
        "fact_line_unspsc_fk",
        "error",
        "fact_line",
        "SELECT COUNT(*) FROM fact_line WHERE unspsc_key IS NULL",
    ),
    (
        # Drill rows (lines + associated POs) whose document is no longer in the
        # summary: the facts drop them (no header to hang dims on). Was a
        # fact_line-vs-fact_document check that could never fail -- fact_line
        # inner-joins the document -- so the drop was silent. Row-value IN builds
        # one ephemeral index: linear.
        "orphan_drill_rows",
        "warn",
        "silver_line + silver_associated_po without a document",
        "SELECT (SELECT COUNT(*) FROM silver_line WHERE (business_unit, purchase_document) "
        "NOT IN (SELECT business_unit, purchase_document FROM silver_document)) + "
        "(SELECT COUNT(*) FROM silver_associated_po WHERE (business_unit, purchase_document) "
        "NOT IN (SELECT business_unit, purchase_document FROM silver_document))",
    ),
    (
        # SCPRS's export lists some documents with every field blank (no version,
        # date, value or supplier). Kept -- the source lists them -- but they
        # count as documents with no fiscal year / $0 / Unknown supplier.
        "summary_rows_without_attributes",
        "warn",
        "silver_document (blank summary rows, no drill)",
        "SELECT COUNT(*) FROM silver_document WHERE version IS NULL "
        "AND grand_total IS NULL AND start_date IS NULL",
    ),
    (
        # The summary stores ISO dates; a value that isn't one (model._iso keeps
        # unparseable text as-is) is dropped to NULL in fact_document.end_date.
        "document_end_date_not_iso",
        "warn",
        "silver_document.end_date (dropped from gold)",
        "SELECT COUNT(*) FROM silver_document WHERE TRIM(COALESCE(end_date, '')) <> '' "
        "AND end_date NOT LIKE '____-__-__'",
    ),
    (
        # A term that ends before it starts is a data-entry error at the source;
        # kept as reported, but a recompete list built on end_date must not trust it.
        "document_ends_before_start",
        "warn",
        "gold_document (end_date < start_date)",
        "SELECT COUNT(*) FROM gold_document WHERE end_date < start_date",
    ),
    (
        # A combined "Type_SubType" string left in acquisition_type silently drops
        # those docs from every acquisition_type = '...' filter (2026-10 bug B1).
        "acquisition_type_split",
        "error",
        "silver_document",
        "SELECT COUNT(*) FROM silver_document WHERE instr(acquisition_type, '_') > 0",
    ),
    (
        # Every acquisition method needs a governed award class (SCM code lists, via
        # references/award_methods.csv); a new SCPRS method lands as class U until mapped,
        # silently leaving procurement totals and competitive shares.
        "award_methods_mapped",
        "warn",
        "dim_acquisition",
        "SELECT COUNT(*) FROM dim_acquisition WHERE award_class = 'U' "
        "AND acquisition_method <> 'Unknown'",
    ),
    (
        # The drill-down's "N/A" placeholder must never survive into silver.
        "no_na_sentinels",
        "error",
        "silver_document",
        "SELECT COUNT(*) FROM silver_document WHERE 'N/A' IN "
        "(end_date, lpa_contract_id, buyer_name, start_date, status)",
    ),
    (
        # Drill-down older than the current summary version: the summary wins for
        # shared fields; lines/merchandise stay at the drilled version until a
        # re-drill. Trending up = enrichment is not revisiting amendments.
        "stale_drilldowns",
        "warn",
        "silver_document (detail_is_stale)",
        "SELECT COUNT(*) FROM silver_document WHERE detail_is_stale = 1",
    ),
    (
        "line_items_reconcile",
        "warn",
        "silver_document (enriched)",
        "SELECT COUNT(*) FROM silver_document WHERE dq_line_reconciles = 0",
    ),
    (
        "non_negative_grand_total",
        "warn",
        "fact_document (credits/adjustments)",
        "SELECT COUNT(*) FROM fact_document WHERE grand_total < 0",
    ),
    (
        "eprocure_cert_has_name",
        "warn",
        "bronze_eprocure (source quality)",
        "SELECT COUNT(*) FROM bronze_eprocure "
        "WHERE supplier_name IS NULL OR TRIM(supplier_name) = ''",
    ),
    (
        "eprocure_cert_dates_ordered",
        "warn",
        "bronze_eprocure (source quality)",
        "SELECT COUNT(*) FROM bronze_eprocure WHERE cert_start_date > cert_end_date",
    ),
    (
        # Within one search slice a (department, event id) must be unique; a dupe
        # means the extractor's pagination re-read a page. Across slices the same
        # event may legitimately appear Posted and Historical (the mart dedupes).
        "eprocure_event_grain_unique",
        "warn",
        "bronze_eprocure_events (extraction grain)",
        "SELECT COUNT(*) FROM (SELECT 1 FROM bronze_eprocure_events "
        "GROUP BY department_name, event_id, search_status, search_year "
        "HAVING COUNT(*) > 1)",
    ),
    (
        # Coverage of the daily detail-page read: open bids not read yet (new
        # since the last run, the budget ran out, or no unit would load: DAAs).
        "posted_bid_without_detail_read",
        "warn",
        "gold_eprocure_posted_opportunity (details_read_at IS NULL)",
        "SELECT COUNT(*) FROM gold_eprocure_posted_opportunity WHERE details_read_at IS NULL",
    ),
    (
        # The unit eProcure confirmed should equal the exact-name match wherever
        # the name maps to one unit; a mismatch means the reference is wrong.
        "detail_unit_disagrees_with_name_match",
        "warn",
        "bronze_eprocure_event_details vs silver_department",
        "SELECT COUNT(*) FROM bronze_eprocure_event_details det JOIN ("
        "  SELECT UPPER(TRIM(department_name)) AS dept_norm, MIN(business_unit) AS bu"
        "  FROM silver_department GROUP BY 1 HAVING COUNT(DISTINCT business_unit) = 1"
        ") d ON d.dept_norm = UPPER(TRIM(det.department_name)) WHERE d.bu <> det.business_unit",
    ),
    (
        "eprocure_event_has_end_date",
        "warn",
        "bronze_eprocure_events (source quality)",
        "SELECT COUNT(*) FROM bronze_eprocure_events WHERE end_date IS NULL OR TRIM(end_date) = ''",
    ),
    (
        # Crosswalk decay watch: the curated supplier_master.csv unifies KNOWN
        # duplicate registrations, but every newly scraped department brings new
        # ones. A name spanning 2+ supplier_ids that still maps to 2+ canonical
        # ids is an uncurated duplicate — canonical rollups double-count it.
        # Warn tier: the count TRENDING UP after an expansion is the signal to
        # extend references/supplier_master.csv.
        # Counted under supplier_master.normalize_name (the same key side-input
        # matching uses), not UPPER(TRIM()) -- that undercounted 769 vs 1,209.
        "canonical_crosswalk_gaps",
        "warn",
        "dim_supplier (uncurated duplicate names)",
        "SELECT COUNT(*) FROM dw_supplier_name_collision",
    ),
    (
        # CMAS / eProcure rows left unmatched because their normalized name maps
        # to 2+ canonical ids (see _resolve_side_input_suppliers). Curating the
        # crosswalk for these names restores the match.
        "side_input_ambiguous_names",
        "warn",
        "bronze_cmas + bronze_eprocure (ambiguous supplier name)",
        "SELECT (SELECT COUNT(*) FROM bronze_cmas WHERE supplier_norm IN "
        "(SELECT name_norm FROM dw_supplier_name_collision)) + "
        "(SELECT COUNT(*) FROM bronze_eprocure WHERE supplier_norm IN "
        "(SELECT name_norm FROM dw_supplier_name_collision) OR supplier_norm IN "
        "(SELECT name_norm FROM dw_side_input_name_collision WHERE source = 'eprocure'))",
    ),
]


# Attributes whose change we track over time; their concatenation is the snapshot
# signature, so a new row is appended only when one of them actually changes.
_HISTORY_SIG = (
    "COALESCE(version,'')||'|'||COALESCE(grand_total,'')||'|'||COALESCE(status,'')||'|'||"
    "COALESCE(start_date,'')||'|'||COALESCE(end_date,'')||'|'||COALESCE(supplier_id,'')||'|'||"
    "COALESCE(acquisition_type_sub_type,'')||'|'||COALESCE(acquisition_method,'')"
)


def capture_document_history(con: sqlite3.Connection, batch: str, ts: str) -> int:
    """Append a snapshot of each document/version whose tracked attributes changed.

    Reads the current build's bronze_purchases and inserts into the append-only
    `dw_document_history` only rows whose (document, version, signature) is not
    already recorded. So the first build backfills every version present now
    (giving amendment history for multi-version documents immediately), and later
    builds append a new snapshot whenever a value, status, term, supplier, or
    version changes. Returns the number of snapshots appended. Idempotent.
    """
    _ensure_control(con)
    before = con.execute("SELECT COUNT(*) FROM dw_document_history").fetchone()[0]
    con.execute(
        f"""
        INSERT INTO dw_document_history
        (business_unit, purchase_document, version, grand_total, status, start_date, end_date,
         supplier_id, supplier_name, acquisition, content_sig, batch_id, observed_at)
        SELECT business_unit, purchase_document, version, grand_total, status,
               start_date, end_date, supplier_id, supplier_name,
               TRIM(COALESCE(acquisition_type_sub_type,'')||' / '||
                    COALESCE(acquisition_method,''), ' /') AS acquisition,
               sig AS content_sig, ? AS batch_id, ? AS observed_at
        FROM (SELECT DISTINCT business_unit, purchase_document, version, grand_total, status,
                     start_date, end_date, supplier_id, supplier_name,
                     acquisition_type_sub_type, acquisition_method,
                     {_HISTORY_SIG} AS sig
              FROM bronze_purchases) b
        -- Compare against b.sig: an unqualified signature here resolved its
        -- columns to h (the history row itself), so every same-version change
        -- of value, status or dates matched and was never recorded (2026-10).
        WHERE NOT EXISTS (
          SELECT 1 FROM dw_document_history h
          WHERE h.business_unit = b.business_unit
            AND h.purchase_document = b.purchase_document
            AND h.version IS b.version  -- IS: a NULL version must match itself
            AND h.content_sig = b.sig)
        """,  # noqa: S608 - signature is a fixed internal expression; values are bound
        (batch, ts),
    )
    con.commit()
    return con.execute("SELECT COUNT(*) FROM dw_document_history").fetchone()[0] - before


class HistoryError(RuntimeError):
    """The persisted contract history could not be seeded or would shrink on export."""


def _history_rows(path: Path) -> int | None:
    """Row count of ``dw_document_history`` in the SQLite file ``path``; None when the
    file or the table is absent."""
    if not Path(path).exists():
        return None
    con = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
    try:
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='dw_document_history'"
        ).fetchone():
            return None
        return con.execute("SELECT COUNT(*) FROM dw_document_history").fetchone()[0]
    finally:
        con.close()


def seed_history(con: sqlite3.Connection, history_path: Path, log=print) -> int:
    """Merge a persisted ``dw_document_history`` (``export_history``'s file) into ``con``.

    CI rebuilds warehouse.db from nothing each run, so without this the append-only
    history would restart every build and the change log would only ever hold one
    snapshot. Rows already present (same document, version and signature) are
    skipped, so seeding into a warehouse that kept its own history is safe. A
    missing file means "no history yet" (first run) and seeds nothing; a file
    without the table is corrupt and raises. Returns the rows inserted.
    """
    history_path = Path(history_path)
    if not history_path.exists():
        log(f"history seed: {history_path.name} absent — starting history fresh")
        return 0
    if _history_rows(history_path) is None:
        raise HistoryError(f"{history_path} has no dw_document_history table")
    _ensure_control(con)
    before = con.execute("SELECT COUNT(*) FROM dw_document_history").fetchone()[0]
    con.execute("ATTACH DATABASE ? AS hist", (str(history_path),))
    try:
        # Keep the original surrogate keys when the target is empty (the CI case),
        # so history_sk stays stable across rebuilds; otherwise let them renumber.
        cols = (
            "business_unit, purchase_document, version, grand_total, status, start_date, "
            "end_date, supplier_id, supplier_name, acquisition, content_sig, batch_id, "
            "observed_at"
        )
        if before == 0:
            cols = "history_sk, " + cols
        con.execute(
            f"""
            INSERT INTO dw_document_history ({cols})
            SELECT {cols} FROM hist.dw_document_history s
            WHERE NOT EXISTS (
              SELECT 1 FROM main.dw_document_history h
              WHERE h.business_unit = s.business_unit
                AND h.purchase_document = s.purchase_document
                AND h.version IS s.version
                AND h.content_sig = s.content_sig)
            ORDER BY s.history_sk
            """  # noqa: S608 - fixed internal column list
        )
        con.commit()
    except Exception:
        con.rollback()  # an open transaction would block the DETACH below
        raise
    finally:
        con.execute("DETACH DATABASE hist")
    added = con.execute("SELECT COUNT(*) FROM dw_document_history").fetchone()[0] - before
    log(f"history seed: +{added} row(s) from {history_path.name}")
    return added


def export_history(wh_path: Path = WAREHOUSE_DB, out_path: Path = HISTORY_DB, log=print) -> int:
    """Write ONLY ``dw_document_history`` to ``out_path`` so it can be persisted
    between CI runs (``serve-export`` drops it from the serve DB). Returns the rows
    written.

    Shrink guard: history is append-only, so if ``out_path`` already holds a history
    (in CI, the copy this run seeded from) with MORE rows than the new export, the
    export is refused and the existing file is left untouched — publishing it would
    erase recorded contract changes.
    """
    wh_path, out_path = Path(wh_path), Path(out_path)
    rows = _history_rows(wh_path)
    if rows is None:
        raise HistoryError(f"{wh_path} has no dw_document_history — build the warehouse first")
    prior = _history_rows(out_path)
    if prior is not None and rows < prior:
        raise HistoryError(
            f"refusing to export {rows:,} history rows over {out_path.name}'s {prior:,}: "
            "dw_document_history is append-only, so this build lost history (was it seeded?)"
        )
    tmp = out_path.with_name(out_path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(wh_path)
    try:
        ddl = [
            sql
            for (sql,) in con.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name='dw_document_history' "
                "AND sql IS NOT NULL ORDER BY type DESC"  # table before its index
            )
        ]
        out = sqlite3.connect(tmp)  # same table + index DDL as the warehouse
        try:
            for s in ddl:
                out.execute(s)
            out.commit()
        finally:
            out.close()
        con.execute("ATTACH DATABASE ? AS out", (str(tmp),))
        con.execute("INSERT INTO out.dw_document_history SELECT * FROM main.dw_document_history")
        con.commit()
        con.execute("DETACH DATABASE out")
    finally:
        con.close()
    os.replace(tmp, out_path)
    log(f"history export: {rows:,} row(s) -> {out_path.name} (was {prior or 0:,})")
    return rows


def run_dq(con: sqlite3.Connection, batch: str, ts: str) -> list[dict]:
    _ensure_control(con)
    results = []
    for name, severity, scope, sql in _DQ_CHECKS:
        try:
            failed = con.execute(_to_logical_views(sql)).fetchone()[0] or 0
        except sqlite3.OperationalError as e:
            failed, scope = -1, f"{scope} (error: {e})"
        passed = 1 if failed == 0 else 0
        con.execute(
            "INSERT INTO dw_dq_results "
            "(batch_id, check_name, scope, severity, failed_count, passed, run_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (batch, name, scope, severity, failed, passed, ts),
        )
        results.append(
            {
                "check": name,
                "severity": severity,
                "scope": scope,
                "failed": failed,
                "passed": bool(passed),
            }
        )
    con.commit()
    return results


def build_all(
    *,
    wh_path: Path = WAREHOUSE_DB,
    source_path: Path = SOURCE_DB,
    enrichment_db: Path = ENRICHMENT_DB,
    cmas_db: Path = CMAS_DB,
    eprocure_db: Path = EPROCURE_DB,
    seed_history_db: Path | None = None,
    log=print,
) -> dict:
    import time

    ts = datetime.now().isoformat(timespec="seconds")
    # microseconds keep the batch id unique even for rapid successive rebuilds
    batch = "batch_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    con = _connect(wh_path, source_path)
    # Build-speed pragmas, SAFE ONLY HERE: warehouse.db is a fully derived
    # artifact rebuilt from scratch — a crash mid-build costs a retry, never
    # data. Durability is off for the build connection only (the shared
    # _connect stays default for readers/DQ-only runs).
    for pragma in (
        "PRAGMA journal_mode=OFF",
        "PRAGMA synchronous=OFF",
        "PRAGMA temp_store=MEMORY",
        "PRAGMA cache_size=-262144",  # 256MB page cache
    ):
        con.execute(pragma)
    timings: dict[str, float] = {}

    def _timed(stage: str, fn):
        t0 = time.monotonic()
        out = fn()
        timings[stage] = round(time.monotonic() - t0, 1)
        return out

    try:
        _ensure_control(con)
        con.execute(
            "INSERT INTO dw_batch (batch_id, started_at, status) VALUES (?, ?, 'running')",
            (batch, ts),
        )
        log(f"[{batch}] bronze...")
        counts = _timed(
            "bronze", lambda: build_bronze(con, batch, ts, enrichment_db, cmas_db, eprocure_db)
        )
        con.commit()
        if seed_history_db is not None:
            # before capture, so the signature gate sees prior runs' snapshots
            _timed("history_seed", lambda: seed_history(con, seed_history_db, log=log))
        appended = _timed("history", lambda: capture_document_history(con, batch, ts))
        counts["dw_document_history_appended"] = appended
        log(f"[{batch}] history: +{appended} snapshot(s)")
        log(f"[{batch}] silver...")
        counts |= _timed("silver", lambda: build_silver(con, batch, ts))
        con.commit()
        log(f"[{batch}] gold...")
        counts |= _timed("gold", lambda: build_gold(con, batch, ts))
        con.commit()
        log(f"[{batch}] data quality...")
        dq = _timed("dq", lambda: run_dq(con, batch, ts))
        fin = datetime.now().isoformat(timespec="seconds")
        # Error-severity checks GATE the build: record the batch as failed (not "ok")
        # so downstream serve-export/publish and the CLI exit code refuse to proceed.
        errors = [d for d in dq if not d["passed"] and d["severity"] == "error"]
        status = "error" if errors else "ok"
        con.execute(
            "UPDATE dw_batch SET finished_at=?, status=?, row_counts=? WHERE batch_id=?",
            (fin, status, json.dumps(counts), batch),
        )
        con.commit()
    finally:
        con.close()
    warns = [d for d in dq if not d["passed"] and d["severity"] == "warn"]
    total = round(sum(timings.values()), 1)
    # One greppable line per build — the enrich workflow lifts it into the step
    # summary so duration EROSION is a visible trend, not a surprise timeout
    # (the 2026-07-28 lesson: the 5x data expansion took builds from ~7 to
    # ~15+ min and nothing announced it).
    stage_str = " ".join(f"{k}={v}s" for k, v in timings.items())
    log(f"[{batch}] build timings: {stage_str} total={total}s")
    log(f"[{batch}] done. rows={counts}")
    if warns:
        log(f"[{batch}] DQ warnings: {[(d['check'], d['failed']) for d in warns]}")
    if errors:
        failed = [(d["check"], d["failed"]) for d in errors]
        log(f"[{batch}] DQ ERRORS (build GATED, not exported): {failed}")
        raise DwBuildError(
            f"{len(errors)} error-severity data-quality check(s) failed: {failed}. "
            "Batch recorded as 'error'; fix the source data and rebuild before publishing."
        )
    return {"batch": batch, "counts": counts, "dq": dq, "errors": errors, "timings": timings}


def export_serve_db(wh_path: Path = WAREHOUSE_DB, serve_path: Path = SERVE_DB, log=print) -> dict:
    """Write a slim, serving-only copy of the warehouse for the read-only front ends.

    ``warehouse_query`` (and thus the MCP server + web app) only reaches
    ``gold_*``/``lv_*``/``dim_*``/``fact_*``. This copies exactly those into a fresh
    ``warehouse-serve.db`` and drops ``bronze_*``/``silver_*`` and the append-only
    ``dw_document_history`` — ~95% of the file. A few ``gold_*`` marts are *views*
    over those dropped layers (contract history, supplier master/enriched); they are
    **materialized** into tables so the slim DB is self-contained and returns
    identical results. Query-relevant indexes are recreated, then VACUUM compacts.
    """
    import time

    t0 = time.monotonic()
    wh_path, serve_path = Path(wh_path), Path(serve_path)
    if not wh_path.exists():
        raise FileNotFoundError(f"{wh_path} not found — build the warehouse first")
    serve_path.unlink(missing_ok=True)
    drop_markers = ("bronze_", "silver_", "dw_document_history")
    con = sqlite3.connect(wh_path)
    try:
        objs = con.execute(
            "SELECT name, type, sql FROM sqlite_master WHERE type IN ('table','view') AND ("
            "name LIKE 'gold_%' OR name LIKE 'lv_%' OR name LIKE 'dim_%' OR name LIKE 'fact_%')"
        ).fetchall()
        tables = [n for n, t, _ in objs if t == "table"]
        views = [(n, sql) for n, t, sql in objs if t == "view"]
        # Views over the dropped layers can't survive as views — materialize them.
        dep_views = [n for n, sql in views if any(m in (sql or "") for m in drop_markers)]
        pure_views = [(n, sql) for n, sql in views if n not in dep_views]
        idx_ddl = [
            sql
            for (tbl, sql) in con.execute(
                "SELECT tbl_name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
            ).fetchall()
            if tbl in set(tables)
        ]
        con.execute("ATTACH DATABASE ? AS serve", (str(serve_path),))
        for n in tables + dep_views:  # dim/fact/gold-tables + the materialized marts
            con.execute(f'CREATE TABLE serve."{n}" AS SELECT * FROM main."{n}"')  # noqa: S608
        con.commit()
        con.execute("DETACH DATABASE serve")
    finally:
        con.close()
    # Recreate the self-contained views (lv_ + remaining gold_) from their DDL, then
    # compact. SQLite creates views lazily, so order doesn't matter; references
    # resolve within the slim DB at query time.
    serve = sqlite3.connect(serve_path)
    try:
        for _, sql in pure_views:
            serve.execute(sql)
        for sql in idx_ddl:
            serve.execute(sql)
        serve.commit()
    finally:
        serve.close()
    # Row counts for the front ends' schema listings, counted once here instead
    # of on every NL question (~60s of COUNT(*) over the aggregate views).
    from . import warehouse_query

    warehouse_query.record_row_counts(serve_path)
    serve = sqlite3.connect(serve_path)
    try:
        serve.execute("VACUUM")
    finally:
        serve.close()
    before, after = wh_path.stat().st_size, serve_path.stat().st_size
    log(
        f"serve-export: {before / 1e6:.0f}MB -> {after / 1e6:.0f}MB "
        f"({len(tables)} tables, {len(dep_views)} marts materialized, "
        f"{len(pure_views)} views, {len(idx_ddl)} indexes) "
        f"in {time.monotonic() - t0:.0f}s"
    )
    return {
        "tables": len(tables),
        "materialized": len(dep_views),
        "views": len(pure_views),
        "indexes": len(idx_ddl),
        "bytes_before": before,
        "bytes_after": after,
    }


MARTS_DIR = scprs.DATA_DIR / "marts"  # BI-friendly CSV exports (Power BI / Excel)

# Curated BI export surface: modest-sized, dashboard-shaped marts plus two
# export-only aggregates over gold_document (document grain would be ~1.5M rows
# of CSV churn per publish — aggregate here instead; drill-through needs go to
# the MCP/NL front ends, not the CSV feed).
_MART_CSV_EXPORTS: dict[str, str] = {
    "gold_monthly_spend": "SELECT * FROM gold_monthly_spend",
    "gold_canonical_supplier_spend": "SELECT * FROM gold_canonical_supplier_spend",
    "gold_acquisition_spend": "SELECT * FROM gold_acquisition_spend",
    "gold_supplier_acquisition_profile": "SELECT * FROM gold_supplier_acquisition_profile",
    "gold_market_concentration": "SELECT * FROM gold_market_concentration",
    "gold_supplier_certification": "SELECT * FROM gold_supplier_certification",
    "gold_supplier_cmas": "SELECT * FROM gold_supplier_cmas",
    "gold_eprocure_posted_opportunity": "SELECT * FROM gold_eprocure_posted_opportunity",
    "gold_eprocure_event_demand": "SELECT * FROM gold_eprocure_event_demand",
    "gold_contract_amendments": "SELECT * FROM gold_contract_amendments",
    "department_fiscal_year_spend": (
        "SELECT department_name, business_unit, fiscal_year, "
        "COUNT(*) AS document_count, SUM(grand_total) AS total_value "
        "FROM gold_document WHERE fiscal_year IS NOT NULL "
        "GROUP BY department_name, business_unit, fiscal_year"
    ),
    "supplier_fiscal_year_spend": (
        "SELECT canonical_name, fiscal_year, "
        "COUNT(*) AS document_count, SUM(grand_total) AS total_value "
        "FROM gold_document WHERE fiscal_year IS NOT NULL "
        "GROUP BY canonical_name, fiscal_year"
    ),
}


# The Kimball star, exported join-ready for BI relationship modeling (Power BI
# drill-through). Exported through the lv_* logical views so key/attribute
# names are the friendly ones; facts and dims share surrogate keys
# (supplier_key, dept_key, acq_key, buyer_key, unspsc_key, start_date_key ->
# dim_date.date_key). Parquet, not CSV: fact_document is ~1.5M rows and this
# ships on every publish cycle.
_STAR_EXPORTS = (
    "lv_fact_document",
    "lv_fact_line",
    "lv_fact_associated_po",
    "lv_dim_supplier",
    "lv_dim_department",
    "lv_dim_date",
    "lv_dim_acquisition",
    "lv_dim_buyer",
    "lv_dim_unspsc",
)


def export_star_parquet(
    serve_path: Path = SERVE_DB, star_dir: Path | None = None, log=print
) -> dict[str, int]:
    """Write the star schema as Parquet files under ``marts/star/`` for BI tools.

    Reads the ``lv_*`` views from the slim serve DB (run ``export_serve_db``
    first); published with the mart CSVs by ``data_sync.publish_serve_db``."""
    import pandas as pd

    serve_path = Path(serve_path)
    star_dir = Path(star_dir) if star_dir else MARTS_DIR / "star"
    if not serve_path.exists():
        raise FileNotFoundError(f"{serve_path} not found — run `warehouse serve-export` first")
    star_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    con = sqlite3.connect(f"file:{serve_path}?mode=ro", uri=True)
    try:
        for view in _STAR_EXPORTS:
            name = view.removeprefix("lv_")
            df = pd.read_sql(f'SELECT * FROM "{view}"', con)  # noqa: S608 - internal constant
            out = star_dir / f"{name}.parquet"
            df.to_parquet(out, index=False)
            counts[name] = len(df)
            log(f"star-parquet: {out.name} ({len(df)} rows)")
    finally:
        con.close()
    return counts


def export_mart_csvs(
    serve_path: Path = SERVE_DB, marts_dir: Path = MARTS_DIR, log=print
) -> dict[str, int]:
    """Write the curated marts as CSVs for BI tools (Power BI Web connector).

    Reads from the slim SERVE DB (self-contained — run ``export_serve_db``
    first), so the CSVs always match what the online front ends serve. The
    directory is published next to ``warehouse-serve.db`` by
    ``data_sync.publish_serve_db`` and refreshes on the same CI cadence.
    """
    import csv

    serve_path, marts_dir = Path(serve_path), Path(marts_dir)
    if not serve_path.exists():
        raise FileNotFoundError(f"{serve_path} not found — run `warehouse serve-export` first")
    marts_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    con = sqlite3.connect(f"file:{serve_path}?mode=ro", uri=True)
    try:
        for name, sql in _MART_CSV_EXPORTS.items():
            cur = con.execute(sql)
            out = marts_dir / f"{name}.csv"
            with out.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow([d[0] for d in cur.description])
                rows = 0
                for row in cur:
                    writer.writerow(row)
                    rows += 1
            counts[name] = rows
            log(f"mart-csv: {out.name} ({rows} rows)")
    finally:
        con.close()
    return counts


def _cli() -> None:
    ap = argparse.ArgumentParser(description="SCPRS medallion warehouse (bronze/silver/gold).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    bld = sub.add_parser("build", help="Build all layers from data/scprs.db")
    bld.add_argument(
        "--seed-history",
        default=None,
        metavar="PATH",
        help="merge a persisted dw_document_history (export-history's file) before capture",
    )
    exh = sub.add_parser(
        "export-history",
        help="Write dw_document_history alone to a file for persistence between CI runs",
    )
    exh.add_argument("--out", default=str(HISTORY_DB))
    sub.add_parser("dq", help="Run data-quality checks against the current warehouse")
    sub.add_parser("info", help="Show layer row counts and last batch")
    sub.add_parser(
        "serve-export",
        help="Write the slim serving-only DB (gold + star) + the BI mart CSVs for Power BI",
    )
    args = ap.parse_args()

    if args.cmd == "build":
        build_all(seed_history_db=Path(args.seed_history) if args.seed_history else None)
    elif args.cmd == "export-history":
        export_history(out_path=Path(args.out))
    elif args.cmd == "serve-export":
        export_serve_db()
        export_mart_csvs()
        export_star_parquet()
    elif args.cmd == "dq":
        con = _connect()
        try:
            ts = datetime.now().isoformat(timespec="seconds")
            for r in run_dq(con, "adhoc", ts):
                mark = "PASS" if r["passed"] else f"{r['severity'].upper()}({r['failed']})"
                print(f"  [{mark:>10}] {r['check']:<26} {r['scope']}")
        finally:
            con.close()
    elif args.cmd == "info":
        con = _connect()
        try:
            tables = [
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND (name LIKE 'bronze_%' OR name LIKE 'silver_%' OR name LIKE 'dim_%' "
                    "OR name LIKE 'fact_%' OR name LIKE 'dw_%') ORDER BY name"
                ).fetchall()
            ]
            for t in tables:
                print(f"  {t:<28} {_count(con, t):>10,} rows")
            last = con.execute(
                "SELECT batch_id, finished_at, status FROM dw_batch "
                "ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            print("\nlast batch:", last)
        finally:
            con.close()


if __name__ == "__main__":
    _cli()
