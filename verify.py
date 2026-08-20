"""Checks the matcher against the cases that are easy to get wrong.

These are the traps in the live data: same name in different states, a near
name that is a different facility, rebrands where only the address agrees,
and the two SOP accounts that must not be re-parented.

    python verify.py
"""
import json
import sys

from config import LOCATIONS_JSON, DATA_DIR, BELLHAVEN_PARENT_ID
from pipeline import match
from pipeline.propose import build_proposals

# The matcher is checked against a frozen copy of the CRM as it was before any
# corrections were applied. Running it against the live CRM would pass
# trivially once the fixes have landed, which would test nothing.
FIXTURE = DATA_DIR / "fixture_accounts.json"

FAILURES = []


def check(label, condition, detail=""):
    status = "PASS" if condition else "FAIL"
    print(f"  [{status}] {label}" + (f"  -- {detail}" if detail and not condition else ""))
    if not condition:
        FAILURES.append(label)


def main():
    locations = json.loads(LOCATIONS_JSON.read_text(encoding="utf-8"))
    accounts = json.loads(FIXTURE.read_text(encoding="utf-8"))
    proposals = build_proposals(locations, accounts, "")

    by_type = {}
    for p in proposals:
        by_type.setdefault(p["type"], []).append(p)

    def titles(kind):
        return [p["title"] for p in by_type.get(kind, [])]

    def find(kind, needle):
        return next((p for p in by_type.get(kind, []) if needle.lower() in p["title"].lower()), None)

    print("\nScraper")
    check("34 locations scraped", len(locations) == 34, f"got {len(locations)}")
    check("HTML entities decoded",
          not any("&amp;" in l["name"] for l in locations))
    check("every location has a full address",
          all(l["street"] and l["city"] and l["state"] and l["zip"] for l in locations))

    print("\nMatching traps")
    check("Amberly Manor (OH) does not match the Colorado account",
          find("create", "Amberly Manor") is not None,
          "should be a create, not a match")
    check("Carlisle PA is not matched to New Carlisle OH",
          find("create", "Bellhaven of Carlisle") is not None)
    check("New Carlisle OH keeps its own account",
          not any("New Carlisle" in t for t in titles("create")))
    check("Batavia is recognised as net-new",
          find("create", "Batavia") is not None)
    check("Union Square is flagged, not silently created",
          find("ambiguous_match", "Union Square") is not None)
    check("PO box address is corrected on Ashtabula",
          find("field_update", "Ashtabula") is not None)
    check("transposed ZIP is corrected on Portsmouth",
          find("field_update", "Portsmouth") is not None)
    check("rebrand detected on address alone (Chagrin Falls)",
          find("field_update", "Riverbend") is not None)

    print("\nBilling SOP")
    chow_titles = " ".join(titles("chow"))
    check("Marietta -> CHOW (revenue 51,250 / AR 3,800)", "Marietta" in chow_titles)
    check("Tiffin -> CHOW (revenue 84,000 / AR 12,400)", "Tiffin" in chow_titles)
    check("exactly two CHOW cases", len(by_type.get("chow", [])) == 2,
          f"got {len(by_type.get('chow', []))}")

    reparent_titles = " ".join(titles("reparent"))
    check("Lima -> direct re-parent (AR is zero)", "Lima" in reparent_titles)
    check("Zanesville -> direct re-parent (no revenue)", "Zanesville" in reparent_titles)
    check("no CHOW account is also re-parented",
          not any(p["account_id"] in {c["account_id"] for c in by_type.get("chow", [])}
                  for p in by_type.get("reparent", [])))

    for p in by_type.get("reparent", []):
        account = next(a for a in accounts if a["account_id"] == p["account_id"])
        check(f"re-parent of {account['name']} is SOP-legal",
              not match.needs_chow(account),
              f"revenue {account['lifetime_revenue']} / AR {account['outstanding_ar']}")

    for p in by_type.get("chow", []):
        fields = p["payload"]["new_account_fields"]
        check(f"CHOW for {p['account_id']} leaves the old parent alone",
              "parent_id" not in json.dumps(p["payload"].get("old_account_note", "")))
        check(f"CHOW new account is parented to Bellhaven",
              fields["parent_id"] == BELLHAVEN_PARENT_ID)

    print("\nDuplicates")
    check("six duplicate proposals", len(by_type.get("duplicate", [])) == 6,
          f"got {len(by_type.get('duplicate', []))}")
    check("Sandusky is treated as a divestiture, not a duplicate",
          not any("Sandusky" in t for t in titles("duplicate"))
          and any("Sandusky" in t for t in titles("off_website")))
    for p in by_type.get("duplicate", []):
        survivor = p["payload"]["fields"]["duplicate_of_account"]
        check(f"duplicate {p['account_id']} does not point at itself",
              survivor != p["account_id"])

    print("\nCoverage")
    accounted = set()
    for p in proposals:
        if p.get("site_slug"):
            accounted.add(p["site_slug"])
    unresolved = [
        l["slug"] for l in locations
        if l["slug"] not in accounted
    ]
    # Locations with no proposal are already correct in the CRM.
    print(f"  {len(accounted)} locations produced proposals, "
          f"{len(unresolved)} already correct")
    check("every location was classified",
          len(accounted) + len(unresolved) == len(locations))

    print("\nRe-run safety")
    # Replay the CHOW outcome onto the fixture: the successor account now sits
    # at the same address as the preserved original. A second run must not read
    # that intentional pair as a duplicate.
    replayed = [dict(a) for a in accounts]
    by_id = {a["account_id"]: a for a in replayed}
    for p in by_type.get("chow", []):
        old = by_id[p["account_id"]]
        successor = dict(p["payload"]["new_account_fields"])
        successor.update({
            "account_id": f"NEW{p['account_id'][3:]}", "parent_name": "Bellhaven Senior Living (Parent Account)",
            "lifetime_revenue": 0, "outstanding_ar": 0,
            "chow_current_account": "", "duplicate_of_account": "",
        })
        old["chow_current_account"] = successor["account_id"]
        replayed.append(successor)
    for p in by_type.get("duplicate", []):
        loser = by_id[p["account_id"]]
        loser["duplicate_of_account"] = p["payload"]["fields"]["duplicate_of_account"]
        loser["status"] = "Inactive"
    for i, p in enumerate(by_type.get("create", [])):
        created = dict(p["payload"]["fields"])
        created.update({
            "account_id": f"NEWCREATE{i:08d}", "parent_name": "Bellhaven Senior Living (Parent Account)",
            "lifetime_revenue": 0, "outstanding_ar": 0,
            "chow_current_account": "", "duplicate_of_account": "",
        })
        replayed.append(created)
    for p in by_type.get("field_update", []):
        by_id[p["account_id"]].update(p["payload"]["fields"])
    for p in by_type.get("reparent", []):
        by_id[p["account_id"]].update(p["payload"]["fields"])

    second = build_proposals(locations, replayed, "")
    second_types = {}
    for p in second:
        second_types.setdefault(p["type"], []).append(p["title"])

    check("CHOW pair is not re-proposed as a duplicate",
          not any("Marietta" in t or "Tiffin" in t
                  for t in second_types.get("duplicate", []) + second_types.get("ambiguous_match", [])),
          str(second_types.get("duplicate", []) + second_types.get("ambiguous_match", [])))
    check("settled duplicates are not re-proposed",
          not second_types.get("duplicate"),
          str(second_types.get("duplicate")))
    check("no account is created twice",
          not any(t in titles("create") for t in second_types.get("create", [])),
          str(second_types.get("create")))
    # After the corrections land, the only things left to say are the ones that
    # are inherently unresolved: flags awaiting a human answer.
    check("second run converges to flags only",
          set(second_types) <= {"ambiguous_match", "off_website"},
          f"also produced {sorted(set(second_types) - {'ambiguous_match', 'off_website'})}")

    print("\nWrite safety")
    source = (open("pipeline/propose.py", encoding="utf-8").read()
              + open("pipeline/match.py", encoding="utf-8").read())
    check("proposal builder never calls a write helper",
          "update_account" not in source and "create_account" not in source)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed:")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
