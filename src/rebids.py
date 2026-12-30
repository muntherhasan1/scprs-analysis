"""Which contracts that are about to end could a new vendor go after, and how?

Plain rules over contract records: no I/O. ``app_export`` adds the result to
recompetes.json for the departments whose results were checked by hand.

These are signals, not facts about what a department will do. SCPRS doesn't link a contract
to the one that replaces it, so a follow-on is inferred from the supplier, the dates and the
title, and only a follow-on with the SAME supplier is looked for.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

# A replacement is usually registered around the old contract's end, sometimes well before.
FOLLOW_ON_LEAD_DAYS = 270
# A far smaller contract is a side purchase, not the replacement.
MIN_VALUE_SHARE = 0.25
MIN_SHARED_WORDS = 2
MIN_OVERLAP = 0.6
# Nothing but the title ties a bid to a contract, so every work word of the shorter title must
# be in the longer: a parking lot in Corte Madera is not the Oroville parking lot bid.
MIN_BID_OVERLAP = 1.0

# How to compete, from how the contract was bought last time.
ROUTE_BY_CLASS = {"C": "bid", "L": "agreement", "N": "noncompetitive"}
SB_DVBE_FAMILY = "SB/DVBE option"

# Words that say nothing about the work, so two titles sharing only these don't match.
_FILLER = frozenset(
    "dmv cdcr field office "
    "a an and as at by for from in of on or per the to with this that is are be will shall any all "
    "agreement amendment annual base ca calendar california contract contractor contractors "
    "department dept entitled fiscal fy includes including incl inc needed new no number optional "
    "procurement professional program project provide provides purchase renewal request sb dvbe "
    "service services site state statewide support term year years various bid ifb rfp rfq rebid "
    "attached attachment attachments completing described detail details exhibit exhibits include "
    "month months option options refer statement term terms within work "
    "maintenance repair repairs replacement installation system systems".split()
)
_FISCAL_YEAR = re.compile(
    r"\bfys?\s*\d{2,4}(?:\s*[/-]\s*\d{2,4})?\b|\b20\d{2}(?:\s*[/-]\s*\d{2,4})?\b"
)
_DATE = re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b")
# "Site N-9", "#460", "Building 344": which site or unit the work is for.
_PLACE_CODE = re.compile(
    r"\b[a-z]{1,4}-\d{1,3}\b|(?:site|building|bldg|yard|phase|unit|#)\s*#?(\d+)\b"
)


# Work that ends when it is built, so the contract isn't let again.
_ONE_TIME = re.compile(
    r"\bdesign[- ]build\b|\bcapital outlay\b|\bgeneral contractor\b|"
    r"\b(?:upgrade|replacement|construction|renovation|remodel|removal and replacement)"
    r"(?: project\b|\s*$)|\bnew construction\b"
)


def _clean(title: str | None) -> str:
    text = (title or "").lower()
    return _FISCAL_YEAR.sub(" ", _DATE.sub(" ", text))


def work_words(title: str | None) -> set[str]:
    """The words of a title that say what the work is."""
    words = re.findall(r"[a-z]{3,}|\bit\b", _clean(title))
    return {w[:-1] if len(w) > 4 and w.endswith("s") else w for w in words if w not in _FILLER}


def place_codes(title: str | None) -> set[str]:
    return {m.group(1) or m.group(0) for m in _PLACE_CODE.finditer(_clean(title))}


def same_work(a: str | None, b: str | None, overlap: float = MIN_OVERLAP) -> bool:
    """Two titles describe the same work: enough distinctive words in common, and not two
    different sites of the same program (Site N-6 and Site N-9)."""
    wa, wb = work_words(a), work_words(b)
    shared = wa & wb
    if len(shared) < MIN_SHARED_WORDS or len(shared) / min(len(wa), len(wb)) < overlap:
        return False
    return place_codes(a) == place_codes(b)


def is_one_time(contract: dict) -> bool:
    """A construction job rather than an ongoing service. IT and goods purchases are left
    out: a software "upgrade" is bought again."""
    return contract["acquisition_type"] == "NON-IT Services" and bool(
        _ONE_TIME.search(_clean(contract["title"]).strip())
    )


def find_follow_on(contract: dict, others: list[dict]) -> dict | None:
    """The contract that looks like this one's replacement: same department and supplier, same
    kind of purchase and work, starting near this one's end and lasting past it."""
    if not contract["end_date"] or not contract["start_date"]:
        return None
    end = date.fromisoformat(contract["end_date"])
    earliest = max(
        (end - timedelta(days=FOLLOW_ON_LEAD_DAYS)).isoformat(),
        (date.fromisoformat(contract["start_date"]) + timedelta(days=1)).isoformat(),
    )
    found = [
        o
        for o in others
        if o["purchase_document"] != contract["purchase_document"]
        and o["business_unit"] == contract["business_unit"]
        and o["canonical_id"] == contract["canonical_id"]
        and o["acquisition_type"] == contract["acquisition_type"]
        and (o["start_date"] or "") >= earliest
        and (o["end_date"] is None or o["end_date"] > contract["end_date"])
        and (o["grand_total"] or 0) >= MIN_VALUE_SHARE * (contract["grand_total"] or 0)
        and same_work(contract["title"], o["title"])
    ]
    return max(found, key=lambda o: (o["grand_total"] or 0, o["purchase_document"]), default=None)


def matching_bid(contract: dict, bids: list[dict]) -> dict | None:
    """An open bid in the same department for what looks like the same work."""
    found = [
        b
        for b in bids
        if b["business_unit"] == contract["business_unit"]
        and same_work(contract["title"], b["event_name"], MIN_BID_OVERLAP)
    ]
    return min(found, key=lambda b: (b["bid_close_date"] or "9999", b["event_id"]), default=None)


def matching_budget_note(contract: dict, notes: list[dict]) -> dict | None:
    """The department's named budget item whose phrase appears in the contract title."""
    title = " ".join((contract["title"] or "").lower().split())
    for note in notes:
        if note["business_unit"] == contract["business_unit"] and any(
            re.search(rf"\b{re.escape(p)}\b", title) for p in note["phrases"]
        ):
            return note
    return None


def route(award_class: str, award_family: str | None) -> str:
    if award_family == SB_DVBE_FAMILY:
        return "sb_dvbe"
    return ROUTE_BY_CLASS.get(award_class, "unknown")


def rebid_signals(contract: dict, others: list[dict], bids: list[dict], notes: list[dict]) -> dict:
    """Everything the rebid list says about one contract beyond the contract itself.

    ``status``: ``public_agency`` (an agreement with another public body), ``likely_replaced``
    (a follow-on is on record), ``one_time`` (a construction job), ``unnamed`` (SCPRS withholds
    or pools the supplier), else ``to_watch``."""
    follow = find_follow_on(contract, others)
    bid = matching_bid(contract, bids)
    note = matching_budget_note(contract, notes)
    if contract["supplier_kind"] != "company":
        status = "public_agency" if contract["supplier_kind"] != "placeholder" else "unnamed"
    else:
        status = (
            "likely_replaced" if follow else "one_time" if is_one_time(contract) else "to_watch"
        )
    return {
        "status": status,
        "route": route(contract["award_class"], contract.get("award_family")),
        "follow_on": follow
        and {
            k: follow[k]
            for k in ("purchase_document", "title", "start_date", "end_date", "grand_total")
        },
        "open_bid": bid
        and {k: bid[k] for k in ("event_id", "event_name", "department_name", "bid_close_date")},
        "budget_note": note
        and {k: note[k] for k in ("budget_year", "item", "amount", "source_url", "page")},
    }
