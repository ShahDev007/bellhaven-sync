"""CRM API client.

This is the only module in the project that performs writes. `propose.py`
imports the read helpers exclusively; the write helpers are reachable solely
from `app/apply.py`, which in turn is only called by the approve route. That
chain is what enforces "nothing writes without approval".
"""
import time

import requests

from config import API_BASE, CRM_TOKEN

_HEADERS = {
    "Authorization": f"Bearer {CRM_TOKEN}",
    "Content-Type": "application/json",
}

# Fields the CRM exposes on an account. Used to validate write payloads so a
# typo'd key fails loudly here instead of being silently dropped by the API.
ACCOUNT_FIELDS = {
    "name", "parent_id", "billing_street", "billing_city", "billing_state",
    "billing_zip", "care_type", "status", "phone", "note",
    "chow_current_account", "duplicate_of_account",
}


class CRMError(RuntimeError):
    pass


def _request(method, path, **kwargs):
    """Issue a request with a small retry budget for transient failures."""
    if not CRM_TOKEN:
        raise CRMError(
            "CRM_TOKEN is not set. Export your API token before running:\n"
            "  export CRM_TOKEN=bh_...            (bash)\n"
            '  $env:CRM_TOKEN = "bh_..."          (PowerShell)'
        )
    url = f"{API_BASE}{path}"
    last_error = None
    for attempt in range(3):
        try:
            response = requests.request(
                method, url, headers=_HEADERS, timeout=30, **kwargs
            )
        except requests.RequestException as exc:
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
            continue

        if response.status_code < 400:
            return response.json() if response.content else {}
        # 4xx is a real problem with our payload -- do not burn retries on it.
        if response.status_code < 500:
            raise CRMError(f"{method} {path} -> {response.status_code}: {response.text[:400]}")
        last_error = CRMError(f"{method} {path} -> {response.status_code}")
        time.sleep(1.5 * (attempt + 1))

    raise CRMError(f"{method} {path} failed after retries: {last_error}")


# --- reads -------------------------------------------------------------------

def list_accounts():
    """Every account in the sandbox, following pagination to the end."""
    accounts, page = [], 1
    while True:
        payload = _request("GET", f"/accounts?page={page}&page_size=50")
        accounts.extend(payload.get("data", []))
        if len(accounts) >= payload.get("total", 0) or not payload.get("data"):
            break
        page += 1
    return accounts


def get_account(account_id):
    return _request("GET", f"/accounts/{account_id}")


# --- writes ------------------------------------------------------------------

def _validate(fields):
    unknown = set(fields) - ACCOUNT_FIELDS
    if unknown:
        raise CRMError(f"refusing to write unknown account fields: {sorted(unknown)}")


def update_account(account_id, fields):
    """PATCH an account, then read it back to confirm the change landed."""
    _validate(fields)
    _request("PATCH", f"/accounts/{account_id}", json=fields)
    return get_account(account_id)


def create_account(fields):
    """POST a new account and return the created record."""
    _validate(fields)
    created = _request("POST", "/accounts", json=fields)
    account_id = created.get("account_id")
    if not account_id:
        raise CRMError(f"create returned no account_id: {created}")
    return created
