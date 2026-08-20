"""Execute an approved proposal against the CRM.

Reachable only from the approve route in `app/server.py`. Every write in the
project passes through here, and every one of them is preceded by a human
clicking Approve on a specific proposal.
"""
import json

from pipeline import crm, state
from pipeline.normalize import normalize_street, normalize_zip

# Types whose payload is a straight field patch on one account.
PATCH_TYPES = {"field_update", "reparent", "duplicate", "ambiguous_match", "off_website"}


def _merge_note(account_id, fields):
    """Append to an existing note rather than destroying reviewer history."""
    if "note" not in fields:
        return fields
    existing = (crm.get_account(account_id).get("note") or "").strip()
    if existing and fields["note"] not in existing:
        fields = dict(fields)
        fields["note"] = f"{existing}\n{fields['note']}"
    return fields


def _find_existing_at_address(fields, exclude=()):
    """Guard against creating a second account for an address that now has one.

    `exclude` skips accounts we already know about -- for a CHOW the new
    account shares the old one's address, so the old record must not be
    mistaken for an already-created successor.
    """
    street = normalize_street(fields.get("billing_street"))
    if not street:
        return None
    zipcode = normalize_zip(fields.get("billing_zip"))
    for account in crm.list_accounts():
        if account["account_id"] in exclude:
            continue
        if (normalize_street(account.get("billing_street")) == street
                and normalize_zip(account.get("billing_zip")) == zipcode):
            return account
    return None


def _remember_partial(conn, key, result):
    """Persist a half-finished CHOW so a retry resumes instead of re-creating."""
    conn.execute(
        "UPDATE proposals SET result_json = ? WHERE key = ?", (json.dumps(result), key)
    )
    conn.commit()


def apply_proposal(conn, proposal):
    """Perform the writes for one proposal. Returns a result dict.

    Raises on failure so the caller can record the proposal as failed and show
    the reviewer what went wrong.
    """
    kind = proposal["type"]
    payload = json.loads(proposal["payload_json"])
    previous = json.loads(proposal["result_json"]) if proposal.get("result_json") else {}

    if kind in PATCH_TYPES:
        account_id = payload["account_id"]
        fields = _merge_note(account_id, payload["fields"])
        updated = crm.update_account(account_id, fields)
        return {"action": "patch", "account_id": account_id,
                "fields": fields, "account": updated}

    if kind == "create":
        fields = payload["fields"]
        existing = _find_existing_at_address(fields)
        if existing:
            # Someone (or a previous partial run) already created it.
            state.record_resolution(conn, proposal["site_slug"], existing["account_id"], "existing")
            return {"action": "create-skipped", "account_id": existing["account_id"],
                    "reason": f"account already exists at this address: {existing['name']}",
                    "account": existing}
        created = crm.create_account(fields)
        state.record_resolution(conn, proposal["site_slug"], created["account_id"], "created")
        return {"action": "create", "account_id": created["account_id"], "account": created}

    if kind == "chow":
        old_id = payload["old_account_id"]
        # Resume a partially-applied CHOW instead of creating a second account.
        new_id = previous.get("new_account_id")
        if new_id:
            new_account = crm.get_account(new_id)
        else:
            existing = _find_existing_at_address(
                payload["new_account_fields"], exclude={old_id}
            )
            if existing:
                new_account = existing
                new_id = existing["account_id"]
            else:
                new_account = crm.create_account(payload["new_account_fields"])
                new_id = new_account["account_id"]
                # Record the new id before the second call. If the PATCH below
                # fails, the retry resumes from here rather than creating again.
                _remember_partial(conn, proposal["key"], {
                    "action": "chow-partial", "new_account_id": new_id,
                    "old_account_id": old_id,
                })

        # Link the old account forward. Its parent, revenue and AR are untouched.
        old_fields = _merge_note(old_id, {
            "chow_current_account": new_id,
            "note": payload["old_account_note"],
        })
        old_account = crm.update_account(old_id, old_fields)
        if proposal.get("site_slug"):
            state.record_resolution(conn, proposal["site_slug"], new_id, "chow")
        return {"action": "chow", "new_account_id": new_id, "old_account_id": old_id,
                "new_account": new_account, "old_account": old_account}

    raise ValueError(f"unknown proposal type: {kind}")


def describe_calls(proposal):
    """Human-readable preview of the exact API calls Approve will fire."""
    kind = proposal["type"]
    payload = json.loads(proposal["payload_json"])

    if kind in PATCH_TYPES:
        return [{
            "method": "PATCH",
            "path": f"/api/v1/accounts/{payload['account_id']}",
            "body": payload["fields"],
        }]
    if kind == "create":
        return [{"method": "POST", "path": "/api/v1/accounts", "body": payload["fields"]}]
    if kind == "chow":
        return [
            {"method": "POST", "path": "/api/v1/accounts",
             "body": payload["new_account_fields"]},
            {"method": "PATCH", "path": f"/api/v1/accounts/{payload['old_account_id']}",
             "body": {"chow_current_account": "<id of the account created above>",
                      "note": payload["old_account_note"]}},
        ]
    return []
