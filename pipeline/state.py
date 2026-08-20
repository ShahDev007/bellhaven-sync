"""SQLite ledger of proposals and the decisions made about them.

This is what makes daily re-runs safe: a proposal's identity is stable across
runs, so anything already approved or rejected is never queued a second time.
"""
import hashlib
import json
import sqlite3
from datetime import datetime, timezone

from config import STATE_DB

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    key            TEXT PRIMARY KEY,
    type           TEXT NOT NULL,
    title          TEXT NOT NULL,
    account_id     TEXT,
    site_slug      TEXT,
    payload_json   TEXT NOT NULL,
    evidence_json  TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending',
    decided_at     TEXT,
    decided_by     TEXT,
    decision_note  TEXT,
    result_json    TEXT,
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL
);

-- Maps a website location to the CRM account it resolved to, so a location
-- whose account we created yesterday is recognised as matched today.
CREATE TABLE IF NOT EXISTS resolutions (
    site_slug   TEXT PRIMARY KEY,
    account_id  TEXT NOT NULL,
    source      TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    summary     TEXT
);
"""

DECIDED = ("approved", "rejected")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect():
    conn = sqlite3.connect(STATE_DB)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def proposal_key(kind, subject, fields):
    """Stable identity for a proposal.

    Deliberately excludes the proposed *values* -- only the change type, its
    subject and which fields it touches. A re-run that computes the same
    change lands on the same row, so a decision sticks.
    """
    payload = f"{kind}|{subject}|{','.join(sorted(fields))}"
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def upsert(conn, proposal):
    """Insert a new proposal, or refresh a pending one. Decided rows are left alone."""
    existing = conn.execute(
        "SELECT status FROM proposals WHERE key = ?", (proposal["key"],)
    ).fetchone()

    if existing:
        if existing["status"] in DECIDED:
            return "skipped-decided"
        conn.execute(
            """UPDATE proposals
               SET payload_json = ?, evidence_json = ?, title = ?, last_seen_at = ?,
                   status = 'pending'
               WHERE key = ?""",
            (json.dumps(proposal["payload"]), json.dumps(proposal["evidence"]),
             proposal["title"], now(), proposal["key"]),
        )
        return "refreshed"

    conn.execute(
        """INSERT INTO proposals
           (key, type, title, account_id, site_slug, payload_json, evidence_json,
            status, first_seen_at, last_seen_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
        (proposal["key"], proposal["type"], proposal["title"],
         proposal.get("account_id"), proposal.get("site_slug"),
         json.dumps(proposal["payload"]), json.dumps(proposal["evidence"]),
         now(), now()),
    )
    return "new"


def mark_stale(conn, seen_keys):
    """Pending proposals the current run no longer produces are no longer true."""
    rows = conn.execute("SELECT key FROM proposals WHERE status = 'pending'").fetchall()
    stale = [r["key"] for r in rows if r["key"] not in seen_keys]
    for key in stale:
        conn.execute("UPDATE proposals SET status = 'stale' WHERE key = ?", (key,))
    return len(stale)


def record_resolution(conn, site_slug, account_id, source):
    conn.execute(
        """INSERT INTO resolutions (site_slug, account_id, source, created_at)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(site_slug) DO UPDATE SET account_id = excluded.account_id,
                                                source = excluded.source""",
        (site_slug, account_id, source, now()),
    )


def get_resolutions(conn):
    return {r["site_slug"]: r["account_id"] for r in conn.execute("SELECT * FROM resolutions")}


def decide(conn, key, status, decided_by="reviewer", note=None, result=None):
    conn.execute(
        """UPDATE proposals
           SET status = ?, decided_at = ?, decided_by = ?, decision_note = ?, result_json = ?
           WHERE key = ?""",
        (status, now(), decided_by, note, json.dumps(result) if result else None, key),
    )
    conn.commit()


def load(conn, key):
    row = conn.execute("SELECT * FROM proposals WHERE key = ?", (key,)).fetchone()
    return dict(row) if row else None


def all_proposals(conn, status=None):
    if status:
        rows = conn.execute(
            "SELECT * FROM proposals WHERE status = ? ORDER BY type, title", (status,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM proposals ORDER BY type, title").fetchall()
    return [dict(r) for r in rows]


def counts(conn):
    rows = conn.execute(
        "SELECT status, COUNT(*) n FROM proposals GROUP BY status"
    ).fetchall()
    return {r["status"]: r["n"] for r in rows}
