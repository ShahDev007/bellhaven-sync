"""Normalization helpers shared by the scraper and the matcher.

The CRM and the website disagree about spelling in every way real systems do:
"Northwest Sylvania Ave" vs "NW Sylvania Ave", "Bellhaven Rehab and Nursing"
vs "Bellhaven Rehabilitation & Nursing", a billing address that is a PO box.
Everything that compares two strings goes through here first.
"""
import re
import difflib

from config import CARE_TYPE_MAP

# Ordered so multi-word directions collapse before single words are touched.
_STREET_TOKENS = {
    "street": "st", "avenue": "ave", "road": "rd", "drive": "dr",
    "boulevard": "blvd", "lane": "ln", "court": "ct", "circle": "cir",
    "parkway": "pkwy", "highway": "hwy", "place": "pl", "terrace": "ter",
    "square": "sq", "trail": "trl", "way": "way", "suite": "ste",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northwest": "nw", "northeast": "ne", "southwest": "sw", "southeast": "se",
}

_PO_BOX_RE = re.compile(r"\bp\.?\s*o\.?\s*box\b", re.I)


def normalize_street(value):
    """Lowercase, de-punctuate and collapse street-type words.

    Returns "" for PO boxes -- a mailing address is not a location, so it must
    never be treated as evidence that two records are the same facility.
    """
    if not value:
        return ""
    if _PO_BOX_RE.search(value):
        return ""
    cleaned = re.sub(r"[^a-z0-9 ]", " ", value.lower())
    return " ".join(_STREET_TOKENS.get(w, w) for w in cleaned.split())


def is_po_box(value):
    return bool(value and _PO_BOX_RE.search(value))


def normalize_phone(value):
    """Digits only, dropping a leading US country code."""
    digits = re.sub(r"\D", "", value or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


def normalize_zip(value):
    """First five digits of a ZIP; ZIP+4 and plain ZIP must compare equal."""
    digits = re.sub(r"\D", "", value or "")
    return digits[:5] if len(digits) >= 5 else ""


def normalize_city(value):
    return re.sub(r"[^a-z ]", "", (value or "").lower()).strip()


def normalize_state(value):
    return (value or "").strip().upper()[:2]


# Words that carry no identifying signal when comparing facility names.
_NAME_NOISE = {
    "the", "of", "at", "and", "a", "inc", "llc",
    "center", "centre", "care", "healthcare", "health",
    "nursing", "rehabilitation", "rehab", "senior", "living",
    "community", "communities", "home", "facility",
}


def normalize_name(value):
    cleaned = re.sub(r"[^a-z0-9 ]", " ", (value or "").lower())
    cleaned = cleaned.replace(" and ", " ")
    return " ".join(cleaned.split())


def name_ratio(a, b):
    """Similarity of two facility names, 0.0-1.0."""
    return difflib.SequenceMatcher(None, normalize_name(a), normalize_name(b)).ratio()


def name_tokens(value):
    """Distinctive tokens in a name -- generic industry words removed.

    "Union Square Senior Living" -> {"union", "square"}, which is what lets the
    matcher notice that a differently-addressed account may still be the same
    place and route it to a human instead of guessing.
    """
    return {t for t in normalize_name(value).split() if t not in _NAME_NOISE and len(t) > 2}


def map_care_type(offerings):
    """Collapse the site's care-offering list to a single CRM care_type.

    The CRM stores one value; the site lists several. Pick the most clinically
    intensive, which is how the CRM's existing rows are populated.
    """
    priority = ["Skilled Nursing", "Memory Care", "Assisted Living", "Independent Living"]
    mapped = set()
    for item in offerings or []:
        key = item.strip().lower()
        if key in CARE_TYPE_MAP:
            mapped.add(CARE_TYPE_MAP[key])
    for level in priority:
        if level in mapped:
            return level
    return ""
