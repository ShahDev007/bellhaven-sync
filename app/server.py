"""Local review app.

Shows each proposed change with its supporting evidence. Approve executes the
writes; Reject records the decision and writes nothing. Both are final as far
as the daily pipeline is concerned -- a decided proposal is never re-queued.

    flask --app app.server run
"""
import json

from flask import Flask, redirect, render_template, request, url_for

from app import apply as apply_mod
from pipeline import state

app = Flask(__name__)

TYPE_ORDER = [
    "chow", "duplicate", "reparent", "create", "ambiguous_match",
    "off_website", "field_update",
]

TYPE_LABEL = {
    "chow": "Change of ownership (SOP)",
    "duplicate": "Duplicate accounts",
    "reparent": "Wrong parent",
    "create": "Missing from CRM",
    "ambiguous_match": "Needs human judgement",
    "off_website": "No longer on website",
    "field_update": "Stale field values",
}

TYPE_BLURB = {
    "chow": "Revenue history and outstanding AR are both non-zero, so the existing account is preserved and a new one is created under Bellhaven.",
    "duplicate": "Two or more accounts describe the same building. The loser is marked Inactive and pointed at the survivor.",
    "reparent": "Facility is on the Bellhaven website but sits under another parent. Safe to re-parent directly under the SOP.",
    "create": "Published on the Bellhaven website with no matching CRM account.",
    "ambiguous_match": "The evidence supports more than one reading. Flagged rather than guessed.",
    "off_website": "Parented to Bellhaven in the CRM but absent from the website.",
    "field_update": "The website is the system of record for name, address and care offering.",
}

# Types safe to approve in bulk. The irreversible ones are deliberately absent
# so a reviewer has to open each and look at the evidence.
BULK_SAFE = {"field_update", "off_website"}


def _decorate(row):
    row["payload"] = json.loads(row["payload_json"])
    row["evidence"] = json.loads(row["evidence_json"])
    row["result"] = json.loads(row["result_json"]) if row["result_json"] else None
    row["calls"] = apply_mod.describe_calls(row)
    row["label"] = TYPE_LABEL.get(row["type"], row["type"])
    return row


@app.route("/")
def queue():
    status = request.args.get("status", "pending")
    conn = state.connect()
    rows = [_decorate(r) for r in state.all_proposals(conn, None if status == "all" else status)]

    grouped = []
    for kind in TYPE_ORDER:
        # Key is "proposals", not "items" -- Jinja resolves `.items` to the
        # dict method and silently renders the wrong thing.
        matching = [r for r in rows if r["type"] == kind]
        if matching:
            grouped.append({
                "type": kind, "label": TYPE_LABEL[kind], "blurb": TYPE_BLURB[kind],
                "proposals": matching,
                "bulk_safe": kind in BULK_SAFE and status == "pending",
            })

    return render_template(
        "queue.html", grouped=grouped, counts=state.counts(conn),
        status=status, total=len(rows),
    )


@app.route("/proposal/<key>")
def proposal(key):
    conn = state.connect()
    row = state.load(conn, key)
    if not row:
        return "No such proposal", 404
    return render_template("proposal.html", p=_decorate(row), blurb=TYPE_BLURB.get(row["type"], ""))


@app.route("/proposal/<key>/approve", methods=["POST"])
def approve(key):
    conn = state.connect()
    row = state.load(conn, key)
    if not row:
        return "No such proposal", 404
    if row["status"] == "approved":
        return redirect(url_for("proposal", key=key))

    try:
        result = apply_mod.apply_proposal(conn, row)
    except Exception as exc:  # surfaced on the proposal page, not swallowed
        # Re-read: a partially applied CHOW records its new account id mid-flight.
        partial = state.load(conn, key)
        state.decide(conn, key, "failed", note=str(exc),
                     result=json.loads(partial["result_json"]) if partial["result_json"] else None)
        return redirect(url_for("proposal", key=key))

    state.decide(conn, key, "approved", note=request.form.get("note"), result=result)
    return redirect(request.form.get("next") or url_for("queue"))


@app.route("/proposal/<key>/reject", methods=["POST"])
def reject(key):
    conn = state.connect()
    if not state.load(conn, key):
        return "No such proposal", 404
    state.decide(conn, key, "rejected", note=request.form.get("note"))
    return redirect(request.form.get("next") or url_for("queue"))


@app.route("/approve-type/<kind>", methods=["POST"])
def approve_type(kind):
    """Bulk approve, restricted to the low-risk proposal types."""
    if kind not in BULK_SAFE:
        return "Bulk approval is not available for this type", 400
    conn = state.connect()
    for row in state.all_proposals(conn, "pending"):
        if row["type"] != kind:
            continue
        try:
            result = apply_mod.apply_proposal(conn, row)
            state.decide(conn, row["key"], "approved", note="bulk approved", result=result)
        except Exception as exc:
            state.decide(conn, row["key"], "failed", note=str(exc))
    return redirect(url_for("queue"))


@app.template_filter("money")
def money(value):
    try:
        return f"${int(value):,}"
    except (TypeError, ValueError):
        return "-"


@app.template_filter("pretty")
def pretty(value):
    return json.dumps(value, indent=2)


if __name__ == "__main__":
    app.run(debug=True, port=5000)
