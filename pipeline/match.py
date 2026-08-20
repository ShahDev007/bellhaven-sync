"""Match website locations to CRM accounts and classify what should change.

Scoring is deterministic and additive -- no LLM is involved. Every proposal
carries the signals that produced it so a reviewer can check the work.
"""
from collections import defaultdict

from config import (
    BELLHAVEN_PARENT_ID, CONFIDENT_SCORE, REVIEW_SCORE, AMBIGUITY_MARGIN,
)
from pipeline.normalize import (
    normalize_street, normalize_phone, normalize_zip, normalize_city,
    normalize_state, name_ratio, name_tokens, map_care_type, is_po_box,
)

# Signal weights. Street and phone are the identity signals; city/zip/name
# corroborate but never carry a match on their own.
W_STREET, W_PHONE, W_ZIP, W_CITY = 50, 35, 10, 10
W_NAME_EXACT, W_NAME_CLOSE, W_RARE_TOKEN = 20, 8, 15

# A name token is only evidence if it is rare across the CRM. "bellhaven"
# appears in thirty-odd account names and identifies nothing; "kettering" or
# "union" appear once or twice and are strong hints.
RARE_TOKEN_MAX_DF = 3
_token_df = {}


def index_tokens(accounts):
    """Count how many accounts each name token appears in."""
    _token_df.clear()
    for account in accounts:
        for token in name_tokens(account.get("name")):
            _token_df[token] = _token_df.get(token, 0) + 1
    return _token_df


def _rare_shared_tokens(location, account):
    shared = name_tokens(location["name"]) & name_tokens(account.get("name"))
    return {t for t in shared if _token_df.get(t, 0) <= RARE_TOKEN_MAX_DF}


def score(location, account):
    """Score one site location against one CRM account."""
    signals, points = [], 0

    site_street = normalize_street(location["street"])
    crm_street = normalize_street(account.get("billing_street"))
    if site_street and site_street == crm_street:
        points += W_STREET
        signals.append("street")

    site_phone = normalize_phone(location.get("phone"))
    if site_phone and site_phone == normalize_phone(account.get("phone")):
        points += W_PHONE
        signals.append("phone")

    if normalize_zip(location["zip"]) and normalize_zip(location["zip"]) == normalize_zip(account.get("billing_zip")):
        points += W_ZIP
        signals.append("zip")

    if normalize_city(location["city"]) and normalize_city(location["city"]) == normalize_city(account.get("billing_city")):
        points += W_CITY
        signals.append("city")

    ratio = name_ratio(location["name"], account.get("name"))
    if ratio > 0.95:
        points += W_NAME_EXACT
        signals.append("name-exact")
    elif ratio > 0.80:
        points += W_NAME_CLOSE
        signals.append("name-close")

    # A shared rare token survives a rebrand: "Union Square Senior Living" and
    # "Bellhaven at Union Square" look nothing alike to a string ratio.
    rare = _rare_shared_tokens(location, account)
    if rare:
        points += W_RARE_TOKEN
        signals.append(f"rare-token({','.join(sorted(rare))})")

    # --- vetoes ---------------------------------------------------------
    # A facility does not move between states. Without this, "Amberly Manor"
    # in Hudson OH matches "Amberly Manor" in Colorado Springs CO on name
    # alone, and Carlisle PA matches New Carlisle OH.
    veto = None
    site_state = normalize_state(location["state"])
    crm_state = normalize_state(account.get("billing_state"))
    if site_state and crm_state and site_state != crm_state:
        veto = f"state mismatch ({site_state} vs {crm_state})"
        points = min(points, REVIEW_SCORE - 1)

    # Two different street addresses in the same town are two different
    # buildings. Cap so it can be reviewed but never auto-matched.
    elif (site_street and crm_street and site_street != crm_street
          and "phone" not in signals):
        veto = f"street mismatch ({location['street']} vs {account.get('billing_street')})"
        points = min(points, CONFIDENT_SCORE - 1)

    return points, signals, veto, round(ratio, 3)


def _candidates(location, accounts):
    scored = []
    for account in accounts:
        points, signals, veto, ratio = score(location, account)
        if points > 0:
            scored.append({
                "account": account, "score": points, "signals": signals,
                "veto": veto, "name_ratio": ratio,
            })
    scored.sort(key=lambda c: (-c["score"], c["account"]["account_id"]))
    return scored


def match_location(location, accounts):
    """Resolve one location to {tier, account, runner_up, evidence}."""
    scored = _candidates(location, accounts)
    if not scored:
        return {"tier": "none", "best": None, "runner_up": None, "candidates": []}

    best = scored[0]
    runner_up = scored[1] if len(scored) > 1 else None

    if best["score"] >= CONFIDENT_SCORE:
        tier = "confident"
    elif best["score"] >= REVIEW_SCORE:
        tier = "review"
    else:
        tier = "none"

    # Two candidates within a hair of each other is not a confident match --
    # unless they are the same building (an address duplicate cluster), which
    # is resolved separately by survivor selection.
    ambiguous_reason = None
    if tier == "confident" and runner_up:
        same_building = (
            normalize_street(best["account"].get("billing_street"))
            and normalize_street(best["account"].get("billing_street"))
            == normalize_street(runner_up["account"].get("billing_street"))
        )
        if not same_building and best["score"] - runner_up["score"] <= AMBIGUITY_MARGIN:
            tier = "review"
            ambiguous_reason = (
                f"runner-up '{runner_up['account']['name']}' scored "
                f"{runner_up['score']} vs {best['score']} -- too close to call"
            )

    return {
        "tier": tier,
        "best": best,
        "runner_up": runner_up,
        "candidates": scored[:5],
        "ambiguous_reason": ambiguous_reason,
    }


def settled_accounts(accounts):
    """Accounts the pipeline has already resolved and must stop reconsidering.

    Two kinds:
      * CHOW predecessors -- a change of ownership intentionally leaves two
        accounts at one address, so the old one must not be re-read as a
        duplicate of its own successor on the next run.
      * Records already marked as a duplicate of a surviving account.
    """
    return {
        a["account_id"] for a in accounts
        if (a.get("chow_current_account") or "").strip()
        or (a.get("duplicate_of_account") or "").strip()
    }


def cluster_by_address(accounts):
    """Group accounts that share a normalized street + ZIP (same building)."""
    groups = defaultdict(list)
    for account in accounts:
        street = normalize_street(account.get("billing_street"))
        if not street:
            continue  # PO boxes cannot establish that two records are one place
        groups[(street, normalize_zip(account.get("billing_zip")))].append(account)
    return {k: v for k, v in groups.items() if len(v) > 1}


def choose_survivor(cluster, location):
    """Pick which record in a duplicate cluster survives, and say why."""
    def rank(account):
        return (
            0 if account.get("parent_id") == BELLHAVEN_PARENT_ID else 1,
            0 if (account.get("lifetime_revenue") or 0) > 0 else 1,
            -name_ratio(location["name"], account.get("name")),
            account["account_id"],
        )

    ordered = sorted(cluster, key=rank)
    survivor = ordered[0]
    reasons = []
    if survivor.get("parent_id") == BELLHAVEN_PARENT_ID:
        reasons.append("already parented to Bellhaven")
    if (survivor.get("lifetime_revenue") or 0) > 0:
        reasons.append(f"carries billing history (${survivor['lifetime_revenue']:,})")
    reasons.append(
        f"name closest to website ('{survivor.get('name')}' vs '{location['name']}')"
    )
    return survivor, ordered[1:], "; ".join(reasons)


def needs_chow(account):
    """The SOP: revenue history AND outstanding AR both > 0 blocks re-parenting."""
    return (account.get("lifetime_revenue") or 0) > 0 and (account.get("outstanding_ar") or 0) > 0


def field_diff(location, account):
    """Fields where the CRM disagrees with the website."""
    diff = {}
    if name_ratio(location["name"], account.get("name")) < 1.0 and location["name"] != account.get("name"):
        diff["name"] = location["name"]

    site_street = normalize_street(location["street"])
    if site_street != normalize_street(account.get("billing_street")) or is_po_box(account.get("billing_street")):
        diff["billing_street"] = location["street"]

    if normalize_city(location["city"]) != normalize_city(account.get("billing_city")):
        diff["billing_city"] = location["city"]
    if normalize_state(location["state"]) != normalize_state(account.get("billing_state")):
        diff["billing_state"] = location["state"]
    if normalize_zip(location["zip"]) != normalize_zip(account.get("billing_zip")):
        diff["billing_zip"] = location["zip"]

    care = map_care_type(location.get("care_offerings"))
    if care and care != account.get("care_type"):
        diff["care_type"] = care

    return diff


def new_account_fields(location, note):
    """Payload for creating an account for a website location under Bellhaven."""
    return {
        "name": location["name"],
        "parent_id": BELLHAVEN_PARENT_ID,
        "billing_street": location["street"],
        "billing_city": location["city"],
        "billing_state": location["state"],
        "billing_zip": location["zip"],
        "care_type": map_care_type(location.get("care_offerings")),
        "phone": location.get("phone", ""),
        "status": "Active",
        "note": note,
    }
