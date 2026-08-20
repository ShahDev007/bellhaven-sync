# Bellhaven CRM Sync

Keeps CRM account ownership in step with the Bellhaven Senior Living website:
scrapes every published community, matches it to a CRM account, and proposes
corrections. **Nothing reaches the CRM until a human approves it in the review app.**

## Setup

```bash
pip install -r requirements.txt
export CRM_TOKEN=bh_...        # Windows: $env:CRM_TOKEN = "bh_..."
```

## Run

```bash
python -m pipeline.propose            # scrape + match + build the review queue (read-only)
flask --app app.server run            # review at http://127.0.0.1:5000
python verify.py                      # matcher regression checks
```

`python -m pipeline.propose --no-scrape` reuses `data/locations.json` instead of
re-fetching the site.

## How it works

```
website ──scrape.py──> locations.json ─┐
                                       ├─ match.py ──> propose.py ──> data/state.sqlite
CRM API ──crm.py────> accounts ────────┘                                     │
                                                                             │
                                        app/server.py  ◄── reviewer approves ─┘
                                              │
                                        app/apply.py ──> CRM writes
```

| File | Role |
|---|---|
| `pipeline/scrape.py` | Walks `/communities`, parses each detail page |
| `pipeline/normalize.py` | Street/phone/name normalization, care-type mapping |
| `pipeline/match.py` | Scoring, vetoes, duplicate clustering, survivor choice |
| `pipeline/propose.py` | Builds proposals. **Read-only** |
| `pipeline/state.py` | SQLite ledger of proposals and decisions |
| `app/server.py` | Review queue and detail pages |
| `app/apply.py` | The only code that writes to the CRM |
| `verify.py` | Regression checks over a frozen CRM fixture |

### Matching

Additive scoring, no LLM. Street and phone are the identity signals; city, ZIP
and name only corroborate.

| Signal | Points |
|---|---|
| normalized street exact | 50 |
| phone exact | 35 |
| rare name token shared | 15 |
| ZIP exact / city exact | 10 each |
| name similarity > 0.95 / > 0.80 | 20 / 8 |

Tiers: **≥60** confident · **35–59** review · **<35** no match.

Two vetoes stop confident-looking nonsense:

- **State mismatch** caps the score below the review tier. Without it, the
  website's `Amberly Manor` (Hudson OH) matches an unrelated `Amberly Manor`
  in Colorado Springs, and `Bellhaven of Carlisle` (PA) matches
  `Bellhaven of New Carlisle` (OH) at 0.91 name similarity.
- **Street mismatch** without a phone match caps below the confident tier.

Name tokens are weighted by rarity across the CRM: `bellhaven` appears in
thirty-odd account names and identifies nothing, while `union` or `kettering`
appear once or twice and survive a rebrand.

### Proposal types

| Type | Meaning | Write |
|---|---|---|
| `field_update` | Name/address/care type is stale | `PATCH` those fields |
| `reparent` | Wrong parent, SOP allows a direct move | `PATCH parent_id` |
| `chow` | Wrong parent, but revenue **and** AR are non-zero | `POST` successor, `PATCH chow_current_account` on the original |
| `duplicate` | Loser in an address cluster | `PATCH duplicate_of_account` + `Inactive` |
| `create` | On the website, absent from the CRM | `POST` |
| `ambiguous_match` | Evidence supports more than one reading | `PATCH status='Needs Review'` + note |
| `off_website` | Under Bellhaven in the CRM, not on the site | `PATCH status='Needs Review'` + note |

### The billing SOP

An account moving to a new parent is checked before anything is proposed. If
`lifetime_revenue > 0` **and** `outstanding_ar > 0`, the account is never
re-parented. Instead a new account is created under the correct parent and
`chow_current_account` on the original points at it; the original keeps its
parent, revenue, AR and status exactly as they were. Otherwise the existing
account is re-parented directly. `match.needs_chow()` is the single place this
branch is decided, and `verify.py` asserts that no re-parent proposal ever
targets an account that fails it.

## Running daily

`.github/workflows/daily.yml` runs at `0 11 * * *` (07:00 ET) and calls
`propose.py` only — the scheduled job refreshes the queue and never writes, so
the approval rule holds on a schedule too. The ledger is cached between runs
because it carries the decisions.

Local equivalent:

```cron
0 7 * * * cd /path/to/bellhaven-sync && CRM_TOKEN=bh_... python -m pipeline.propose
```

### Why re-runs are safe

Each proposal has a **stable key**: a hash of its type, its subject, and the
field names it touches — deliberately excluding the proposed values, so a
recomputed change lands on the same ledger row.

- Approved or rejected → skipped, never re-queued.
- Pending → refreshed in place.
- No longer computed → marked `stale` and dropped from the queue.

Three further guards, because a stable key alone is not enough:

1. Accounts already settled — CHOW predecessors and records marked
   `duplicate_of_account` — leave the live matching pool. A CHOW intentionally
   leaves two accounts at one address, and without this the next run reads that
   pair as a duplicate and proposes deactivating the account the SOP just
   preserved.
2. Before any `POST`, `apply.py` re-checks for an existing account at the same
   normalized address.
3. A CHOW records its new account id between the `POST` and the `PATCH`, so a
   failure halfway resumes instead of creating a second account.

`verify.py` replays an applied run back through the matcher and asserts the
second pass produces only the flags that are inherently unresolved.

## Reviewing

The queue groups proposals by type. Each detail page shows the website record
beside the CRM record, the signals and scores behind the match, the candidates
that were rejected and why, the SOP verdict where one applies, and the exact
API calls Approve will fire.

Bulk approval is available only for `field_update` and `off_website`. The
irreversible types — CHOW, duplicate, create — must be opened individually.
