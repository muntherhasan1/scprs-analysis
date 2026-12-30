"""Static JSON export for the vendor web app (MVP data contract, schema v1).

The app is a static site: every number it shows is precomputed here, so the
front end never sums, dedupes or joins. Reads the slim serve DB (run
``warehouse serve-export`` first) and writes, under ``data/app/``:

  meta.json                      freshness + coverage the UI shows beside totals
  opportunities.json             open solicitations, soonest close first
  departments/index.json         one row per business unit (loaded or not)
  departments/{bu}.json          one page's data per business unit
  suppliers/index.json           one row per canonical supplier (search)
  suppliers/shard-{NN}.json      supplier pages keyed by canonical_id; NN = last 2 digits
  insights/overview.json         the dashboard home: headline, trends, mixes, closing soon
  insights/{vector}/{key}.json   a page per acquisition type, size bucket, product category
  search.json                    small index over departments (+ aliases) and the vectors
  cmas/agreements.json           every CMAS agreement + filter facets (the CMAS tab)

Grain rules (the contract's): documents are current-version (``gold_document``);
every supplier figure is per CANONICAL supplier computed here from
``gold_document`` (the share / HHI marts are canonical too since 2026-10, but
the export keeps its own computation so it doesn't depend on them). Unloaded
departments get ``loaded: false`` and null spend blocks, never zeros.

    python -m src.app_export [--out DIR]
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from . import scprs
from .public_bodies import is_public_body
from .rebids import rebid_signals
from .reconcile import load_fiscal_deferred
from .warehouse import (
    CMAS_DB,
    EPROCURE_DB,
    SERVE_DB,
    WAREHOUSE_DB,
    headline_limit,
)

APP_DIR = scprs.DATA_DIR / "app"
SCHEMA_VERSION = 1
TOP_N = 25
RECENT_CONTRACTS = 10
# recompetes.json: active contracts whose term ends within this many days, of at
# least this value (2026-11 real data: 13,513 active procurement contracts end
# within a year, too many to list unfiltered).
RECOMPETE_DAYS = 365
RECOMPETE_MIN_VALUE = 100_000.0
# Left out of recompetes.json for now. Caltrans records whole construction
# contracts as Encumbrance Only, so whether they belong is open (Contract Lens B7).
FUNDING_RECORD = "Encumbrance Only"
# Departments whose rebid signals (src/rebids.py) were checked by hand, 2026-12-30: the only
# ones the rebid page lists. Add one after checking its largest contracts the same way.
REBID_REVIEWED = ("2740", "3540", "5225")
SHARDS = 100


# Not every "supplier" is a company a vendor competes with: interagency
# agreements name a state department/campus (DEPT518000, UNIV678000), and
# redacted or pooled payees get placeholder ids (0820CFD "DOJ CONFIDENTIAL",
# 4500SGP single-pay, UNKNOWN). The app labels these instead of hiding them,
# so totals still reconcile.
_GOVERNMENT_ID = re.compile(r"^(DEPT|UNIV)\d+$")
_PLACEHOLDER_ID = re.compile(r"^(\d+(CFD|SGP)|UNKNOWN)$")


def _supplier_kind(canonical_id: str, name: str | None) -> str:
    """``government`` (a state department or campus, by id), ``placeholder``,
    ``public_agency`` (a county, city, district or federal body, by name) or ``company``."""
    if _GOVERNMENT_ID.match(canonical_id):
        return "government"
    if _PLACEHOLDER_ID.match(canonical_id):
        return "placeholder"
    return "public_agency" if is_public_body(name) else "company"


def _shard(canonical_id: str) -> str:
    return f"{int(canonical_id[-2:]) % SHARDS:02d}" if canonical_id[-2:].isdigit() else "xx"


def _money(v) -> float | None:
    return None if v is None else round(float(v), 2)


def _rows(con: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    cur = con.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur]


LOST_CHARACTER = "\u00bf"  # ¿
_CONTRACTION = re.compile(r"(?:s|t|d|m|ll|re|ve)(?![A-Za-z])")
_OPENERS = "([{\"'"
_CLOSERS = ".,;:!?)]}"


def restore_lost_punctuation(text: str | None) -> str | None:
    """Put back the punctuation PeopleSoft lost.

    Cal eProcure stores characters outside its charset (curly quotes,
    apostrophes, dashes) as "¿", so bid text reads "DIR¿s", "(¿DGS¿)" or
    "Services ¿ Southern California". Each "¿" becomes the obvious character
    for where it sits (the owner's call, 2026-11-18):
    between spaces a dash; before s/t/d/m/ll/re/ve, or after a word with no
    quote open, an apostrophe; at the start of a word an opening quote, closed
    by the next "¿" at the end of a word; inside a word a hyphen; otherwise an
    em dash.

    Used on bid text only. SCPRS contract item titles also use "¿" for symbols
    (Core¿ i7 = ™, 14¿" = ½, ¿g/mL = µ), where no guess is obvious, so they
    keep it. Department names keep it too: they join a bid to its department.
    """
    if not text or LOST_CHARACTER not in text:
        return text
    out: list[str] = []
    quote_open = False
    for i, ch in enumerate(text):
        if ch != LOST_CHARACTER:
            out.append(ch)
            continue
        prev = text[i - 1] if i > 0 else ""
        nxt = text[i + 1] if i + 1 < len(text) else ""
        space_before = prev == "" or prev.isspace()
        space_after = nxt == "" or nxt.isspace()
        if space_before and space_after:
            out.append("–")
        elif prev.isalpha() and _CONTRACTION.match(text, i + 1):
            out.append("'")
        elif (
            prev.isalpha() and nxt.isupper() and (i < 2 or not text[i - 2].isalpha())
        ):  # O¿Brien, D¿Angelo
            out.append("'")
        elif (space_before or prev in _OPENERS) and not space_after:
            out.append('"')
            quote_open = True
        elif space_after or nxt in _CLOSERS:
            if quote_open or not prev.isalpha():
                out.append('"')
                quote_open = False
            else:
                out.append("'")  # plural possessive: years¿ experience
        elif prev.isalnum() and nxt.isalnum():
            out.append("-")
        else:
            out.append("—")
    return "".join(out)


def _write(path: Path, payload: dict, generated_at: str) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"schema_version": SCHEMA_VERSION, "generated_at": generated_at, **payload}
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    path.write_text(text, encoding="utf-8")
    return len(text.encode("utf-8"))


def _optional_scalar(db: Path, sql: str):
    """One value from an optional side DB; None if the DB/table is absent."""
    if not Path(db).exists():
        return None
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = con.execute(sql).fetchone()
        return row[0] if row else None
    except sqlite3.OperationalError:
        return None
    finally:
        con.close()


def _hhi(values: list[float]) -> tuple[float | None, float | None]:
    """(HHI 0-10000, top supplier % 0-100) over the positive values: a $0 or net-credit
    supplier has no share. (None, None) when no value is positive."""
    vals = [v for v in values if v and v > 0]
    total = sum(vals)
    if not total:
        return None, None
    shares = [v / total for v in vals]
    return round(sum(s * s for s in shares) * 10000, 0), round(100 * max(shares), 1)


def _undated(con, key: str) -> dict[str, dict]:
    """{key: count and value} of the procurement contracts with no start date. They have no
    fiscal year, so each page states them beside its year breakdown. ``key`` is a column name
    from this module."""
    return {
        r["k"]: {"document_count": r["n"], "total_value": _money(r["v"]) or 0.0}
        for r in _rows(
            con,
            f"SELECT {key} AS k, COUNT(*) AS n, SUM(grand_total) AS v FROM gold_procurement "  # noqa: S608 — internal column name
            "WHERE fiscal_year IS NULL GROUP BY 1",
        )
    }


def _none_undated() -> dict:
    return {"document_count": 0, "total_value": 0.0}


def _eprocure_url(business_unit: str | None, event_id: str | None) -> str | None:
    """Cal eProcure's public page for one event: /event/{business unit}/{event id}.

    Confirmed in a browser on 2026-11-15 for 8 departments and every ID shape
    posted then (0000040541, 11A4467, 26-165, C26004, 2CA08061, 3742). The event
    grid carries no business unit, so the department-name match supplies it;
    no match, no link (the front end falls back to the event search)."""
    if not business_unit or not event_id or not event_id.strip():
        return None
    bu, eid = quote(business_unit.strip(), safe=""), quote(event_id.strip(), safe="")
    return f"https://caleprocure.ca.gov/event/{bu}/{eid}"


# Bid type from the title's own token (departments put it there: "RFQ #2026061",
# "IFB 2175", "RFP-IT-2026-214"). "RFQ" is a Request for Quotation in most state
# buying but a Request for *Qualifications* at UC and in construction: it reads
# as qualifications when the title says so or eProcure posted it in its
# "Request For Information" format (UC Davis "RFQ for Design Professional
# Services", UC Santa Cruz "RFQ - 3742", 2026-11-16). With no token, that format
# gives "RFI"; anything else is left null rather than guessed.
_BID_TYPES = {
    "RFQ": "Request for Quotation",
    "RFQUAL": "Request for Qualifications",
    "IFB": "Invitation for Bid",
    "RFP": "Request for Proposal",
    "RFO": "Request for Offer",
    "RFI": "Request for Information",
}
_BID_TYPE_TOKEN = re.compile(r"\b(RFQ|IFB|RFP|RFO|RFI)\b", re.I)
_QUALIFICATIONS = re.compile(r"\bqualifications?\b|\bRFQual\b|\bSOQ\b", re.I)
# eProcure's UNSPSC descriptions abbreviate ("Special trade construction & maint
# srvcs - Floor laying"); spelled out for display.
_UNSPSC_ABBREVIATIONS = {
    "srvcs": "services",
    "srvc": "service",
    "svcs": "services",
    "maint": "maintenance",
    "mgmt": "management",
    "equip": "equipment",
    "mfg": "manufacturing",
    "condit.": "conditioning",
    "orgs": "organizations",
}
BID_DESCRIPTION_MAX = 600  # characters of a bid's description shipped to the app


def _bid_type(event_name: str | None, is_information_request) -> str | None:
    name = event_name or ""
    m = _BID_TYPE_TOKEN.search(name)
    code_in_title = m.group(1).upper() if m else None
    if _QUALIFICATIONS.search(name) and code_in_title in (None, "RFQ"):
        return "RFQUAL"
    if code_in_title == "RFQ" and is_information_request:
        return "RFQUAL"
    if code_in_title:
        return code_in_title
    return "RFI" if is_information_request else None


def _unspsc_label(name: str | None) -> str | None:
    """One UNSPSC name as shown: abbreviations spelled out, sentence case with
    acronyms kept ("Building Facility Infrastructure maint srvcs" ->
    "Building facility infrastructure maintenance services"; HVAC stays)."""
    words = []
    for i, w in enumerate((name or "").split()):
        w = _UNSPSC_ABBREVIATIONS.get(w.lower(), w)
        if i and w[:1].isupper() and not w.isupper():
            w = w.lower()
        words.append(w)
    out = " ".join(words)
    return (out[:1].upper() + out[1:]) or None


def _unspsc_parts(description: str | None) -> list[str]:
    """eProcure writes a UNSPSC description as "Family - Class[ - Commodity]"."""
    return [x.strip() for x in (description or "").split(" - ") if x.strip()]


def _work_type(description: str | None) -> str | None:
    """A UNSPSC description's class-level name, spelled out ("Floor laying",
    "Pest control"); a family-level code falls back to the family name."""
    parts = _unspsc_parts(description)
    if not parts:
        return None
    return _unspsc_label(parts[1] if len(parts) > 1 else parts[0])


_CLOCK = re.compile(r"\b(1[0-2]|0?[1-9]):([0-5]\d)\s*([AP])M\b", re.IGNORECASE)


def _closing_time(raw: str | None) -> str | None:
    """'01/15/2025 5:00PM PST' -> '5:00 PM' (Pacific); None when it has no hour."""
    m = _CLOCK.search(raw or "")
    return f"{int(m.group(1))}:{m.group(2)} {m.group(3).upper()}M" if m else None


def _has_columns(con, table: str, cols: tuple[str, ...]) -> bool:
    have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}  # noqa: S608 - internal name
    return set(cols) <= have


def _child_rows(con, table: str, cols: str) -> dict[tuple[str, str], list[tuple]]:
    """{(department_name, event_id): [rows in page order]} from a detail mart, or
    {} on a serve DB built before the mart existed."""
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ? AND type IN ('table', 'view')", (table,)
    ).fetchone():
        return {}
    out: dict[tuple[str, str], list[tuple]] = defaultdict(list)
    for r in con.execute(
        f"SELECT department_name, event_id, {cols} FROM {table} "  # noqa: S608 - internal constants
        "ORDER BY department_name, event_id, ord"
    ):
        out[(r[0], r[1])].append(tuple(r[2:]))
    return out


_DETAIL_OPP_COLUMNS = (
    "published_date",
    "event_version",
    "is_information_request",
    "prebid_mandatory",
    "prebid_date",
    "prebid_time",
    "prebid_location",
    "prebid_comments",
    "description",
    "details_read_at",
)


def _opportunities(
    con, today: str, loaded: set[str], categories: list[dict] | None = None
) -> list[dict]:
    """Open bids, soonest close first. With bid detail pages read (scprs-analysis
    eprocure extract-details), each also says what kind of work it is (UNSPSC
    codes -> product categories and work types), the license classes and
    counties it names, its pre-bid conference and its bid type; those fields are
    null / empty for a bid not read yet (``details_read`` is false)."""
    detail = _has_columns(con, "gold_eprocure_posted_opportunity", _DETAIL_OPP_COLUMNS)
    extra = (", " + ", ".join(_DETAIL_OPP_COLUMNS)) if detail else ""
    if _has_columns(con, "gold_eprocure_posted_opportunity", ("bid_close_raw",)):
        extra += ", bid_close_raw"
    rows = _rows(
        con,
        "SELECT event_id, event_name, department_name, business_unit, bid_close_date, "  # noqa: S608 - fixed column choice
        f"sb_only, dvbe_only, sb_or_dvbe{extra} FROM gold_eprocure_posted_opportunity "
        "WHERE bid_close_date >= ? ORDER BY bid_close_date, event_name",
        (today,),
    )
    codes = _child_rows(con, "gold_eprocure_event_unspsc", "unspsc, unspsc_description")
    licenses = _child_rows(con, "gold_eprocure_event_license", "license_type, license_description")
    areas = _child_rows(con, "gold_eprocure_event_service_area", "county")
    match = _category_matcher(categories) if categories else None
    items = []
    for r in rows:
        key = (r["department_name"], r["event_id"])
        read = bool(r.get("details_read_at"))
        unspsc = [{"code": c, "description": d} for c, d in codes.get(key, [])]
        mandatory = r.get("prebid_mandatory")
        description = restore_lost_punctuation(r.get("description"))
        items.append(
            {
                "event_id": r["event_id"],
                "event_name": restore_lost_punctuation(r["event_name"]),
                "department_name": r["department_name"],
                "business_unit": r["business_unit"],
                "department_loaded": r["business_unit"] in loaded,
                "bid_close_date": r["bid_close_date"],
                "bid_close_time": _closing_time(r.get("bid_close_raw")),
                "sb_only": bool(r["sb_only"]),
                "dvbe_only": bool(r["dvbe_only"]),
                # Set aside for SB *or* DVBE bidders ("SB/DVBE ONLY") — neither flag above.
                "sb_or_dvbe": bool(r["sb_or_dvbe"]),
                "eprocure_url": _eprocure_url(r["business_unit"], r["event_id"]),
                "bid_type": _bid_type(r["event_name"], r.get("is_information_request")),
                "is_information_request": bool(r.get("is_information_request")),
                "details_read": read,
                "published_date": r.get("published_date"),
                "amended": (r.get("event_version") or 1) > 1 if read else None,
                "description": (
                    description[:BID_DESCRIPTION_MAX].rstrip() + "…"
                    if description and len(description) > BID_DESCRIPTION_MAX
                    else description
                ),
                "categories": (
                    list(dict.fromkeys(match(u["code"]) for u in unspsc)) if match else []
                ),
                "work_types": list(
                    dict.fromkeys(w for u in unspsc if (w := _work_type(u["description"])))
                ),
                "unspsc": unspsc,
                # UNSPSC family (4 digits) and class (6 digits) of each code, for
                # the type-of-work tree (facets.type_of_work_tree).
                "unspsc_families": list(
                    dict.fromkeys(u["code"][:4] for u in unspsc if len(u["code"]) >= 4)
                ),
                "unspsc_classes": list(
                    dict.fromkeys(
                        u["code"][:6]
                        for u in unspsc
                        if len(u["code"]) >= 6 and len(_unspsc_parts(u["description"])) > 1
                    )
                ),
                "licenses": [{"code": t, "description": d} for t, d in licenses.get(key, [])],
                "service_area": [c for (c,) in areas.get(key, [])],
                "prebid_conference": (
                    {
                        "mandatory": bool(mandatory),
                        "date": r.get("prebid_date"),
                        "time": r.get("prebid_time"),
                        "location": restore_lost_punctuation(r.get("prebid_location")),
                        "comments": restore_lost_punctuation(r.get("prebid_comments")),
                    }
                    if mandatory is not None
                    else None
                ),
            }
        )
    return items


def _opportunity_facets(items: list[dict], categories: list[dict]) -> dict:
    """Precomputed filter values with bid counts (the app never counts), largest first."""
    labels = {c["key"]: c["label"] for c in categories}
    labels[OTHER_CATEGORY[0]] = OTHER_CATEGORY[1]

    def tally(values) -> list[tuple]:
        return sorted(Counter(values).items(), key=lambda kv: (-kv[1], str(kv[0])))

    match = _category_matcher(categories)
    fam_names, cls_names, fam_cats = (defaultdict(Counter) for _ in range(3))
    for i in items:
        for u in i["unspsc"]:
            parts, code = _unspsc_parts(u["description"]), u["code"]
            if len(code) < 4 or not parts:
                continue
            fam_names[code[:4]][_unspsc_label(parts[0])] += 1
            fam_cats[code[:4]][match(code)] += 1
            if len(code) >= 6 and len(parts) > 1:
                cls_names[code[:6]][_unspsc_label(parts[1])] += 1
    fam_bids = Counter(f for i in items for f in i["unspsc_families"])
    cls_bids = Counter(c for i in items for c in i["unspsc_classes"])
    cat_bids = Counter(c for i in items for c in i["categories"])
    tree: dict[str, list] = defaultdict(list)
    for fam, n in fam_bids.items():
        classes = sorted(
            (
                {"key": c, "label": cls_names[c].most_common(1)[0][0], "bid_count": cls_bids[c]}
                for c in cls_bids
                if c[:4] == fam and cls_names[c]
            ),
            key=lambda x: (-x["bid_count"], x["label"]),
        )
        tree[fam_cats[fam].most_common(1)[0][0]].append(
            {
                "key": fam,
                "label": fam_names[fam].most_common(1)[0][0],
                "bid_count": n,
                "classes": classes,
            }
        )
    type_of_work_tree = sorted(
        (
            {
                "key": cat,
                "label": labels.get(cat, cat),
                "bid_count": cat_bids[cat],
                "families": sorted(fams, key=lambda x: (-x["bid_count"], x["label"])),
            }
            for cat, fams in tree.items()
        ),
        key=lambda x: (-x["bid_count"], x["label"]),
    )
    return {
        # Category -> UNSPSC family -> class, each with its open-bid count: the
        # "type of work" filter tree (names spelled out, most common wording).
        "type_of_work_tree": type_of_work_tree,
        "categories": [
            {"key": k, "label": labels.get(k, k), "bid_count": n}
            for k, n in tally(c for i in items for c in i["categories"])
        ],
        "work_types": [
            {"label": k, "bid_count": n}
            for k, n in tally(w for i in items for w in i["work_types"])
        ],
        "licenses": [
            {"code": code, "description": desc, "bid_count": n}
            for (code, desc), n in tally(
                (lic["code"], lic["description"]) for i in items for lic in i["licenses"]
            )
        ],
        "counties": [
            {"county": k, "bid_count": n}
            for k, n in tally(c for i in items for c in i["service_area"])
        ],
        "bid_types": [
            {"code": k, "label": _BID_TYPES[k], "bid_count": n}
            for k, n in tally(i["bid_type"] for i in items if i["bid_type"])
        ],
        "mandatory_prebid_count": sum(
            1 for i in items if (i["prebid_conference"] or {}).get("mandatory")
        ),
    }


def _fy_partial(fiscal_year: int, coverage_from: str, coverage_to: str, today: str) -> bool:
    """True when the data window doesn't span the whole Jul-Jun fiscal year.

    Coverage ends at today at the latest: future-dated start dates (contracts
    entered ahead of their term) must not make a year still in progress -- or
    one that hasn't started -- look complete."""
    return coverage_from > f"{fiscal_year - 1}-07-01" or min(coverage_to, today) < (
        f"{fiscal_year}-06-30"
    )


def _supplier_flags(con, today: str) -> dict[str, dict]:
    flags: dict[str, dict] = defaultdict(
        lambda: {"sb_certified": False, "dvbe_certified": False, "cmas_holder": False}
    )
    for r in _rows(
        con,
        "SELECT canonical_id, cert_small_business, cert_micro_business, cert_dvbe "
        "FROM gold_supplier_certification WHERE cert_record_count > 0",
    ):
        f = flags[r["canonical_id"]]
        f["sb_certified"] = bool(r["cert_small_business"] or r["cert_micro_business"])
        f["dvbe_certified"] = bool(r["cert_dvbe"])
    # A CMAS holder needs an agreement still in term: 21 of 558 matched
    # suppliers held only expired ones (2026-10) and read as current holders.
    for r in _rows(
        con,
        "SELECT canonical_id FROM gold_supplier_cmas "
        "WHERE cmas_agreement_count > 0 AND latest_term_end >= ?",
        (today,),
    ):
        flags[r["canonical_id"]]["cmas_holder"] = True
    return flags


def _departments(
    con,
    opps: list[dict],
    flags: dict[str, dict],
    aliases: dict[str, list[str]] | None = None,
    today: str | None = None,
) -> tuple[list[dict], dict]:
    """(index rows, {bu: page payload}) for every business unit in dim_department."""
    names = {
        r["business_unit"]: r["department_name"]
        for r in _rows(con, "SELECT business_unit, department_name FROM lv_dim_department")
    }
    head = {
        r["business_unit"]: r
        for r in _rows(
            con,
            "SELECT business_unit, MIN(start_date) AS coverage_from, "
            "MAX(start_date) AS coverage_to, COUNT(*) AS document_count, "
            "SUM(grand_total) AS total_value, COUNT(DISTINCT canonical_id) AS supplier_count "
            "FROM gold_procurement GROUP BY business_unit",
        )
    }
    by_fy = defaultdict(list)
    for r in _rows(
        con,
        "SELECT business_unit, fiscal_year, MIN(start_date) AS lo, MAX(start_date) AS hi, "
        "COUNT(*) AS document_count, SUM(grand_total) AS total_value FROM gold_procurement "
        "WHERE fiscal_year IS NOT NULL GROUP BY business_unit, fiscal_year ORDER BY fiscal_year",
    ):
        by_fy[r["business_unit"]].append(r)
    undated = _undated(con, "business_unit")
    mix = defaultdict(list)
    for r in _rows(
        con,
        "SELECT business_unit, acquisition_type, award_class, "
        "COUNT(*) AS document_count, SUM(grand_total) AS total_value "
        "FROM gold_procurement GROUP BY 1, 2, 3 ORDER BY total_value DESC",
    ):
        mix[r["business_unit"]].append(r)
    sup = defaultdict(list)
    for r in _rows(
        con,
        "SELECT business_unit, canonical_id, MAX(canonical_name) AS canonical_name, "
        "COUNT(*) AS document_count, SUM(grand_total) AS total_value FROM gold_procurement "
        "GROUP BY business_unit, canonical_id ORDER BY total_value DESC",
    ):
        sup[r["business_unit"]].append(r)
    market = defaultdict(lambda: defaultdict(list))
    for r in _rows(
        con,
        "SELECT business_unit, acquisition_type, canonical_id, SUM(grand_total) AS v "
        "FROM gold_procurement GROUP BY 1, 2, 3",
    ):
        market[r["business_unit"]][r["acquisition_type"]].append(r["v"])
    # What each department registered that is not procurement (award class X), shown beside
    # its procurement totals so nothing disappears silently.
    non_procurement = {
        r["business_unit"]: r
        for r in _rows(
            con,
            "SELECT business_unit, COUNT(*) AS document_count, SUM(grand_total) AS total_value "
            "FROM gold_document WHERE award_class = 'X' GROUP BY business_unit",
        )
    }
    # Reviewed contracts whose registered value is implausible (class Q): out of every total
    # until corrected, listed per department with the reason.
    quarantined = defaultdict(list)
    for r in _rows(
        con,
        "SELECT business_unit, purchase_document, canonical_name, grand_total, contract_flag "
        "FROM gold_document WHERE award_class = 'Q' ORDER BY grand_total DESC",
    ):
        quarantined[r["business_unit"]].append(r)
    demand = defaultdict(list)
    for r in _rows(
        con,
        "SELECT business_unit, event_year, event_count, sb_only_count, dvbe_only_count, "
        "set_aside_pct, sb_or_dvbe_count FROM gold_eprocure_event_demand "
        "WHERE business_unit IS NOT NULL ORDER BY event_year",
    ):
        demand[r.pop("business_unit")].append(r)
    opps_by_bu = defaultdict(list)
    for o in opps:
        if o["business_unit"]:
            opps_by_bu[o["business_unit"]].append(o)

    today = today or date.today().isoformat()
    index, pages = [], {}
    for bu, name in names.items():
        h = head.get(bu)
        loaded = h is not None
        row = {
            "business_unit": bu,
            "department_name": name,
            "aliases": (aliases or {}).get(bu, []),  # curated: Caltrans, CHP, DMV, ...
            "loaded": loaded,
            "coverage_from": h["coverage_from"] if loaded else None,
            "coverage_to": h["coverage_to"] if loaded else None,
            "document_count": h["document_count"] if loaded else None,
            "total_value": _money(h["total_value"]) if loaded else None,
            "open_opportunity_count": len(opps_by_bu[bu]),
        }
        index.append(row)
        page = dict(row)
        if loaded:
            # Governed classes: competitive share = C / (C + L + N); leveraged-agreement
            # purchases are reported beside it, never folded in.
            total = h["total_value"] or 0  # procurement value (class X excluded)
            by_class = defaultdict(float)
            for m in mix[bu]:
                by_class[m["award_class"]] += m["total_value"] or 0
            base = by_class["C"] + by_class["L"] + by_class["N"]
            page["supplier_count"] = h["supplier_count"]
            page["competitive_share_pct"] = round(100 * by_class["C"] / base, 1) if base else None
            page["leveraged_share_pct"] = round(100 * by_class["L"] / base, 1) if base else None
            page["noncompetitive_share_pct"] = (
                round(100 * by_class["N"] / base, 1) if base else None
            )
            npv = non_procurement.get(bu)
            page["non_procurement"] = {
                "document_count": npv["document_count"] if npv else 0,
                "total_value": _money(npv["total_value"]) if npv else 0.0,
            }
            page["quarantined"] = [
                {
                    "purchase_document": q["purchase_document"],
                    "canonical_name": q["canonical_name"],
                    "registered_value": _money(q["grand_total"]),
                    "reason": q["contract_flag"],
                }
                for q in quarantined.get(bu, [])
            ]
            page["spend_by_fiscal_year"] = [
                {
                    "fiscal_year": r["fiscal_year"],
                    "document_count": r["document_count"],
                    "total_value": _money(r["total_value"]),
                    "partial": _fy_partial(
                        r["fiscal_year"], h["coverage_from"], h["coverage_to"], today
                    ),
                }
                for r in by_fy[bu]
            ]
            page["undated"] = undated.get(bu, _none_undated())
            page["acquisition_mix"] = [
                {
                    **{k: m[k] for k in ("acquisition_type", "award_class", "document_count")},
                    "competitive_flag": AWARD_CLASS_FLAG[m["award_class"]],
                    "total_value": _money(m["total_value"]),
                }
                for m in mix[bu]
            ]
            page["top_suppliers"] = [
                {
                    "canonical_id": s["canonical_id"],
                    "canonical_name": s["canonical_name"],
                    "supplier_kind": _supplier_kind(s["canonical_id"], s["canonical_name"]),
                    "document_count": s["document_count"],
                    "total_value": _money(s["total_value"]),
                    "share_pct": round(100 * (s["total_value"] or 0) / total, 2) if total else None,
                    **flags[s["canonical_id"]],
                }
                for s in sup[bu][:TOP_N]
            ]
            page["top_suppliers_total_count"] = len(sup[bu])
            # Every supplier of the type counts, net credits included, so the values add up
            # to the acquisition mix; only the shares need a positive value (_hhi).
            conc = []
            for acq, vals in market[bu].items():
                hhi, top = _hhi(vals)
                conc.append(
                    {
                        "acquisition_type": acq,
                        "supplier_count": len(vals),
                        "hhi": hhi,
                        "top_supplier_pct": top,
                        "market_value": _money(sum(v or 0 for v in vals)),
                    }
                )
            page["market_concentration"] = sorted(conc, key=lambda c: -c["market_value"])
        else:
            for k in (
                "supplier_count",
                "competitive_share_pct",
                "spend_by_fiscal_year",
                "undated",
                "acquisition_mix",
                "top_suppliers",
                "top_suppliers_total_count",
                "market_concentration",
            ):
                page[k] = None
        page["solicitation_history"] = demand.get(bu, [])
        page["open_opportunities"] = opps_by_bu[bu]
        pages[bu] = page
    index.sort(key=lambda r: (not r["loaded"], -(r["total_value"] or 0), r["department_name"]))
    return index, pages


def _optional_column(con, column: str) -> str:
    """``column`` of gold_document, or NULL on a serve DB built before it existed
    (first_item_title: 2026-10; end_date: 2026-11)."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(gold_document)")}
    return column if column in cols else "NULL"


def add_rebid_signals(
    items: list[dict], contracts: list[dict], opps: list[dict], notes: list[dict]
) -> None:
    """Set ``rebid`` on every recompete item: src/rebids.py's reading for a reviewed
    department, null for the rest."""
    others = defaultdict(list)
    for c in contracts:
        others[c["business_unit"], c["canonical_id"]].append(c)
    for i in items:
        i["rebid"] = (
            rebid_signals(i, others[i["business_unit"], i["canonical_id"]], opps, notes)
            if i["business_unit"] in REBID_REVIEWED
            else None
        )


def _rebid_contracts(con, title: str) -> list[dict]:
    """Every procurement contract of a reviewed department that could be a follow-on."""
    marks = ", ".join("?" * len(REBID_REVIEWED))
    return _rows(
        con,
        "SELECT business_unit, purchase_document, canonical_id, acquisition_type, start_date, "  # noqa: S608 — fixed SQL
        f"end_date, grand_total, {title} AS title FROM gold_procurement "
        f"WHERE grand_total >= ? AND business_unit IN ({marks})",
        (RECOMPETE_MIN_VALUE, *REBID_REVIEWED),
    )


def _recompetes(con, flags: dict[str, dict], today: str, opps: list[dict]) -> dict | None:
    """recompetes.json: contracts whose term ends within RECOMPETE_DAYS -- work an
    incumbent holds now that may come back out to bid.

    Active procurement contracts (gold_procurement) of RECOMPETE_MIN_VALUE or more,
    funding records (Encumbrance Only) left out, soonest end first. Only a contract
    that lists an end date can appear, so ``end_date_coverage_pct`` says what share
    of those active contracts list one. None (no file) on a serve DB built before
    gold_document carried end_date."""
    if _optional_column(con, "end_date") == "NULL":
        return None
    window_to = (date.fromisoformat(today) + timedelta(days=RECOMPETE_DAYS)).isoformat()
    base = (
        "FROM gold_procurement WHERE status = 'Active' AND grand_total >= ? "
        "AND acquisition_type <> ?"
    )
    params = (RECOMPETE_MIN_VALUE, FUNDING_RECORD)
    active, with_end = con.execute(f"SELECT COUNT(*), COUNT(end_date) {base}", params).fetchone()  # noqa: S608 — fixed SQL
    rows = _rows(
        con,
        "SELECT business_unit, department_name, purchase_document, "  # noqa: S608 — fixed SQL
        f"{_optional_column(con, 'first_item_title')} AS title, canonical_id, canonical_name, "
        f"acquisition_type, acquisition_method, award_class, start_date, end_date, "
        f"grand_total {base} "
        "AND end_date BETWEEN ? AND ? ORDER BY end_date, grand_total DESC, purchase_document",
        (*params, today, window_to),
    )
    methods = load_award_methods()
    items = [
        {
            "business_unit": r["business_unit"],
            "department_name": r["department_name"],
            "purchase_document": r["purchase_document"],
            "title": r["title"],
            "canonical_id": r["canonical_id"],
            "canonical_name": r["canonical_name"],
            "supplier_kind": _supplier_kind(r["canonical_id"], r["canonical_name"]),
            **flags[r["canonical_id"]],
            "acquisition_type": r["acquisition_type"],
            "award_class": r["award_class"],
            "award_family": methods.get(r["acquisition_method"], {}).get("family"),
            "start_date": r["start_date"],
            "end_date": r["end_date"],
            "grand_total": _money(r["grand_total"]),
        }
        for r in rows
    ]
    contracts = _rebid_contracts(con, _optional_column(con, "first_item_title"))
    add_rebid_signals(items, contracts, opps, load_budget_notes())
    return {
        "reviewed_departments": list(REBID_REVIEWED),
        "window_from": today,
        "window_to": window_to,
        "min_value": RECOMPETE_MIN_VALUE,
        "total_count": len(items),
        "total_value": _money(sum(i["grand_total"] or 0 for i in items)),
        # Of the active contracts this list draws from, how many list an end date
        # (2026-11: about a third of all contracts do).
        "active_contract_count": active,
        "end_date_coverage_pct": round(100 * with_end / active, 1) if active else None,
        "note": (
            "Term end dates as registered in SCPRS. A contract can be extended or amended "
            "instead of rebid, and contracts with no end date on record don't appear."
        ),
        "items": items,
    }


def _coverage(con) -> tuple[str, str]:
    """The whole warehouse's start-date window (first, last)."""
    return con.execute("SELECT MIN(start_date), MAX(start_date) FROM gold_document").fetchone()


class HeadlineMismatchError(RuntimeError):
    """A page's headline total disagrees with its own breakdowns; nothing is exported."""


def check_headlines(
    dept_pages: dict[str, dict],
    sup_shards: dict[str, dict],
    overview: dict,
    insight_pages: dict[str, dict[str, dict]],
    coverage: dict,
) -> None:
    """Raise if any headline is off the sum of a breakdown shown with it by more than
    `warehouse.headline_limit` (1%, at most $1M).

    The warehouse DQ checks prove the marts agree; this proves the export read the right
    ones. Compared only where the breakdown is complete: a top-N list when it lists
    everything, and never the overview's category mix (itemized contracts only).
    `coverage` is the About page's table: everything registered, less what is not
    procurement or under review, must be the overview's headline."""
    everything = {
        "rows": [
            {"total_value": coverage["total_value"]},
            {"total_value": -(coverage["non_procurement_value"] or 0)},
            {"total_value": -(coverage["quarantined_value"] or 0)},
        ]
    }
    headline = overview["headline"]["total_value"]
    pages = [
        ("overview", headline, overview, ["spend_by_fiscal_year", "acquisition_mix", "size_mix"]),
        ("overview vs meta.json coverage", headline, everything, ["rows"]),
    ]
    for vector, by_key in insight_pages.items():
        for key, p in by_key.items():
            parts = [k for k in ("spend_by_fiscal_year", "acquisition_mix", "size_mix") if k in p]
            pages.append((f"{vector} {key}", p["total_value"], p, parts))
    for bu, p in dept_pages.items():
        if p["loaded"]:
            parts = ["spend_by_fiscal_year", "acquisition_mix"]
            if p["top_suppliers_total_count"] <= TOP_N:
                parts.append("top_suppliers")
            pages.append((f"department {bu}", p["total_value"], p, parts))
    for shard in sup_shards.values():
        for cid, p in shard.items():
            parts = ["spend_by_fiscal_year", "acquisition_types"]
            if p["departments_total_count"] <= TOP_N:
                parts.append("departments")
            pages.append((f"supplier {cid}", p["profile"]["total_value"], p, parts))
    bad = []
    for label, headline, page, parts in pages:
        off = []
        for part in parts:
            total = sum(r["total_value"] or 0 for r in page[part])
            if part == "spend_by_fiscal_year":
                total += page["undated"]["total_value"]
            gap = abs((headline or 0) - total)
            if gap > headline_limit(total):
                off.append((gap, f"{label}: headline {headline or 0:,.2f} vs {part} {total:,.2f}"))
        if off:  # one line per page: its widest gap
            bad.append(max(off))
    if bad:
        bad.sort(reverse=True)
        raise HeadlineMismatchError(
            f"{len(bad)} headline(s) off their breakdown by more than the limit; "
            "largest: " + "; ".join(text for _, text in bad[:5])
        )


def check_counts(
    dept_pages: dict[str, dict],
    sup_shards: dict[str, dict],
    overview: dict,
    insight_pages: dict[str, dict[str, dict]],
    coverage: dict,
    cube: dict,
) -> None:
    """Raise if a figure shown on two pages differs between them, or a page's contract count is
    off its own breakdown.

    `check_headlines` compares dollars within one page and allows for rounding. Counts have
    none, so here they match exactly, and values that come from the same contracts match
    to $1."""
    bad = []

    def same(label: str, a, b, tolerance: float = 0) -> None:
        a, b = a or 0, b or 0
        if abs(a - b) > tolerance:
            bad.append(f"{label}: {a:,} vs {b:,}")

    def counts(label: str, count: int, page: dict, parts: tuple[str, ...]) -> None:
        for part in parts:
            n = sum(r["document_count"] for r in page[part])
            if part == "spend_by_fiscal_year":
                n += page["undated"]["document_count"]
            same(f"{label}: contracts vs {part}", count, n)

    head = overview["headline"]
    counts(
        "overview",
        head["documents"],
        overview,
        ("spend_by_fiscal_year", "acquisition_mix", "size_mix"),
    )
    same("About vs overview: contracts", coverage["procurement_documents"], head["documents"])
    same(
        "About: contracts by inclusion",
        coverage["documents"],
        coverage["procurement_documents"]
        + coverage["non_procurement_documents"]
        + coverage["quarantined_documents"],
    )
    with_contracts = sum(
        p["profile"]["supplier_kind"] == "company" and p["profile"]["document_count"] > 0
        for shard in sup_shards.values()
        for p in shard.values()
    )
    same("overview: companies vs supplier pages", head["company_count"], with_contracts)

    for vector, by_key in insight_pages.items():
        for key, p in by_key.items():
            label = f"{vector} {key}"
            parts = ("spend_by_fiscal_year", "acquisition_mix", "size_mix")
            counts(label, p["document_count"], p, tuple(k for k in parts if k in p))
            same(
                f"{label}: suppliers",
                p["concentration"]["supplier_count"],
                p["top_suppliers_total_count"],
            )
    for shard in sup_shards.values():
        for cid, p in shard.items():
            counts(
                f"supplier {cid}",
                p["profile"]["document_count"],
                p,
                ("spend_by_fiscal_year", "acquisition_types"),
            )

    # Explore's default view (class X left out), by department and year and by size.
    dims, col = cube["dimensions"], cube["columns"]
    by_year, by_size = (defaultdict(lambda: [0, 0.0]) for _ in range(2))
    for fy, dept, size, fam, n, v in zip(
        *(col[k] for k in ("fiscal_year", "department", "size", "family", "count", "value")),
        strict=True,
    ):
        if dims["family"][fam]["award_class"] == "X":
            continue
        bu, year = dims["department"][dept]["business_unit"], dims["fiscal_year"][fy]["value"]
        for cell in (by_year[bu, year], by_size[dims["size"][size]["key"]]):
            cell[0] += n
            cell[1] += v
    for row in overview["size_mix"]:
        n, v = by_size[row["key"]]
        same(f"Explore size {row['key']}: contracts", n, row["document_count"])
        same(f"Explore size {row['key']}: value", v, row["total_value"], 1)

    for bu, p in dept_pages.items():
        if not p["loaded"]:
            continue
        label = f"department {bu}"
        counts(label, p["document_count"], p, ("spend_by_fiscal_year", "acquisition_mix"))
        same(f"{label}: suppliers", p["supplier_count"], p["top_suppliers_total_count"])
        by_type = defaultdict(float)
        for m in p["acquisition_mix"]:
            by_type[m["acquisition_type"]] += m["total_value"] or 0
        for m in p["market_concentration"]:
            acq = m["acquisition_type"]
            value = by_type.pop(acq, 0)
            same(f"{label}: {acq} concentration", m["market_value"], value, 1)
        for acq in by_type:
            bad.append(f"{label}: {acq} has no concentration row")
        years = [(y["fiscal_year"], y) for y in p["spend_by_fiscal_year"]]
        for year, row in (*years, (None, p["undated"])):
            n, v = by_year.pop((bu, year), (0, 0.0))
            same(f"Explore {bu} {year or 'undated'}: contracts", n, row["document_count"])
            same(f"Explore {bu} {year or 'undated'}: value", v, row["total_value"], 1)
    for (bu, year), (n, _v) in by_year.items():
        same(f"Explore {bu} {year}: contracts not on the department page", n, 0)
    if bad:
        raise HeadlineMismatchError(
            f"{len(bad)} figure(s) differ between pages: " + "; ".join(bad[:8])
        )


def _suppliers(con, flags: dict[str, dict], today: str) -> tuple[list[dict], dict[str, dict]]:
    """(index rows, {shard: {canonical_id: page payload}})."""
    cov_from, cov_to = _coverage(con)
    master = _rows(
        con,
        "SELECT canonical_id, canonical_name, parent_name, registration_count, "
        "procurement_count AS document_count, procurement_value AS total_value, "
        "procurement_department_count AS department_count, "
        "pct_noncompetitive_value, hq_city, hq_state, website FROM gold_supplier_master "
        "ORDER BY total_value DESC",
    )
    # Left out of the headline and every breakdown, so shown beside them (as on department
    # pages): class X is not procurement, class Q is a reviewed implausible value.
    set_aside = {
        (r["canonical_id"], r["award_class"]): r
        for r in _rows(
            con,
            "SELECT canonical_id, award_class, COUNT(*) AS document_count, "
            "SUM(grand_total) AS total_value FROM gold_document "
            "WHERE award_class IN ('X', 'Q') GROUP BY 1, 2",
        )
    }

    def aside(canonical_id: str, award_class: str) -> dict:
        r = set_aside.get((canonical_id, award_class))
        return {
            "document_count": r["document_count"] if r else 0,
            "total_value": _money(r["total_value"]) if r else 0.0,
        }

    undated = _undated(con, "canonical_id")
    by_fy, depts, acq, recent = (defaultdict(list) for _ in range(4))
    for r in _rows(
        con,
        "SELECT canonical_id, fiscal_year, COUNT(*) AS document_count, "
        "SUM(grand_total) AS total_value FROM gold_procurement WHERE fiscal_year IS NOT NULL "
        "GROUP BY 1, 2 ORDER BY 2",
    ):
        by_fy[r.pop("canonical_id")].append(
            {
                **r,
                "total_value": _money(r["total_value"]),
                # Against the warehouse window (a supplier has no window of its
                # own): flags the in-progress and not-yet-started years.
                "partial": _fy_partial(r["fiscal_year"], cov_from, cov_to, today),
            }
        )
    for r in _rows(
        con,
        "SELECT canonical_id, business_unit, MAX(department_name) AS department_name, "
        "COUNT(*) AS document_count, SUM(grand_total) AS total_value FROM gold_procurement "
        "GROUP BY 1, 2 ORDER BY total_value DESC",
    ):
        depts[r.pop("canonical_id")].append({**r, "total_value": _money(r["total_value"])})
    for r in _rows(
        con,
        "SELECT canonical_id, acquisition_type, COUNT(*) AS document_count, "
        "SUM(grand_total) AS total_value FROM gold_procurement GROUP BY 1, 2 "
        "ORDER BY total_value DESC",
    ):
        acq[r.pop("canonical_id")].append({**r, "total_value": _money(r["total_value"])})
    for r in _rows(
        con,
        "SELECT canonical_id, business_unit, department_name, purchase_document, "  # noqa: S608 — optional columns are fixed names
        f"{_optional_column(con, 'first_item_title')} AS title, start_date, "
        f"{_optional_column(con, 'end_date')} AS end_date, grand_total, "
        "acquisition_type, status FROM ("
        "  SELECT *, ROW_NUMBER() OVER (PARTITION BY canonical_id "
        "    ORDER BY start_date DESC, purchase_document) AS rn FROM gold_procurement"
        ") WHERE rn <= ?",
        (RECENT_CONTRACTS,),
    ):
        recent[r.pop("canonical_id")].append({**r, "grand_total": _money(r["grand_total"])})
    certs = {
        r["canonical_id"]: r
        for r in _rows(
            con,
            "SELECT canonical_id, cert_small_business, cert_micro_business, cert_dvbe, "
            "latest_cert_end, certification_types FROM gold_supplier_certification "
            "WHERE cert_record_count > 0",
        )
    }
    cmas = {
        r["canonical_id"]: r
        for r in _rows(
            con,
            "SELECT canonical_id, cmas_agreement_count, cmas_small_business, cmas_dvbe, "
            "latest_term_end FROM gold_supplier_cmas WHERE cmas_agreement_count > 0",
        )
    }
    agreements = defaultdict(list)
    # Contact name/email/website columns are deliberately not selected (public slice).
    for r in _rows(
        con,
        "SELECT matched_canonical_id AS canonical_id, agreement_number, term_start_date, "
        "term_end_date, product_service_codes FROM gold_cmas_agreement "
        "WHERE matched_canonical_id IS NOT NULL ORDER BY term_end_date DESC",
    ):
        agreements[r.pop("canonical_id")].append(r)

    index, shards = [], defaultdict(dict)
    for m in master:
        cid = m["canonical_id"]
        index.append(
            {
                "canonical_id": cid,
                "canonical_name": m["canonical_name"],
                "supplier_kind": _supplier_kind(cid, m["canonical_name"]),
                "document_count": m["document_count"],
                "total_value": _money(m["total_value"]),
                "department_count": m["department_count"],
                **flags[cid],
            }
        )
        c, k = certs.get(cid), cmas.get(cid)
        shards[_shard(cid)][cid] = {
            "profile": {
                **m,
                "supplier_kind": _supplier_kind(cid, m["canonical_name"]),
                "total_value": _money(m["total_value"]),
            },
            "non_procurement": aside(cid, "X"),
            "quarantined": aside(cid, "Q"),
            "spend_by_fiscal_year": by_fy[cid],
            "undated": undated.get(cid, _none_undated()),
            "departments": depts[cid][:TOP_N],
            "departments_total_count": len(depts[cid]),
            "acquisition_types": acq[cid],
            "certification": {
                "found": True,
                "small_business": bool(c["cert_small_business"]),
                "micro_business": bool(c["cert_micro_business"]),
                "dvbe": bool(c["cert_dvbe"]),
                "latest_cert_end": c["latest_cert_end"],
                "certification_types": c["certification_types"],
            }
            if c
            else {"found": False},
            "cmas": {
                "found": True,
                "agreement_count": k["cmas_agreement_count"],
                "small_business": bool(k["cmas_small_business"]),
                "dvbe": bool(k["cmas_dvbe"]),
                "latest_term_end": k["latest_term_end"],
                "agreements": agreements[cid],
            }
            if k
            else {"found": False},
            "recent_contracts": recent[cid],
        }
    return index, shards


# --------------------------------------------------------------------------- insights
# Three "vectors" a vendor browses by, beside department and supplier. Acquisition
# type and contract size cover every contract; product category comes from
# line-item UNSPSC codes, so it covers only itemized contracts (basis
# "line_items") and the UI must say so.

# (key, label, lower bound inclusive, upper bound exclusive). grand_total <= 0
# (credits, adjustments) gets its own bucket so it doesn't read as a small buy; so does a
# contract with no value recorded, which adds $0 to every total.
SIZE_BUCKETS = (
    ("adjustment", "$0 or adjustment", None, 0.0),
    ("under-10k", "Under $10K", 0.0, 10_000.0),  # exclusive of 0 (see _size_bucket)
    ("10k-100k", "$10K–$100K", 10_000.0, 100_000.0),
    ("100k-250k", "$100K–$250K", 100_000.0, 250_000.0),
    ("250k-500k", "$250K–$500K", 250_000.0, 500_000.0),
    ("500k-1m", "$500K–$1M", 500_000.0, 1_000_000.0),
    ("1m-5m", "$1M–$5M", 1_000_000.0, 5_000_000.0),
    ("5m-10m", "$5M–$10M", 5_000_000.0, 10_000_000.0),
    ("10m-plus", "$10M+", 10_000_000.0, None),
)

# Base acquisition types. Silver splits the combined "Type_SubType" string
# (the drill-down's glued "NON-IT Services_Expert Witnesses" too, since the
# 2026-10 fix, gated by the acquisition_type_split DQ check); rolling up on the
# part before "_" stays as a guard so the vector can never splinter again.
ACQUISITION_LABELS = {
    "NON-IT Goods": "Non-IT goods",
    "NON-IT Services": "Non-IT services",
    "IT Goods": "IT goods",
    "IT Services": "IT services",
    "Telecom": "Telecom",
    # Not "funding record": Caltrans records whole construction contracts this way
    # (Granite, Security Paving and Skanska lead it), so the label says only what
    # SCPRS says (Contract Lens glossary, 2026-11-15).
    "Encumbrance Only": "Recorded as Encumbrance Only",
    "Unknown": "Unknown",
}

REFERENCES = Path(__file__).resolve().parent.parent / "references"
ALIASES_CSV = REFERENCES / "department_aliases.csv"
CATEGORIES_CSV = REFERENCES / "product_categories.csv"
OTHER_CATEGORY = ("other", "Other / unclassified")


# CMAS "Business Enterprise Type" -> (small_business, dvbe). "NA" = neither.
_CMAS_ENTERPRISE = {"SB": (True, False), "DVBE": (False, True), "DVBE and SB": (True, True)}


def _cmas_category(code: str) -> str:
    """A product/service code's family — the text before its first hyphen
    ("IT CONSULT-SYSTEM MGMT" -> "IT CONSULT"); a code without one is its own."""
    return code.split("-", 1)[0].strip()


def _cmas_brand(code: str) -> str | None:
    """ "BRAND-CISCO" -> "CISCO": an authorized-brand code, not a product family
    (700 brands, the single largest "family" if left in the categories)."""
    head, _, tail = code.partition("-")
    return tail.strip() or None if head.strip() == "BRAND" else None


def _cmas(con, today: str) -> dict | None:
    """cmas/agreements.json: every CMAS agreement (not just the ones matched to a
    SCPRS supplier — 70% aren't) plus filter facets, for a searchable tab the
    front end filters client-side. None when the build had no CMAS side input.
    Contact name/email and company website are deliberately not selected
    (public slice, same rule as the supplier shards)."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name = 'gold_cmas_agreement'").fetchone():
        return None
    items = []
    facets = {
        k: defaultdict(int) for k in ("status", "enterprise_type", "state", "category", "brand")
    }
    for r in _rows(
        con,
        "SELECT agreement_number, supplier_name, base_schedule_number, base_schedule_holder, "
        "business_enterprise_type, term_start_date, term_end_date, product_service_codes, "
        "city, state_or_country, matched_canonical_id, matched_canonical_name "
        "FROM gold_cmas_agreement ORDER BY supplier_name, agreement_number",
    ):
        enterprise = (r["business_enterprise_type"] or "").strip()
        sb, dvbe = _CMAS_ENTERPRISE.get(enterprise, (False, False))
        codes = [c.strip() for c in (r["product_service_codes"] or "").split(",") if c.strip()]
        brands = sorted({b for c in codes if (b := _cmas_brand(c))})
        categories = sorted({_cmas_category(c) for c in codes if not _cmas_brand(c)})
        end = r["term_end_date"]
        status = "active" if end and end >= today else "expired"
        cid = r["matched_canonical_id"]
        items.append(
            {
                "agreement_number": r["agreement_number"],
                "supplier_name": r["supplier_name"],
                "base_schedule_number": r["base_schedule_number"],
                "base_schedule_holder": r["base_schedule_holder"],
                "enterprise_type": enterprise if enterprise in _CMAS_ENTERPRISE else None,
                "small_business": sb,
                "dvbe": dvbe,
                "term_start_date": r["term_start_date"],
                "term_end_date": end,
                "status": status,
                "city": r["city"] or None,
                "state": r["state_or_country"] or None,
                "product_service_codes": codes,
                "categories": categories,
                "brands": brands,
                # Link to the supplier page (suppliers/shard-{NN}.json) when the
                # agreement holder also has SCPRS contracts.
                "supplier": {
                    "canonical_id": cid,
                    "canonical_name": r["matched_canonical_name"],
                    "shard": _shard(cid),
                }
                if cid
                else None,
            }
        )
        facets["status"][status] += 1
        facets["enterprise_type"][items[-1]["enterprise_type"] or "None"] += 1
        if items[-1]["state"]:
            facets["state"][items[-1]["state"]] += 1
        for c in categories:
            facets["category"][c] += 1
        for b in brands:
            facets["brand"][b] += 1
    return {
        "total_count": len(items),
        "active_count": facets["status"]["active"],
        "matched_to_supplier_count": sum(1 for i in items if i["supplier"]),
        # Facet values with counts, most common first, for the filter controls.
        "facets": {
            k: [{"value": v, "count": n} for v, n in sorted(f.items(), key=lambda x: (-x[1], x[0]))]
            for k, f in facets.items()
        },
        "items": items,
    }


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _size_bucket(v) -> str | None:
    if v is None or v <= 0:
        return SIZE_BUCKETS[0][0]  # $0 contracts and credits, not "small buys"
    for key, _label, lo, hi in SIZE_BUCKETS:
        if (lo is None or v >= lo) and (hi is None or v < hi):
            return key
    return None


def _base_acquisition(t) -> str:
    return (t or "Unknown").split("_", 1)[0].strip() or "Unknown"


def load_aliases(path: Path = ALIASES_CSV) -> dict[str, list[str]]:
    """{business_unit: [alias, ...]} from the curated CSV (missing file = none)."""
    out: dict[str, list[str]] = defaultdict(list)
    if Path(path).exists():
        with open(path, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                out[r["business_unit"].strip()].append(r["alias"].strip())
    return out


def load_categories(path: Path = CATEGORIES_CSV) -> list[dict]:
    """Curated UNSPSC-prefix → plain-language category rows, file order."""
    with open(path, encoding="utf-8", newline="") as f:
        return [
            {
                "key": r["key"],
                "label": r["label"],
                "prefixes": r["unspsc_prefixes"].split(),
                "keywords": [k.strip() for k in r["keywords"].split(";") if k.strip()],
            }
            for r in csv.DictReader(f)
        ]


AWARD_METHODS_CSV = REFERENCES / "award_methods.csv"
# The legacy competitive_flag field on department pages, now derived from the governed class
# so it agrees with competitive_share_pct (Fair and Reasonable is non-competitive, SCM 012).
AWARD_CLASS_FLAG = {
    "C": "Competitive",
    "L": "Leveraged",
    "N": "Non-Competitive",
    "X": "Not procurement",
    "Q": "Value quarantined",
    "U": "Other",
}
BUDGET_NOTES_CSV = REFERENCES / "budget_notes.csv"
CONTRACT_FLAGS_CSV = REFERENCES / "contract_flags.csv"
EXPLORE_LIST_MIN = 100_000.0  # contracts listed per department; smaller ones are counted only
# Award classes from the State Contracting Manual code lists (SCM 14-01 competitive, 15-01
# non-competitive, 16-01 leveraged). X is not procurement and is excluded from Explore's totals
# by default; U is an unrecorded method. Q (a reviewed override only) is a contract whose
# registered value is implausible: it is left out of Explore entirely and reported as
# quarantined_value, so no total carries it until SCPRS is corrected.
AWARD_CLASSES = {
    "C": "Competitive",
    "L": "Leveraged agreement",
    "N": "Non-competitive",
    "X": "Not procurement",
    "Q": "Value quarantined",
    "U": "Unknown",
}


def load_budget_notes(path: Path = BUDGET_NOTES_CSV) -> list[dict]:
    """Named budget items a contract title can be matched to (references/budget_notes.csv,
    read by hand from the department's enacted budget page)."""
    with path.open(newline="", encoding="utf-8") as fh:
        return [
            {
                **r,
                "amount": int(r["amount"]),
                "page": int(r["page"]),
                "phrases": r["phrases"].split("|"),
            }
            for r in csv.DictReader(fh)
        ]


def load_award_methods(path: Path = AWARD_METHODS_CSV) -> dict[str, dict]:
    """Raw SCPRS acquisition_method -> {scm_code, family, award_class} (governed reference)."""
    with open(path, encoding="utf-8", newline="") as f:
        return {r["acquisition_method"]: r for r in csv.DictReader(f)}


def explore_flags(con, path: Path = CONTRACT_FLAGS_CSV) -> dict[tuple[str, str], dict]:
    """Every class override the warehouse applied (reviewed contracts and pattern rules), from
    the serve DB's gold_document, with the reviewed note where one exists."""
    notes = load_contract_flags(path)
    return {
        (bu, doc): {
            "award_class": cls,
            "flag": flag,
            "note": notes.get((bu, doc), {}).get("note", ""),
        }
        for bu, doc, cls, flag in con.execute(
            "SELECT business_unit, purchase_document, award_class, contract_flag "
            "FROM gold_document WHERE contract_flag IS NOT NULL"
        )
    }


def load_contract_flags(path: Path = CONTRACT_FLAGS_CSV) -> dict[tuple[str, str], dict]:
    """Reviewed outliers: (business_unit, purchase_document) -> class override + note."""
    with open(path, encoding="utf-8", newline="") as f:
        return {(r["business_unit"], r["purchase_document"]): r for r in csv.DictReader(f)}


def payments_coverage(value_by_bu: dict[str, float], deferred: dict[str, dict]) -> dict:
    """Which loaded departments' payments Open FI$Cal can check. Deferred FI$Cal agencies
    (references/fiscal_deferred.csv) publish no vendor-level payments until they onboard."""
    total = sum(value_by_bu.values())
    out = sorted(bu for bu in value_by_bu if bu in deferred)
    checkable = [bu for bu in value_by_bu if bu not in deferred]
    share = sum(value_by_bu[bu] for bu in checkable) / total if total else None
    return {
        "departments_checkable": len(checkable),
        "departments_loaded": len(value_by_bu),
        "value_share_checkable": share,
        "not_on_fiscal": [
            {
                "business_unit": bu,
                "department_name": deferred[bu]["department_name"],
                "expected_completion": deferred[bu]["expected_completion"],
            }
            for bu in out
        ],
    }


def history_note(first_fy_by_department: dict[str, int]) -> str:
    """Where contract history starts: the usual first fiscal year, then the departments that
    start in another one."""
    if not first_fy_by_department:
        return "no contracts with a start date"

    def label(fy: int) -> str:
        return f"FY{fy - 1}-{str(fy)[2:]}"

    usual = Counter(first_fy_by_department.values()).most_common(1)[0][0]
    others = defaultdict(list)
    for name, fy in first_fy_by_department.items():
        if fy != usual:
            others[fy].append(name)
    note = f"contracts from {label(usual)}"
    if others:
        parts = (f"{', '.join(sorted(others[fy]))} from {label(fy)}" for fy in sorted(others))
        note += f" ({'; '.join(parts)})"
    return note


def _explore(con, dept_index: list[dict], methods: dict, flags: dict) -> tuple[dict, dict, dict]:
    """explore/cube.json + explore/contracts/{bu}.json for the Explore page (beta).

    The cube is columnar: one row per (fiscal year, department, acquisition type, size band,
    award family) with contract count and value, so the page cross-filters in the browser
    without loading 1.7M contracts. The family's class rides in `families`, and the page
    excludes class X (not procurement) from totals by default. Contracts of EXPLORE_LIST_MIN
    or more are listed per department, loaded only when that department is in view.
    Every loaded year is in it, as on the other pages; contracts with no start date sit under
    a last fiscal year whose ``value`` is null.
    Returns (cube, contracts by business unit, coverage figures)."""
    title = _optional_column(con, "first_item_title")
    end_column = _optional_column(con, "end_date")
    families: list[dict] = []
    fam_idx: dict[str, int] = {}

    def family(name: str, cls: str) -> int:
        if name not in fam_idx:
            fam_idx[name] = len(families)
            families.append({"label": name, "award_class": cls})
        return fam_idx[name]

    for m in methods.values():  # file order = display order
        family(m["family"], m["award_class"])
    bus = [d["business_unit"] for d in dept_index if d["loaded"]]
    dept_name = {d["business_unit"]: d["department_name"] for d in dept_index}
    bu_idx = {bu: i for i, bu in enumerate(bus)}
    acq_keys = list(ACQUISITION_LABELS)
    size_keys = [k for k, *_ in SIZE_BUCKETS]
    seen_years: set[int | None] = set()
    cells: dict[tuple, list] = {}
    contracts: dict[str, list] = defaultdict(list)
    unmapped = 0
    excluded_value = 0.0
    quarantined_value = 0.0
    sql = (
        "SELECT business_unit, purchase_document, canonical_id, canonical_name, acquisition_type, "  # noqa: S608
        f"acquisition_method, fiscal_year, start_date, grand_total, status, line_count, {title}, "
        f"{end_column} FROM gold_document"
    )
    for bu, doc, cid, cname, acq, meth, fy, start, total, status, lines, ttl, end in con.execute(
        sql
    ):
        if bu not in bu_idx:
            continue
        m = methods.get(meth)
        if m is None:
            unmapped += bool(meth)  # none recorded is not a method we failed to map
            m = {"family": "Unknown", "award_class": "U", "scm_code": ""}
        cls = m["award_class"]
        flag = flags.get((bu, doc))
        fam = family(m["family"], cls)
        if flag:  # a reviewed outlier's class override (e.g. a payment agent -> X)
            cls = flag["award_class"]
            fam = family(f"{m['family']} (reclassified: {flag['flag']})", cls)
        if cls == "Q":  # implausible registered value: in no Explore total
            quarantined_value += max(total or 0, 0)
            continue
        if cls == "X":
            excluded_value += max(total or 0, 0)
        seen_years.add(fy)
        a = _base_acquisition(acq)
        key = (
            fy,
            bu_idx[bu],
            acq_keys.index(a) if a in acq_keys else acq_keys.index("Unknown"),
            size_keys.index(_size_bucket(total)),
            fam,
        )
        cell = cells.setdefault(key, [0, 0.0])
        cell[0] += 1
        cell[1] += total or 0
        if (total or 0) >= EXPLORE_LIST_MIN:
            contracts[bu].append(
                {
                    "purchase_document": doc,
                    "title": ttl,
                    "canonical_id": cid,
                    "canonical_name": cname,
                    "shard": _shard(cid) if cid else None,
                    "value": _money(total),
                    "start_date": start,
                    # Left out when the serve DB has no end dates, so null means none listed.
                    **({} if end_column == "NULL" else {"end_date": end}),
                    "fiscal_year": fy,
                    "acquisition_type": a,
                    "award_method": meth,
                    "scm_code": m.get("scm_code") or None,
                    "family": fam,
                    "status": status,
                    "line_count": lines or 0,
                    "flag": {"flag": flag["flag"], "note": flag["note"]} if flag else None,
                }
            )
    years = sorted(seen_years, key=lambda y: (y is None, y))
    year_idx = {y: i for i, y in enumerate(years)}
    rows = sorted(((year_idx[k[0]], *k[1:]), c) for k, c in cells.items())
    cube = {
        "dimensions": {
            "fiscal_year": [
                {"value": y, "label": f"FY{y - 1}-{str(y)[2:]}" if y else "No start date"}
                for y in years
            ],
            "department": [{"business_unit": bu, "department_name": dept_name[bu]} for bu in bus],
            "acquisition_type": [{"key": k, "label": ACQUISITION_LABELS[k]} for k in acq_keys],
            "size": [{"key": k, "label": label} for k, label, *_ in SIZE_BUCKETS],
            "family": families,
        },
        "award_classes": AWARD_CLASSES,
        # Columnar: index i of each array is one cube row; value in dollars.
        "columns": {
            "fiscal_year": [k[0] for k, _ in rows],
            "department": [k[1] for k, _ in rows],
            "acquisition_type": [k[2] for k, _ in rows],
            "size": [k[3] for k, _ in rows],
            "family": [k[4] for k, _ in rows],
            "count": [c[0] for _, c in rows],
            "value": [round(c[1], 2) for _, c in rows],
        },
        "contracts_listed_from": EXPLORE_LIST_MIN,
        "beta": True,
    }
    for bu in contracts:
        contracts[bu].sort(key=lambda r: -(r["value"] or 0))
    return (
        cube,
        dict(contracts),
        {
            "non_procurement_value": _money(excluded_value),
            "quarantined_value": _money(quarantined_value),
            "unmapped_award_methods": unmapped,
        },
    )


def _category_matcher(categories: list[dict]):
    """unspsc -> category key; the LONGEST matching prefix wins (8111 beats 81)."""
    prefixes = sorted(
        ((p, c["key"]) for c in categories for p in c["prefixes"]), key=lambda t: -len(t[0])
    )

    def match(unspsc) -> str:
        code = str(unspsc or "")
        return next((key for p, key in prefixes if code.startswith(p)), OTHER_CATEGORY[0])

    return match


# The slice sources: one temp table per vector with the same columns, so one
# aggregation routine serves all three. Each SELECT is an internal constant.
_DOC_SLICE = (
    "SELECT {key} AS k, business_unit, purchase_document, canonical_id, canonical_name, "
    "fiscal_year, grand_total AS v, {cross} AS x, NULL AS x_desc FROM gold_procurement"
)
_LINE_SLICE = (
    "SELECT app_category(l.unspsc) AS k, l.business_unit, l.purchase_document, "
    "d.canonical_id, d.canonical_name, l.fiscal_year, l.line_amount AS v, "
    "l.unspsc AS x, l.category AS x_desc FROM gold_line_item l "
    "JOIN gold_procurement d ON d.business_unit = l.business_unit "
    "AND d.purchase_document = l.purchase_document"
)
_VECTORS = (
    (
        "acquisition",
        _DOC_SLICE.format(key="app_acq(acquisition_type)", cross="app_size(grand_total)"),
    ),
    ("size", _DOC_SLICE.format(key="app_size(grand_total)", cross="app_acq(acquisition_type)")),
    ("category", _LINE_SLICE),
)


_DOCS = "COUNT(DISTINCT business_unit || '|' || purchase_document) AS document_count"
_Q_HEAD = (
    "SELECT k, {docs}, COUNT(*) AS row_count, SUM(v) AS total_value "
    "FROM temp.{t} WHERE k IS NOT NULL GROUP BY k"
)
_Q_BY_FY = (
    "SELECT k, fiscal_year, {docs}, SUM(v) AS total_value, "
    "COUNT(DISTINCT business_unit) AS department_count FROM temp.{t} "
    "WHERE k IS NOT NULL AND fiscal_year IS NOT NULL GROUP BY 1, 2 ORDER BY 2"
)
_Q_UNDATED = (
    "SELECT k, {docs}, SUM(v) AS v FROM temp.{t} "
    "WHERE k IS NOT NULL AND fiscal_year IS NULL GROUP BY 1"
)
_Q_SUPPLIER_FY = (
    "SELECT k, canonical_id, fiscal_year, SUM(v) AS total_value FROM temp.{t} "
    "WHERE k IS NOT NULL AND fiscal_year IS NOT NULL GROUP BY 1, 2, 3 ORDER BY 3"
)
_Q_DEPTS = (
    "SELECT k, business_unit, {docs}, SUM(v) AS total_value FROM temp.{t} "
    "WHERE k IS NOT NULL GROUP BY 1, 2 ORDER BY total_value DESC"
)
_Q_SUPPLIERS = (
    "SELECT k, canonical_id, MAX(canonical_name) AS canonical_name, {docs}, "
    "SUM(v) AS total_value FROM temp.{t} WHERE k IS NOT NULL "
    "GROUP BY 1, 2 ORDER BY total_value DESC"
)
_Q_CROSS = (
    "SELECT k, x, MAX(x_desc) AS x_desc, {docs}, COUNT(*) AS row_count, "
    "SUM(v) AS total_value FROM temp.{t} WHERE k IS NOT NULL AND x IS NOT NULL "
    "GROUP BY 1, 2 ORDER BY total_value DESC"
)


def _slices(
    con,
    table: str,
    flags: dict[str, dict],
    dept_names: dict[str, str],
    cov: tuple[str, str],
    today: str,
) -> dict:
    """{key: page payload} for one vector's temp table (internal constant name).

    Fiscal-year rows carry ``partial`` (against the warehouse window, as on the
    overview) and ``department_count`` (departments reporting that year), so a
    trend chart can't read a year in progress or a coverage jump as a market
    change. Each top supplier carries ``by_fiscal_year`` -- its value and share of
    the page's total per year -- so the UI can show who is gaining or losing."""

    # {t} = the vector's temp table (internal constant); DOCS counts distinct contracts.
    def q(sql: str) -> list[dict]:
        return _rows(con, sql.replace("{docs}", _DOCS).format(t=table))

    head = {r["k"]: r for r in q(_Q_HEAD)}
    grand = sum(h["total_value"] or 0 for h in head.values())
    by_fy, depts, sups, cross = (defaultdict(list) for _ in range(4))
    for r in q(_Q_BY_FY):
        by_fy[r.pop("k")].append(
            {
                **r,
                "total_value": _money(r["total_value"]),
                "partial": _fy_partial(r["fiscal_year"], *cov, today),
            }
        )
    undated = {
        r["k"]: {"document_count": r["document_count"], "total_value": _money(r["v"]) or 0.0}
        for r in q(_Q_UNDATED)
    }
    for r in q(_Q_DEPTS):
        depts[r.pop("k")].append(r)
    for r in q(_Q_SUPPLIERS):
        sups[r.pop("k")].append(r)
    fy_totals = {
        (k, row["fiscal_year"]): row["total_value"] or 0
        for k, rows in by_fy.items()
        for row in rows
    }
    # Streamed and filtered to the listed suppliers: the query yields every
    # supplier-year (up to ~3M rows: 237K page-suppliers x 13 years, 2026-11), but
    # only TOP_N per page ship.
    listed = {(k, s["canonical_id"]) for k, rows in sups.items() for s in rows[:TOP_N]}
    sup_fy: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for k, cid, fy, v in con.execute(_Q_SUPPLIER_FY.format(t=table)):
        if (k, cid) not in listed:
            continue
        v = v or 0
        total_fy = fy_totals.get((k, fy)) or 0
        sup_fy[(k, cid)].append(
            {
                "fiscal_year": fy,
                "total_value": _money(v),
                # No share of a net-credit or $0 year: a positive value over a
                # negative total would read as a negative share.
                "share_pct": round(100 * v / total_fy, 2) if total_fy > 0 else None,
            }
        )
    for r in q(_Q_CROSS):
        cross[r.pop("k")].append(r)

    pages = {}
    for k, h in head.items():
        total = h["total_value"] or 0
        hhi, top = _hhi([s["total_value"] for s in sups[k]])
        pages[k] = {
            "key": k,
            "document_count": h["document_count"],
            "line_count": h["row_count"],
            "total_value": _money(total),
            "share_of_total_pct": round(100 * total / grand, 1) if grand else None,
            "spend_by_fiscal_year": by_fy[k],
            "undated": undated.get(k, _none_undated()),
            "top_departments": [
                {
                    "business_unit": d["business_unit"],
                    "department_name": dept_names.get(d["business_unit"], d["business_unit"]),
                    "document_count": d["document_count"],
                    "total_value": _money(d["total_value"]),
                    "share_pct": round(100 * (d["total_value"] or 0) / total, 2) if total else None,
                }
                for d in depts[k][:TOP_N]
            ],
            "top_departments_total_count": len(depts[k]),
            "top_suppliers": [
                {
                    "canonical_id": s["canonical_id"],
                    "canonical_name": s["canonical_name"],
                    "supplier_kind": _supplier_kind(s["canonical_id"], s["canonical_name"]),
                    "document_count": s["document_count"],
                    "total_value": _money(s["total_value"]),
                    "share_pct": round(100 * (s["total_value"] or 0) / total, 2) if total else None,
                    **flags[s["canonical_id"]],
                    "by_fiscal_year": sup_fy[(k, s["canonical_id"])],
                }
                for s in sups[k][:TOP_N]
            ],
            "top_suppliers_total_count": len(sups[k]),
            "concentration": {"supplier_count": len(sups[k]), "hhi": hhi, "top_supplier_pct": top},
            "_cross": cross[k],
        }
    return pages


def _insights(con, flags, dept_index, sup_index, opps, today, categories):
    """(overview payload, {vector: {key: page}}, search items) — all precomputed."""
    match = _category_matcher(categories)
    con.create_function("app_size", 1, _size_bucket, deterministic=True)
    con.create_function("app_acq", 1, _base_acquisition, deterministic=True)
    con.create_function("app_category", 1, match, deterministic=True)
    dept_names = {d["business_unit"]: d["department_name"] for d in dept_index}
    cov = _coverage(con)
    size_labels = {k: label for k, label, _lo, _hi in SIZE_BUCKETS}
    cat_meta = {c["key"]: c for c in categories}
    cat_meta[OTHER_CATEGORY[0]] = {"label": OTHER_CATEGORY[1], "keywords": []}

    vectors = {}
    for vector, select in _VECTORS:
        table = f"app_{vector}"
        con.execute(f"DROP TABLE IF EXISTS temp.{table}")  # noqa: S608 — internal name
        con.execute(f"CREATE TEMP TABLE {table} AS {select}")  # noqa: S608 — internal constants
        vectors[vector] = _slices(con, table, flags, dept_names, cov, today)

    def mix(pages, labels, order=None):
        keys = order or sorted(pages, key=lambda k: -(pages[k]["total_value"] or 0))
        return [
            {
                "key": k,
                "label": labels(k),
                "document_count": pages[k]["document_count"],
                "total_value": pages[k]["total_value"],
                "share_pct": pages[k]["share_of_total_pct"],
            }
            for k in keys
            if k in pages
        ]

    acq_label = lambda k: ACQUISITION_LABELS.get(k, k)  # noqa: E731
    size_order = [k for k, *_ in SIZE_BUCKETS]
    out: dict[str, dict] = {}
    for vector, pages in vectors.items():
        out[vector] = {}
        for k, page in pages.items():
            cross = page.pop("_cross")
            if vector == "acquisition":
                slug, label = _slug(k), acq_label(k)
                page.update(kind="acquisition", key=slug, label=label, acquisition_type=k,
                            basis="contracts")  # fmt: skip
                by_size = {c["x"]: c for c in cross}
                page["size_mix"] = [
                    {"key": s, "label": size_labels[s],
                     "document_count": by_size[s]["document_count"],
                     "total_value": _money(by_size[s]["total_value"])}
                    for s in size_order if s in by_size
                ]  # fmt: skip
            elif vector == "size":
                slug, label = k, size_labels[k]
                page.update(kind="size", label=label, basis="contracts")
                page["acquisition_mix"] = [
                    {"key": _slug(c["x"]), "label": acq_label(c["x"]),
                     "document_count": c["document_count"], "total_value": _money(c["total_value"])}
                    for c in cross
                ]  # fmt: skip
            else:
                slug, label = k, cat_meta[k]["label"]
                page.update(kind="category", label=label, basis="line_items",
                            keywords=cat_meta[k]["keywords"])  # fmt: skip
                page["top_commodities"] = [
                    {"unspsc": c["x"], "description": c["x_desc"], "line_count": c["row_count"],
                     "total_value": _money(c["total_value"])}
                    for c in cross[:TOP_N]
                ]  # fmt: skip
                page["top_commodities_total_count"] = len(cross)
            if vector != "category":
                page.pop("line_count")
            out[vector][slug] = page

    fy = _rows(
        con,
        "SELECT fiscal_year, COUNT(*) AS document_count, SUM(grand_total) AS total_value, "
        "COUNT(DISTINCT business_unit) AS department_count FROM gold_procurement "
        "WHERE fiscal_year IS NOT NULL GROUP BY 1 ORDER BY 1",
    )
    week = (date.fromisoformat(today) + timedelta(days=7)).isoformat()
    # With a procurement contract: a company whose only registrations are set aside (class X
    # or Q) keeps its supplier page but is not counted.
    companies = [
        s for s in sup_index if s["supplier_kind"] == "company" and s["document_count"] > 0
    ]
    undated = _undated(con, "NULL").get(None, _none_undated())
    overview = {
        "headline": {
            "documents": sum(d["document_count"] or 0 for d in dept_index),
            "total_value": _money(sum(d["total_value"] or 0 for d in dept_index)),
            "departments_loaded": sum(d["loaded"] for d in dept_index),
            "departments_total": len(dept_index),
            "company_count": len(companies),
            "open_opportunities": len(opps),
            "closing_within_7_days": sum(o["bid_close_date"] <= week for o in opps),
            "open_sb_only": sum(o["sb_only"] for o in opps),
            "open_dvbe_only": sum(o["dvbe_only"] for o in opps),
            "open_sb_or_dvbe": sum(o["sb_or_dvbe"] for o in opps),
        },
        # department_count: how many departments report in that year — coverage
        # varies by year, so a dip can be fewer departments, not less buying.
        # partial: the year isn't fully inside the data window -- the current
        # year is in progress and later ones carry only contracts entered ahead
        # of their start date (FY2027 at $53.2B four months in, 2026-10).
        "spend_by_fiscal_year": [
            {
                **r,
                "total_value": _money(r["total_value"]),
                "partial": _fy_partial(r["fiscal_year"], *cov, today),
            }
            for r in fy
        ],
        "undated": undated,
        "top_departments": [
            {k: d[k] for k in ("business_unit", "department_name", "document_count", "total_value")}
            for d in dept_index[:10]
            if d["loaded"]
        ],
        "top_companies": [
            {
                k: s[k]
                for k in (
                    "canonical_id",
                    "canonical_name",
                    "document_count",
                    "total_value",
                    "department_count",
                    "sb_certified",
                    "dvbe_certified",
                )
            }
            for s in companies[:10]
        ],  # fmt: skip
        "acquisition_mix": mix(out["acquisition"], lambda k: out["acquisition"][k]["label"]),
        "size_mix": mix(out["size"], lambda k: size_labels[k], size_order),
        "category_mix": mix(out["category"], lambda k: out["category"][k]["label"]),
        "category_basis": "line_items",
        "closing_soon": opps[:10],
    }

    aliases = {d["business_unit"]: d.get("aliases", []) for d in dept_index}
    search = [
        {"type": "department", "key": d["business_unit"], "label": d["department_name"],
         "terms": [d["business_unit"], *aliases[d["business_unit"]]],
         "total_value": d["total_value"], "loaded": d["loaded"]}
        for d in dept_index
    ]  # fmt: skip
    for vector, pages in out.items():
        for slug, p in pages.items():
            terms = [p.get("acquisition_type", "")] if vector == "acquisition" else []
            search.append(
                {"type": vector, "key": slug, "label": p["label"],
                 "terms": [t for t in (*terms, *p.get("keywords", [])) if t],
                 "total_value": p["total_value"], "loaded": True}
            )  # fmt: skip
    return overview, out, search


def export_app(
    serve_path: Path = SERVE_DB,
    app_dir: Path = APP_DIR,
    wh_path: Path = WAREHOUSE_DB,
    eprocure_path: Path = EPROCURE_DB,
    cmas_path: Path = CMAS_DB,
    today: str | None = None,
    log=print,
) -> dict[str, int]:
    """Write the app's JSON files from the serve DB; returns {file kind: count}.

    ``app_dir`` is replaced wholesale so a department or supplier that drops out
    of the warehouse can't leave a stale page behind."""
    serve_path, app_dir = Path(serve_path), Path(app_dir)
    if not serve_path.exists():
        raise FileNotFoundError(f"{serve_path} not found — run `warehouse serve-export` first")
    today = today or date.today().isoformat()
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    staging = app_dir.with_name(app_dir.name + ".tmp")
    shutil.rmtree(staging, ignore_errors=True)

    con = sqlite3.connect(f"file:{serve_path}?mode=ro", uri=True)
    try:
        loaded = {r[0] for r in con.execute("SELECT DISTINCT business_unit FROM gold_document")}
        categories = load_categories()
        opps = _opportunities(con, today, loaded, categories)
        flags = _supplier_flags(con, today)
        dept_index, dept_pages = _departments(con, opps, flags, load_aliases(), today)
        sup_index, sup_shards = _suppliers(con, flags, today)
        recompetes = _recompetes(con, flags, today, opps)
        overview, insight_pages, search = _insights(
            con, flags, dept_index, sup_index, opps, today, categories
        )
        cmas = _cmas(con, today)
        explore, explore_contracts, explore_cov = _explore(
            con, dept_index, load_award_methods(), explore_flags(con)
        )
        value_by_bu = {
            bu: v or 0.0
            for bu, v in con.execute(
                "SELECT business_unit, SUM(grand_total) FROM gold_document GROUP BY business_unit"
            )
        }
        pay_cov = payments_coverage(value_by_bu, load_fiscal_deferred())
        cov = con.execute(
            "SELECT COUNT(*), SUM(grand_total), MIN(start_date), MAX(start_date), "
            "SUM(line_count > 0) FROM gold_document"
        ).fetchone()
        set_aside = {
            cls: (n, _money(v) or 0.0)
            for cls, n, v in con.execute(
                "SELECT award_class, COUNT(*), SUM(grand_total) FROM gold_document "
                "WHERE award_class IN ('X', 'Q') GROUP BY award_class"
            )
        }
    finally:
        con.close()

    non_procurement, quarantined = (set_aside.get(c, (0, 0.0)) for c in ("X", "Q"))
    first_fy = {
        p["department_name"]: p["spend_by_fiscal_year"][0]["fiscal_year"]
        for p in dept_pages.values()
        if p["loaded"] and p["spend_by_fiscal_year"]
    }
    batch = _optional_scalar(
        wh_path,
        "SELECT batch_id || '|' || finished_at FROM dw_batch WHERE status = 'ok' "
        "ORDER BY finished_at DESC LIMIT 1",
    )
    batch_id, batch_end = batch.split("|", 1) if batch else (None, None)
    meta = {
        "warehouse_batch_id": batch_id,
        "contracts_as_of": batch_end[:10] if batch_end else None,
        "opportunities_as_of": (
            _optional_scalar(
                eprocure_path,
                "SELECT extracted_at FROM events_meta WHERE slice_key = 'posted'",
            )
            or ""
        )[:10]
        or None,
        "certifications_as_of": (
            _optional_scalar(eprocure_path, "SELECT MAX(extracted_at) FROM extract_meta") or ""
        )[:10]
        or None,
        # Stamped by `src.cmas extract` since 2026-10-31; null for an older store.
        "cmas_as_of": (
            _optional_scalar(cmas_path, "SELECT MAX(extracted_at) FROM extract_meta") or ""
        )[:10]
        or None,
        "coverage": {
            "departments_loaded": len(loaded),
            "departments_total": len(dept_index),
            # Everything registered; the three below split it the way the values split
            # total_value, and the first is the overview's contract count (check_counts).
            "documents": cov[0],
            "procurement_value": overview["headline"]["total_value"],
            "procurement_documents": cov[0] - non_procurement[0] - quarantined[0],
            "non_procurement_documents": non_procurement[0],
            "quarantined_documents": quarantined[0],
            "total_value": _money(cov[1]),
            "earliest_start_date": cov[2],
            "latest_start_date": cov[3],
            "documents_with_line_items": cov[4] or 0,
            # Interagency, subvention/local-assistance and lease agreements (award class X,
            # SCM codes 016-020/027/038-039) plus reviewed pass-throughs: registered in SCPRS but
            # not procurement, so in no other page's total (Explore can show them). Same span
            # as total_value: total_value less this and quarantined_value is the overview's
            # headline (check_headlines).
            "non_procurement_value": non_procurement[1],
            # Reviewed contracts whose registered value is implausible (class Q): in no
            # total until corrected (department pages list them).
            "quarantined_value": quarantined[1],
            "note": (
                f"{len(loaded)} of {len(dept_index)} state departments loaded; "
                f"{history_note(first_fy)}. Values are contract value "
                "as registered in SCPRS, not payments. "
                f"Payments can be checked against Open FI$Cal for "
                f"{pay_cov['departments_checkable']} of {pay_cov['departments_loaded']} "
                "loaded departments"
                + (
                    f" ({pay_cov['value_share_checkable']:.0%} of contract value); "
                    + ", ".join(d["department_name"] for d in pay_cov["not_on_fiscal"])
                    + " are not on FI$Cal yet."
                    if pay_cov["not_on_fiscal"]
                    else "."
                )
            ),
            "payments_reconcilable": pay_cov,
        },
        "explore": {"beta": True, "contracts_listed_from": EXPLORE_LIST_MIN},
        "ask_url": None,  # the chat Space is private/frozen; the MVP ships without the Ask box
    }
    check_headlines(dept_pages, sup_shards, overview, insight_pages, meta["coverage"])
    check_counts(dept_pages, sup_shards, overview, insight_pages, meta["coverage"], explore)

    sizes = {}
    sizes["meta"] = _write(staging / "meta.json", meta, generated_at)
    sizes["opportunities"] = _write(
        staging / "opportunities.json",
        {
            "total_count": len(opps),
            # How many open bids' detail pages were read (UNSPSC, licenses,
            # counties, pre-bid): the rest have empty detail fields.
            "details_read_count": sum(o["details_read"] for o in opps),
            "facets": _opportunity_facets(opps, categories),
            "items": opps,
        },
        generated_at,
    )
    sizes["departments_index"] = _write(
        staging / "departments" / "index.json", {"items": dept_index}, generated_at
    )
    for bu, page in dept_pages.items():
        _write(staging / "departments" / f"{bu}.json", page, generated_at)
    sizes["suppliers_index"] = _write(
        staging / "suppliers" / "index.json", {"items": sup_index}, generated_at
    )
    shard_bytes = [
        _write(staging / "suppliers" / f"shard-{nn}.json", {"suppliers": body}, generated_at)
        for nn, body in sorted(sup_shards.items())
    ]
    sizes["overview"] = _write(staging / "insights" / "overview.json", overview, generated_at)
    for vector, pages in insight_pages.items():
        for key, page in pages.items():
            _write(staging / "insights" / vector / f"{key}.json", page, generated_at)
    sizes["search"] = _write(staging / "search.json", {"items": search}, generated_at)
    if recompetes is not None:
        sizes["recompetes"] = _write(staging / "recompetes.json", recompetes, generated_at)
    if cmas is not None:
        sizes["cmas"] = _write(staging / "cmas" / "agreements.json", cmas, generated_at)
    sizes["explore_cube"] = _write(staging / "explore" / "cube.json", explore, generated_at)
    contract_bytes = [
        _write(
            staging / "explore" / "contracts" / f"{bu}.json",
            {"business_unit": bu, "items": items},
            generated_at,
        )
        for bu, items in sorted(explore_contracts.items())
    ]
    shutil.rmtree(app_dir, ignore_errors=True)
    staging.rename(app_dir)

    counts = {
        "opportunities": len(opps),
        "departments": len(dept_pages),
        "departments_loaded": len(loaded),
        "suppliers": len(sup_index),
        "supplier_shards": len(shard_bytes),
        "largest_shard_bytes": max(shard_bytes, default=0),
        "suppliers_index_bytes": sizes["suppliers_index"],
        "insight_pages": sum(len(p) for p in insight_pages.values()),
        "search_bytes": sizes["search"],
        "recompetes": recompetes["total_count"] if recompetes else 0,
        "recompetes_bytes": sizes.get("recompetes", 0),
        "cmas_agreements": cmas["total_count"] if cmas else 0,
        "cmas_bytes": sizes.get("cmas", 0),
        "explore_cube_rows": len(explore["columns"]["count"]),
        "explore_cube_bytes": sizes["explore_cube"],
        "explore_contracts": sum(len(v) for v in explore_contracts.values()),
        "explore_largest_contracts_bytes": max(contract_bytes, default=0),
        "unmapped_award_methods": explore_cov["unmapped_award_methods"],
    }
    log(f"app-export: {app_dir} {counts}")
    return counts


def _cli() -> None:
    ap = argparse.ArgumentParser(description="Write the vendor web app's static JSON files.")
    ap.add_argument("--out", type=Path, default=APP_DIR, help="output directory")
    ap.add_argument("--serve-db", type=Path, default=SERVE_DB)
    ap.add_argument(
        "--today",
        help="YYYY-MM-DD cutoff for open solicitations (default: today; "
        "pin it to a snapshot's date when generating design samples)",
    )
    args = ap.parse_args()
    export_app(serve_path=args.serve_db, app_dir=args.out, today=args.today)


if __name__ == "__main__":
    _cli()
