"""Scrape every Bellhaven community from the public website.

Walks the paginated /communities index, then fetches each community detail
page for name, address, care offerings, administrator and phone.
"""
import html
import json
import re
import sys

import requests
from bs4 import BeautifulSoup

from config import SITE_BASE, LOCATIONS_JSON

_ADDRESS_RE = re.compile(r"^(.*),\s*([A-Za-z]{2})\s+(\d{5})(?:-\d{4})?$")


def _fetch(path):
    response = requests.get(f"{SITE_BASE}{path}", timeout=30)
    response.raise_for_status()
    return BeautifulSoup(response.text, "html.parser")


def _collect_slugs():
    """Follow the pager until it stops offering a next page."""
    slugs, page, seen_pages = [], 1, set()
    while page not in seen_pages:
        seen_pages.add(page)
        soup = _fetch(f"/communities?page={page}")
        for anchor in soup.select('a[href^="/communities/"]'):
            slug = anchor["href"].split("/communities/")[1].strip("/")
            if slug and slug not in slugs:
                slugs.append(slug)
        next_link = soup.select_one('.pager a[href*="page="]')
        next_pages = [
            int(m.group(1))
            for a in soup.select('.pager a[href*="page="]')
            for m in [re.search(r"page=(\d+)", a["href"])]
            if m and int(m.group(1)) not in seen_pages
        ]
        if not next_link or not next_pages:
            break
        page = max(next_pages)
    return slugs


def _text(node):
    """Visible text with HTML entities decoded and whitespace collapsed."""
    return html.unescape(" ".join(node.get_text(" ", strip=True).split()))


def _parse_detail(slug):
    soup = _fetch(f"/communities/{slug}")
    record = {
        "slug": slug,
        "url": f"{SITE_BASE}/communities/{slug}",
        "name": _text(soup.find("h1")),
        "street": "", "city": "", "state": "", "zip": "",
        "care_offerings": [], "administrator": "", "phone": "",
    }

    detail = soup.select_one("dl.detail")
    if not detail:
        raise ValueError(f"{slug}: no detail block on page")

    for term in detail.find_all("dt"):
        label = _text(term).lower()
        value = term.find_next_sibling("dd")
        if not value:
            continue
        if label == "address":
            # <dd>street<br>City, ST 12345</dd>
            lines = [
                html.unescape(part.strip())
                for part in value.get_text("\n").split("\n")
                if part.strip()
            ]
            if lines:
                record["street"] = lines[0]
            if len(lines) > 1:
                match = _ADDRESS_RE.match(lines[-1])
                if match:
                    record["city"], record["state"], record["zip"] = (
                        match.group(1).strip(), match.group(2).upper(), match.group(3)
                    )
        elif label == "care offerings":
            record["care_offerings"] = [_text(b) for b in value.select(".badge")]
        elif label == "administrator":
            record["administrator"] = _text(value)
        elif label == "phone":
            record["phone"] = _text(value)

    missing = [k for k in ("name", "street", "city", "state", "zip") if not record[k]]
    if missing:
        raise ValueError(f"{slug}: missing required fields {missing}")
    return record


def scrape():
    slugs = _collect_slugs()
    if not slugs:
        raise RuntimeError("no community links found -- site layout may have changed")
    locations = [_parse_detail(slug) for slug in slugs]

    # Guard against a silent site change quietly shrinking the pipeline's input.
    if LOCATIONS_JSON.exists():
        previous = json.loads(LOCATIONS_JSON.read_text(encoding="utf-8"))
        if len(locations) < len(previous) * 0.8:
            raise RuntimeError(
                f"scraped {len(locations)} locations but last run saw {len(previous)}; "
                "refusing to proceed on a possibly broken scrape"
            )

    LOCATIONS_JSON.write_text(
        json.dumps(locations, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return locations


def load_about():
    """The About page text -- corroborating evidence for the acquisitions."""
    try:
        return _text(_fetch("/about").find("div", class_="wrap"))
    except Exception:
        return ""


if __name__ == "__main__":
    found = scrape()
    print(f"scraped {len(found)} locations -> {LOCATIONS_JSON}")
    for item in found:
        print(f"  {item['name']:42} {item['street']:26} {item['city']}, {item['state']} {item['zip']}")
    sys.exit(0)
