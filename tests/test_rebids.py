"""Rebid signals (src/rebids.py) and the public-body rule (src/public_bodies.py). Titles and
names are real SCPRS ones."""

import json
from pathlib import Path

import pytest

from src import app_export, rebids
from src.public_bodies import is_public_body

REVIEW = Path(__file__).parent / "fixtures" / "rebid_review.json"


@pytest.mark.parametrize(
    "name",
    [
        "COUNTY OF LOS ANGELES",
        "LOS ANGELES CNTY DEPT OF HLTH",
        "CITY & COUNTY OF SAN FRANCISCO",
        "ORANGE COUNTY",
        "ORANGE COUNTY FIRE AUTHORITY",
        "REGENTS OF UNIV OF CA DAVIS",
        "UC DAVIS CONTINUING & PROF ED",
        "SACRAMENTO CNTY OFFICE OF EDUC",
        "POMONA UNIFIED SCHOOL DISTRICT",
        "ANAHEIM UNION HIGH SCHOOL DIST",
        "METROPOLITAN WAT DIST OF SO CA",
        "U S DEPT OF HOMELAND SECURITY",
        "TREASURER OF LOS ANGELES CNTY",
        "SAN DIEGO ASSN OF GOVERNMENTS",
    ],
)
def test_public_bodies(name):
    assert is_public_body(name)


@pytest.mark.parametrize(
    "name",
    [
        "PJ HELICOPTERS INC",
        "SOLANO COUNTY FARM BUREAU",
        "COOL CITY AIR CONDITIONING LLC",
        "SHRED CITY LLC",
        "CA ST UNIV FRESNO FOUNDATION",
        "UNIVERSITY ENTERPRISES INC",
        "TRANE US INC",
        "SKANSKA USA CIVIL WEST CA DIST",
        "UNIVERSITY OF SOUTHERN CA",
        "PARTS AUTHORITY LLC",
        "FEDERAL EXPRESS CORPORATION",
        "MERCED COUNTY FOOD BANK INC",
        None,
    ],
)
def test_companies_and_nonprofits_are_not_public_bodies(name):
    assert not is_public_body(name)


def _contract(**over):
    return {
        "business_unit": "3540",
        "purchase_document": "OLD",
        "canonical_id": "S1",
        "supplier_kind": "company",
        "acquisition_type": "NON-IT Services",
        "award_class": "C",
        "award_family": "Formal competitive",
        "title": "FY 20 AIRCRAFT SERVICES-PILOTS AND MECHANICS",
        "start_date": "2021-01-01",
        "end_date": "2026-12-30",
        "grand_total": 485_068_171.52,
        **over,
    }


NEW = _contract(
    purchase_document="NEW",
    title="FY 26/27 Aviation Logistical Services: Pilots and Mechanics",
    start_date="2026-07-01",
    end_date="2031-06-30",
    grand_total=425e6,
)


def test_a_same_supplier_replacement_marks_the_contract_likely_replaced():
    out = rebids.rebid_signals(_contract(), [_contract(), NEW], [], [])
    assert out["status"] == "likely_replaced"
    assert out["follow_on"]["purchase_document"] == "NEW"


@pytest.mark.parametrize(
    "over",
    [
        {"canonical_id": "S2"},
        {"business_unit": "2740"},
        {"start_date": "2023-01-01"},  # ran alongside, not after
        {"end_date": "2026-10-01"},  # ends first
        {"title": "FY 26 Uniform rental"},
        {"acquisition_type": "IT Goods"},
        {"grand_total": 600_000.0},  # a side purchase
    ],
)
def test_other_contracts_are_not_a_replacement(over):
    out = rebids.rebid_signals(_contract(), [{**NEW, **over}], [], [])
    assert (out["status"], out["follow_on"]) == ("to_watch", None)


def test_two_sites_of_one_program_are_different_work():
    assert not rebids.same_work(
        "Sex Offender Treatment Services, Site N-6", "Sex Offender Treatment Services, Site N-9"
    )
    assert rebids.same_work(
        "Sex Offender Treatment Services, Site N-9", "FY 26 Sex Offender Treatment, Site N-9"
    )


def test_titles_sharing_only_filler_words_do_not_match():
    assert not rebids.same_work("FY 25 Support Services", "FY 26 Support Services")
    assert not rebids.same_work(
        "Data services | refer to attached exhibits A-H2, term six months",
        "Project management | refer to attached exhibits A-H2, term six months",
    )
    assert not rebids.same_work("Boiler maintenance services", "Elevator maintenance services")


@pytest.mark.parametrize(
    ("cls", "family", "expected"),
    [
        ("C", "Formal competitive", "bid"),
        ("C", "SB/DVBE option", "sb_dvbe"),
        ("L", "CMAS", "agreement"),
        ("N", None, "noncompetitive"),
        ("U", None, "unknown"),
    ],
)
def test_route_follows_how_it_was_bought(cls, family, expected):
    assert rebids.route(cls, family) == expected


def test_public_agency_wins_over_every_other_status():
    out = rebids.rebid_signals(_contract(supplier_kind="public_agency"), [NEW], [], [])
    assert out["status"] == "public_agency"


def test_open_bid_for_the_same_work_is_linked():
    bid = {
        "business_unit": "3540",
        "event_id": "1",
        "event_name": "IFB 7CA08130 - Fire Alarm and Sprinkler System Monitoring",
        "department_name": "CAL FIRE",
        "bid_close_date": "2027-01-04",
    }
    c = _contract(title="FY25 Fire Alarm Monitoring Services")
    assert rebids.rebid_signals(c, [], [bid], [])["open_bid"]["event_id"] == "1"
    # The department naming itself is not shared work either.
    elsewhere = {
        **bid,
        "event_name": "Parking Lot Seal and Stripe Services at the Oroville DMV Office",
    }
    lot = _contract(title="Parking Lot Seal and Stripe for Corte Madera DMV")
    assert rebids.rebid_signals(lot, [], [elsewhere], [])["open_bid"] is None
    other = {**bid, "business_unit": "5225"}
    assert rebids.rebid_signals(c, [], [other], [])["open_bid"] is None


def test_budget_notes_match_whole_phrases_in_their_own_department():
    notes = app_export.load_budget_notes()
    title = "Right Grant 2.0"
    hit = rebids.matching_budget_note(_contract(business_unit="5225", title=title), notes)
    assert (hit["item"], hit["amount"], hit["page"]) == ("RIGHT Grant 4.0 Funding", 20_000_000, 3)
    assert rebids.matching_budget_note(_contract(title=title), notes) is None
    bright = _contract(business_unit="5225", title="Bright Granting")
    assert rebids.matching_budget_note(bright, notes) is None


def test_every_budget_note_is_for_a_reviewed_department_and_links_to_the_state():
    for n in app_export.load_budget_notes():
        assert n["business_unit"] in app_export.REBID_REVIEWED
        assert n["source_url"].startswith("https://ebudget.ca.gov/")
        assert n["amount"] > 0 and n["page"] > 0 and all(p == p.lower() for p in n["phrases"])


@pytest.mark.parametrize(
    "title",
    [
        "Fire Suppression Upgrade Project at Pelican Bay State Prison",
        "PBSP Fire Suppression Upgrade",
        "Soquel Fire Station Major Capital Outlay Replacement Project - General Contractor",
    ],
)
def test_construction_jobs_are_one_time(title):
    out = rebids.rebid_signals(_contract(title=title), [], [], [])
    assert out["status"] == "one_time"


def test_services_and_software_are_not_one_time():
    assert not rebids.is_one_time(_contract(title="Fire Suppression System Services"))
    assert not rebids.is_one_time(_contract(title="Server upgrade", acquisition_type="IT Goods"))


def test_the_hand_checked_contracts_keep_their_status():
    """The 20 largest contracts per reviewed department, read by hand on 2026-12-30."""
    review = json.loads(REVIEW.read_text(encoding="utf-8"))["contracts"]
    for bu in app_export.REBID_REVIEWED:
        assert sum(c["business_unit"] == bu for c in review) == 20
    for c in review:
        kind = app_export._supplier_kind(c["canonical_id"], c["canonical_name"])
        others = [c["follow_on"]] if c["follow_on"] else []
        out = rebids.rebid_signals({**c, "supplier_kind": kind}, others, [], [])
        assert out["status"] == c["status"], c["purchase_document"]
