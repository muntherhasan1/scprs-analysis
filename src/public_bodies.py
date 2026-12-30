"""Tell local, federal and other public bodies from companies, by supplier name.

SCPRS gives a state department or campus its own id shape (DEPT..., UNIV...), but counties,
cities, districts and federal agencies share the numbering companies use, so only the name
tells them apart. The patterns are deliberately narrow: "County of Kern" is public, while a
farm bureau, a foundation or "City Electric Supply" is not. A public body this misses is
shown as a company; add its pattern here with a test.
"""

from __future__ import annotations

import re

_COUNTIES = (
    "ALAMEDA|ALPINE|AMADOR|BUTTE|CALAVERAS|COLUSA|CONTRA COSTA|DEL NORTE|EL DORADO|FRESNO|"
    "GLENN|HUMBOLDT|IMPERIAL|INYO|KERN|KINGS|LAKE|LASSEN|LOS ANGELES|LA|MADERA|MARIN|MARIPOSA|"
    "MENDOCINO|MERCED|MODOC|MONO|MONTEREY|NAPA|NEVADA|ORANGE|PLACER|PLUMAS|RIVERSIDE|"
    "SACRAMENTO|SAN BENITO|SAN BERNARDINO|SAN DIEGO|SAN FRANCISCO|SAN JOAQUIN|"
    "SAN LUIS OBISPO|SAN MATEO|SANTA BARBARA|SANTA CLARA|SANTA CRUZ|SHASTA|SIERRA|SISKIYOU|"
    "SOLANO|SONOMA|STANISLAUS|SUTTER|TEHAMA|TRINITY|TULARE|TUOLUMNE|VENTURA|YOLO|YUBA"
)
_PUBLIC_OFFICE = (
    r"DEPT|DEPARTMENT|SHERIFF\w*|OFFICE|SUPT|SUPERINTENDENT|PUBLIC|PROBATION|FIRE|TREASURER|"
    r"AUDITOR|HEALTH (?:DEPT|SERVICES|AGENCY|CARE AGENCY)|HUMAN|SOCIAL|BEHAVIORAL|MENTAL|"
    r"CORONER|ASSESSOR|CLERK|AGRICULTUR\w*|BOARD OF SUPERVISORS|DISTRICT ATTORNEY|FLOOD"
)
_DISTRICT_KIND = (
    r"WATER|WTR|WAT|IRRIG|REC|RES CONS\w*|UTIL|HS|"
    r"SANITARY|SANITATION|FIRE|IRRIGATION|AIR|COLLEGE|COLLEGES|COLL|SCHOOLS?|SCH|"
    r"UNIFIED|TRANSIT|TRANSPORTATION|RESOURCE CONS\w*|HOSPITAL|HEALTHCARE|UTILITY|UTILITIES|"
    r"RECREATION|PARK|PARKS|FLOOD CONTROL|FLOOD CTRL|COMMUNITY SERVICES|RECLAMATION|PORT|"
    r"HARBOR|OPEN SPACE|VECTOR|LIBRARY"
)
_PUBLIC = re.compile(
    "|".join(
        (
            r"^(?:THE )?(?:COUNTY|CNTY|CO|CITY|TOWN|CITY (?:&|AND) (?:COUNTY|CNTY|CO)) OF ",
            rf"^(?:{_COUNTIES}) (?:COUNTY|CNTY)$",
            rf"^(?:{_COUNTIES}) (?:COUNTY|CNTY|CO) (?:{_PUBLIC_OFFICE})\b",
            rf"\b(?:{_DISTRICT_KIND}) (?:\w+ ){{0,2}}(?:DIST|DISTRICT)\b",
            r"\b(?:OFFICE|OFC|OFFC|OFF) OF EDU\w*",
            rf"^(?:TREASURER|TREASR) (?:OF )?(?:COUNTY OF )?(?:{_COUNTIES})(?: COUNTY| CNTY)?$",
            r"\bRCD\b",
            r"^UC(?:SF|LA|SD)?\b",
            r"\b(?:JOINT POWERS|TRNG|TRAINING) (?:AUTHORITY|AUTH)\b",
            r"\b(?:ASSN|ASSOC\w*|COUNCIL) OF GOV\w*",
            r"^OFFICE OF ADMINISTRATIVE HEARINGS$",
            r"^(?:CA|CALIFORNIA|HUMBOLDT|SACRAMENTO|SAN DIEGO|SAN FRANCISCO|SAN JOSE|SONOMA|FRESNO|"
            r"CHICO) ST(?:ATE)? UNIV(?:ERSITY)?$",
            r"\b(?:3RD|\d+(?:TH|ST|ND|RD|-A)) (?:DIST|DISTRICT) AGRI\w*",
            r"\b(?:SVCS|SERVICES|TOLL|PROJECT|HOUSING) (?:AUTHORITY|AUTH)\b",
            r"\b(?:FIRE|TRANSIT|TRANSPORTATION|HOUSING|PORT|AIRPORT)(?: \w+)? AUTHORITY\b",
            r"\bSUPERIOR COURT\b",
            r"^(?:THE )?REGENTS OF\b",
            r"^(?:UNIVERSITY|UNIV) OF (?:CA|CALIF|CALIFORNIA)\b",
            r"^U ?S (?:DEPT|DEPARTMENT|GEOLOGICAL SURVEY|ARMY CORPS|FOREST SERVICE|"
            r"FISH (?:AND|&) WILDLIFE|ENVIR\w* PROTECTION|DOI)\b",
            r"^(?:USDA|CDPH)\b",
        )
    )
)
# A legal form or a non-profit's name marks a private organization, whatever place it is named for.
_PRIVATE = re.compile(
    r"\b(?:INC|LLC|LLP|LP|LTD|CORP|CORPORATION|COMPANY|FOUNDATION|FDN|FNDN|BUREAU|ASSN|ASSOC\w*|"
    r"UNION|CLUB|CHAMBER|COUNCIL|PC|DBA|PRESS|ALUMNI|FRIENDS)\b"
)
# These name the public body itself, so a private-sounding word after them doesn't matter.
_CERTAIN = re.compile(
    r"\b(?:SCHOOL|SCH|UNIFIED|COLLEGE|WATER|SANITARY|FIRE) (?:\w+ )?(?:DIST|DISTRICT)\b"
    r"|DISTRICT AGRI|\b(?:ASSN|ASSOC\w*|COUNCIL) OF GOV|\bDOI BUREAU\b"
)


def is_public_body(name: str | None) -> bool:
    """True when a supplier's name is a county, city, special district, public university
    system, court or federal agency rather than a company."""
    text = " ".join(re.sub(r"[.,()]", " ", (name or "").upper()).split())
    if not _PUBLIC.search(text):
        return False
    return bool(_CERTAIN.search(text)) or not _PRIVATE.search(text)
