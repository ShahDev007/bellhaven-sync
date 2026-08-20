"""Build the review queue.

This entrypoint performs READS ONLY. It scrapes the site, reads the CRM, works
out what should change, and writes proposals into the local ledger. Nothing
reaches the CRM until a human approves it in the review app.

    python -m pipeline.propose [--no-scrape]
"""
import argparse
import json
import sys
from datetime import date

from config import BELLHAVEN_PARENT_ID, LOCATIONS_JSON
from pipeline import crm, match, scrape, state
from pipeline.normalize import normalize_street, normalize_zip

TAG = f"[bellhaven-sync {date.today().isoformat()}]"


def _evidence(location, result, extra=None):
    """The evidence bundle rendered in the review app."""
    best = result.get("best")
    bundle = {
        "site": {
            "name": location["name"], "url": location["url"],
            "address": f"{location['street']}, {location['city']}, {location['state']} {location['zip']}",
            "care_offerings": location.get("care_offerings", []),
            "phone": location.get("phone", ""),
            "administrator": location.get("administrator", ""),
        },
        "tier": result.get("tier"),
        "score": best["score"] if best else 0,
        "signals": best["signals"] if best else [],
        "name_similarity": best["name_ratio"] if best else None,
        "veto": best["veto"] if best else None,
        "ambiguous_reason": result.get("ambiguous_reason"),
        "rejected_candidates": [
            {
                "account_id": c["account"]["account_id"],
                "name": c["account"]["name"],
                "address": f"{c['account'].get('billing_street','')}, {c['account'].get('billing_city','')}, {c['account'].get('billing_state','')} {c['account'].get('billing_zip','')}",
                "parent": c["account"].get("parent_name") or "(none)",
                "score": c["score"],
                "signals": c["signals"],
                "why_lost": c["veto"] or "lower score",
            }
            for c in result.get("candidates", [])[1:4]
        ],
    }
    if extra:
        bundle.update(extra)
    return bundle


def _account_snapshot(account):
    return {
        "account_id": account["account_id"],
        "name": account.get("name"),
        "parent_id": account.get("parent_id"),
        "parent_name": account.get("parent_name") or "(none)",
        "address": f"{account.get('billing_street','')}, {account.get('billing_city','')}, {account.get('billing_state','')} {account.get('billing_zip','')}",
        "care_type": account.get("care_type"),
        "status": account.get("status"),
        "lifetime_revenue": account.get("lifetime_revenue"),
        "outstanding_ar": account.get("outstanding_ar"),
        "note": account.get("note"),
    }


def build_proposals(locations, accounts, about_text):
    proposals = []
    match.index_tokens(accounts)

    # Accounts already settled by a previous approved decision drop out of the
    # live pool, so a re-run does not reopen them. `accounts` stays intact for
    # evidence rendering.
    settled = match.settled_accounts(accounts)
    live = [a for a in accounts if a["account_id"] not in settled]

    clusters = match.cluster_by_address(live)
    cluster_of = {}
    for members in clusters.values():
        for member in members:
            cluster_of[member["account_id"]] = members

    matched_ids = set()

    for location in locations:
        result = match.match_location(location, live)
        best = result["best"]

        # ---- no plausible account: create one -------------------------------
        if result["tier"] == "none":
            note = (
                f"{TAG} Created from website listing {location['url']} -- location is "
                f"published under Bellhaven Senior Living but had no CRM account."
            )
            proposals.append({
                "type": "create",
                "title": f"Create account for {location['name']}",
                "key": state.proposal_key("create", location["slug"], ["name"]),
                "account_id": None,
                "site_slug": location["slug"],
                "payload": {"fields": match.new_account_fields(location, note)},
                "evidence": _evidence(location, result, {
                    "reasoning": "No CRM account passed the match threshold for this address.",
                }),
            })
            continue

        account = best["account"]

        # ---- plausible but not certain: flag for a human --------------------
        if result["tier"] == "review":
            reason = result.get("ambiguous_reason") or best["veto"] or "score below confident threshold"
            note = (
                f"{TAG} Possible match to website listing '{location['name']}' "
                f"({location['url']}) -- {reason}. Needs human confirmation before "
                f"re-parenting or renaming."
            )
            proposals.append({
                "type": "ambiguous_match",
                "title": f"Ambiguous: {location['name']} vs {account['name']}",
                "key": state.proposal_key("ambiguous_match", account["account_id"], ["status", "note"]),
                "account_id": account["account_id"],
                "site_slug": location["slug"],
                "payload": {
                    "account_id": account["account_id"],
                    "fields": {"status": "Needs Review", "note": note},
                },
                "evidence": _evidence(location, result, {
                    "current": _account_snapshot(account),
                    "reasoning": reason,
                }),
            })
            matched_ids.add(account["account_id"])
            continue

        # ---- confident match ------------------------------------------------
        cluster = cluster_of.get(account["account_id"])
        if cluster:
            survivor, losers, why = match.choose_survivor(cluster, location)
            for member in cluster:
                matched_ids.add(member["account_id"])

            for loser in losers:
                # A duplicate with money still owed must not be quietly closed.
                if (loser.get("outstanding_ar") or 0) > 0:
                    note = (
                        f"{TAG} Appears to duplicate {survivor['name']} "
                        f"({survivor['account_id']}) at the same address, but carries "
                        f"${loser['outstanding_ar']:,} outstanding AR -- billing must "
                        f"confirm before this record is closed."
                    )
                    proposals.append({
                        "type": "ambiguous_match",
                        "title": f"Duplicate with open AR: {loser['name']}",
                        "key": state.proposal_key("ambiguous_match", loser["account_id"], ["status", "note"]),
                        "account_id": loser["account_id"],
                        "site_slug": location["slug"],
                        "payload": {
                            "account_id": loser["account_id"],
                            "fields": {"status": "Needs Review", "note": note},
                        },
                        "evidence": _evidence(location, result, {
                            "current": _account_snapshot(loser),
                            "survivor": _account_snapshot(survivor),
                            "reasoning": "Same building as the survivor, but open AR blocks closing it.",
                        }),
                    })
                    continue

                note = (
                    f"{TAG} Duplicate of {survivor['name']} ({survivor['account_id']}) -- "
                    f"same facility at {location['street']}, {location['city']}, "
                    f"{location['state']}. Survivor chosen because: {why}. "
                    f"Website listing: {location['url']}"
                )
                proposals.append({
                    "type": "duplicate",
                    "title": f"Mark {loser['name']} duplicate of {survivor['name']}",
                    "key": state.proposal_key("duplicate", loser["account_id"], ["duplicate_of_account", "status", "note"]),
                    "account_id": loser["account_id"],
                    "site_slug": location["slug"],
                    "payload": {
                        "account_id": loser["account_id"],
                        "fields": {
                            "duplicate_of_account": survivor["account_id"],
                            "status": "Inactive",
                            "note": note,
                        },
                    },
                    "evidence": _evidence(location, result, {
                        "current": _account_snapshot(loser),
                        "survivor": _account_snapshot(survivor),
                        "survivor_reason": why,
                        "cluster": [_account_snapshot(m) for m in cluster],
                        "reasoning": (
                            "These records share a normalized street address and ZIP, so "
                            "they describe one building."
                        ),
                    }),
                })
            target = survivor
        else:
            target = account
            matched_ids.add(account["account_id"])

        # ---- parent correction on the surviving record ----------------------
        wrong_parent = target.get("parent_id") != BELLHAVEN_PARENT_ID
        chow = wrong_parent and match.needs_chow(target)

        if chow:
            note = (
                f"{TAG} Change of ownership: this facility now appears on the Bellhaven "
                f"website ({location['url']}). Account retained unchanged for billing "
                f"(lifetime revenue ${target['lifetime_revenue']:,}, outstanding AR "
                f"${target['outstanding_ar']:,}); current activity moves to the new account."
            )
            proposals.append({
                "type": "chow",
                "title": f"CHOW: {target['name']} -> new Bellhaven account",
                "key": state.proposal_key("chow", target["account_id"], ["chow_current_account"]),
                "account_id": target["account_id"],
                "site_slug": location["slug"],
                "payload": {
                    "old_account_id": target["account_id"],
                    "new_account_fields": match.new_account_fields(
                        location,
                        f"{TAG} Created by change of ownership from {target['name']} "
                        f"({target['account_id']}), previously under "
                        f"{target.get('parent_name') or 'no parent'}. Website: {location['url']}",
                    ),
                    "old_account_note": note,
                },
                "evidence": _evidence(location, result, {
                    "current": _account_snapshot(target),
                    "sop": {
                        "rule": "revenue history AND outstanding AR both > 0 -> do NOT re-parent",
                        "lifetime_revenue": target.get("lifetime_revenue"),
                        "outstanding_ar": target.get("outstanding_ar"),
                        "verdict": "CHOW required -- old account preserved for billing",
                    },
                    "about_page": about_text,
                    "reasoning": (
                        f"Facility is listed on the Bellhaven website but the CRM has it "
                        f"under {target.get('parent_name') or 'no parent'}."
                    ),
                }),
            })
            # The old account stays exactly as it is apart from the CHOW link,
            # so no field corrections are proposed against it.
            continue

        if wrong_parent:
            reason = (
                "no revenue history" if not (target.get("lifetime_revenue") or 0)
                else "no outstanding AR"
            )
            note = (
                f"{TAG} Re-parented to Bellhaven Senior Living -- facility is listed on "
                f"the Bellhaven website ({location['url']}). Previous parent: "
                f"{target.get('parent_name') or '(none)'}. Direct re-parent permitted: "
                f"{reason} (lifetime revenue ${target.get('lifetime_revenue') or 0:,}, "
                f"outstanding AR ${target.get('outstanding_ar') or 0:,})."
            )
            proposals.append({
                "type": "reparent",
                "title": f"Re-parent {target['name']} to Bellhaven",
                "key": state.proposal_key("reparent", target["account_id"], ["parent_id", "note"]),
                "account_id": target["account_id"],
                "site_slug": location["slug"],
                "payload": {
                    "account_id": target["account_id"],
                    "fields": {"parent_id": BELLHAVEN_PARENT_ID, "note": note},
                },
                "evidence": _evidence(location, result, {
                    "current": _account_snapshot(target),
                    "sop": {
                        "rule": "revenue history AND outstanding AR both > 0 -> do NOT re-parent",
                        "lifetime_revenue": target.get("lifetime_revenue"),
                        "outstanding_ar": target.get("outstanding_ar"),
                        "verdict": f"direct re-parent allowed ({reason})",
                    },
                    "about_page": about_text,
                    "reasoning": (
                        f"Facility is listed on the Bellhaven website but the CRM has it "
                        f"under {target.get('parent_name') or 'no parent'}."
                    ),
                }),
            })

        # ---- stale field corrections ----------------------------------------
        diff = match.field_diff(location, target)
        if diff:
            proposals.append({
                "type": "field_update",
                "title": f"Update {', '.join(diff)} on {target['name']}",
                "key": state.proposal_key("field_update", target["account_id"], diff.keys()),
                "account_id": target["account_id"],
                "site_slug": location["slug"],
                "payload": {"account_id": target["account_id"], "fields": dict(diff)},
                "evidence": _evidence(location, result, {
                    "current": _account_snapshot(target),
                    "changes": [
                        {"field": f, "from": target.get(_crm_key(f)), "to": v}
                        for f, v in diff.items()
                    ],
                    "reasoning": "Website is the system of record for name, address and care offering.",
                }),
            })

    # ---- Bellhaven accounts that no longer appear on the website -------------
    for account in live:
        if account.get("parent_id") != BELLHAVEN_PARENT_ID:
            continue
        if account["account_id"] in matched_ids:
            continue
        if account.get("status") == "Inactive":
            continue

        same_address = [
            other for other in accounts
            if other["account_id"] != account["account_id"]
            and normalize_street(other.get("billing_street"))
            and normalize_street(other.get("billing_street")) == normalize_street(account.get("billing_street"))
            and normalize_zip(other.get("billing_zip")) == normalize_zip(account.get("billing_zip"))
        ]
        successor = next(
            (o for o in same_address if o.get("parent_id") != BELLHAVEN_PARENT_ID and o.get("parent_name")),
            None,
        )

        if successor:
            reasoning = (
                f"Not listed on the Bellhaven website, and {successor['name']} sits at the "
                f"same address under {successor['parent_name']} -- consistent with the "
                f"facility having been sold rather than duplicated."
            )
            note = (
                f"{TAG} No longer listed on the Bellhaven website. {successor['name']} "
                f"({successor['account_id']}) is recorded at the same address under "
                f"{successor['parent_name']}, suggesting a divestiture. Retained (not "
                f"merged) -- different owner, and lifetime revenue "
                f"${account.get('lifetime_revenue') or 0:,} / outstanding AR "
                f"${account.get('outstanding_ar') or 0:,}. Sales to confirm ownership."
            )
        else:
            reasoning = "Parented to Bellhaven in the CRM but absent from the Bellhaven website."
            note = (
                f"{TAG} No longer listed on the Bellhaven website. Could be closed, sold or "
                f"simply unpublished -- absence from the site is not by itself proof of "
                f"divestiture, so this is flagged for confirmation rather than deactivated."
            )

        proposals.append({
            "type": "off_website",
            "title": f"Flag {account['name']} -- not on website",
            "key": state.proposal_key("off_website", account["account_id"], ["status", "note"]),
            "account_id": account["account_id"],
            "site_slug": None,
            "payload": {
                "account_id": account["account_id"],
                "fields": {"status": "Needs Review", "note": note},
            },
            "evidence": {
                "current": _account_snapshot(account),
                "same_address_accounts": [_account_snapshot(o) for o in same_address],
                "reasoning": reasoning,
                "about_page": about_text,
                "tier": "reverse-check",
                "score": 0, "signals": [], "rejected_candidates": [],
            },
        })

    return proposals


def _crm_key(field):
    return field


def main():
    parser = argparse.ArgumentParser(description="Build the Bellhaven review queue (read-only).")
    parser.add_argument("--no-scrape", action="store_true", help="reuse data/locations.json")
    args = parser.parse_args()

    if args.no_scrape and LOCATIONS_JSON.exists():
        locations = json.loads(LOCATIONS_JSON.read_text(encoding="utf-8"))
        print(f"loaded {len(locations)} locations from cache")
    else:
        locations = scrape.scrape()
        print(f"scraped {len(locations)} locations")

    about_text = scrape.load_about()
    accounts = crm.list_accounts()
    print(f"read {len(accounts)} CRM accounts")

    proposals = build_proposals(locations, accounts, about_text)

    conn = state.connect()
    conn.execute("INSERT INTO runs (started_at) VALUES (?)", (state.now(),))
    tally = {"new": 0, "refreshed": 0, "skipped-decided": 0}
    seen = set()
    for proposal in proposals:
        seen.add(proposal["key"])
        tally[state.upsert(conn, proposal)] += 1
    stale = state.mark_stale(conn, seen)
    conn.execute(
        "UPDATE runs SET finished_at = ?, summary = ? WHERE id = (SELECT MAX(id) FROM runs)",
        (state.now(), json.dumps({**tally, "stale": stale})),
    )
    conn.commit()

    by_type = {}
    for proposal in proposals:
        by_type[proposal["type"]] = by_type.get(proposal["type"], 0) + 1

    print(f"\nproposals computed: {len(proposals)}")
    for kind, count in sorted(by_type.items()):
        print(f"  {kind:18} {count}")
    print(f"\nledger: {tally['new']} new, {tally['refreshed']} refreshed, "
          f"{tally['skipped-decided']} already decided, {stale} stale")
    print("\nNothing has been written to the CRM. Review at: flask --app app.server run")
    return 0


if __name__ == "__main__":
    sys.exit(main())
