# Writeup

## Matching approach

I started by reading the data before writing any code, and that changed the
design. Two things mattered most:

**The `/about` page is the key evidence.** It states that Bellhaven absorbed
Harborview Care Group in 2025 and select Cedar Trail communities in 2026. That
single paragraph explains nearly every wrong-parent and duplicate case in the
CRM, so I scrape it and attach it to those proposals as corroborating evidence.

**Names are the least reliable field.** The CRM contains an `Amberly Manor` in
Colorado Springs under a different operator while the website lists an
`Amberly Manor` in Hudson OH — a 1.00 name match and a different facility. It
also contains `Bellhaven of New Carlisle` (OH) while the website lists
`Bellhaven of Carlisle` (PA), 0.91 similar and genuinely different. Meanwhile
five real matches share an address and nothing else, because the facility was
rebranded after acquisition: `Riverbend Manor Care Center` is
`Bellhaven of Chagrin Falls`.

So matching is additive scoring over normalized fields, with address and phone
as the identity signals and name only corroborating: street 50, phone 35, rare
name token 15, ZIP and city 10 each, name similarity 20/8. Confident at ≥60,
review at 35–59. Two vetoes do the real work — a state mismatch caps the score
below the review tier, and a street mismatch without a phone match caps it
below confident. Name tokens are weighted by how rare they are across the CRM,
so `bellhaven` (thirty-odd accounts) counts for nothing while `union` or
`kettering` survive a rebrand. No LLM in the pipeline; it is deterministic and
the score decomposition is shown to the reviewer.

Duplicates are found by clustering accounts on normalized street + ZIP, but
only for clusters that correspond to a live website location. That distinction
matters: `Bellhaven of Sandusky` shares an address with
`Millstone Care of Sandusky` under a different parent and is absent from the
website. That is a divestiture, not a duplicate, and merging them would have
been wrong. Survivor selection prefers an existing Bellhaven parent, then
billing history, then name proximity to the website.

**The billing SOP** is decided in one function, `match.needs_chow()`. Two
accounts hit it — Marietta ($51,250 revenue / $3,800 AR) and Tiffin ($84,000 /
$12,400) — and got new accounts under Bellhaven with `chow_current_account`
set on the originals, which kept their parent, revenue, AR and status
untouched. Two others looked similar but had zero AR (Lima) or zero revenue
(Zanesville) and were re-parented directly. `verify.py` asserts that no
re-parent proposal ever targets an account that fails the CHOW test.

Where the evidence genuinely supports two readings, the pipeline says so rather
than guessing. `Bellhaven at Union Square` (118 Union Square Dr) versus the
CRM's `Union Square Senior Living` (240 Market St, under a competitor parent,
same city and ZIP) is flagged `Needs Review` with both readings in the note.
It is the one website location without a Bellhaven account, deliberately.

## Result

30 proposals, all reviewed and approved: 2 CHOW pairs, 3 re-parents, 6
duplicates deactivated, 3 accounts created, 12 field corrections, 4 flagged for
human confirmation. 25 existing accounts modified, 5 created; accounts under
Bellhaven went from 29 to 37; 33 of 34 website locations now have exactly one
active Bellhaven account.

## How I used AI tools

I used Claude Code throughout, but front-loaded the exploration myself: I had
it pull the full account list and every community page and characterize the
data before proposing an architecture. Planning against the real 121 accounts
rather than the prose description is what surfaced the traps above; a design
written from the brief alone would have matched on name and quietly corrupted
the Amberly and Carlisle records.

The check I found most valuable was writing `verify.py` to assert the specific
edge cases against a frozen fixture, rather than eyeballing output. It caught a
real bug in my own logic: a CHOW deliberately creates two accounts at one
address, so the second daily run clustered the preserved original with its own
successor and proposed deactivating the account the SOP exists to protect. The
fix — accounts already settled by an approved decision leave the live matching
pool — is now asserted by a test that replays an applied run back through the
matcher.

I also kept the model away from the judgment calls. Which duplicate survives,
whether an absent facility is closed or sold, and how to treat Union Square are
decisions with real consequences, so the pipeline surfaces evidence and a
recommendation and a human decides.

## What I'd build next

1. **Proper change detection on the site.** Right now a re-run re-scrapes and
   re-derives everything. Storing a content hash per community page would make
   the daily job cheap and let it report *what changed today* rather than what
   is currently wrong.
2. **Confidence calibration from reviewer decisions.** The ledger already
   records every approve and reject with the score that produced it. That is
   the training signal for tuning the thresholds instead of my hand-picked 60
   and 35 — and for reporting precision per proposal type.
3. **A second source for ownership.** The website is the only evidence for
   "who owns this now". CMS provider enrollment data publishes ownership
   changes for skilled nursing facilities and would independently confirm the
   CHOW cases, which are the expensive ones to get wrong.
4. **Contact handling.** The API exposes `/contacts`, which I did not touch.
   When a facility is re-parented or superseded by a CHOW, its contacts
   probably need to move or be re-pointed too.
5. **Alerting on scrape shape.** There is a guard that refuses to proceed if
   the location count drops sharply, but it fails the run rather than telling
   anyone. A daily job needs to page someone when the site markup changes.
