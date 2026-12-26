"""Pilot scorecard: the delivery, measurement, visibility, optimisation and pipeline figures a
pilot is judged on, each with how many items it rests on. Commercial figures (revenue, margin,
hours) are not held in this system and are left out. A figure with nothing behind it is None."""
import time

from . import measure


def _pct(a, b):
    return round(100 * a / b, 1) if b else None


def _row(group, name, value, unit="%", n=None, note=""):
    return {"group": group, "name": name, "value": value, "unit": unit, "n": n, "note": note}


def overdue(task, today=None):
    today = today or time.strftime("%Y-%m-%d")
    return bool(task.get("due")) and task["status"] in ("open", "in progress") and task["due"] < today


def backlog_summary(tasks):
    closed = [t for t in tasks if t["status"] == "done"]
    dated = [t for t in closed if t.get("due") and t.get("done_at")]
    on_time = sum(time.strftime("%Y-%m-%d", time.localtime(t["done_at"])) <= t["due"] for t in dated)
    return {"open": sum(t["status"] == "open" for t in tasks),
            "in_progress": sum(t["status"] == "in progress" for t in tasks),
            "done": len(closed), "dropped": sum(t["status"] == "dropped" for t in tasks),
            "overdue": sum(overdue(t) for t in tasks), "unowned": sum(not t.get("owner") and t["status"] in ("open", "in progress") for t in tasks),
            "on_time": _pct(on_time, len(dated)), "on_time_n": len(dated)}


def lead_overdue(lead, sla_hours, now=None):
    """A qualified lead that sales has not answered within the agreed time."""
    now = now or time.time()
    return (lead["outcome"] == "qualified" and not (lead.get("sales") or {}).get("status")
            and bool(lead.get("created")) and now - lead["created"] > sla_hours * 3600)


def build(client, probes, planned, missed, reviews, holdout, cost, tasks, check, briefs, leads, conversations, sla_hours):
    m, acc, back = measure.metrics(client, probes), measure.accuracy(reviews), backlog_summary(tasks)
    with_text = sum("text" in p for p in probes)
    qualified = [x for x in leads if x["outcome"] == "qualified"]
    decided = len(leads)
    sales = [(x.get("sales") or {}) for x in qualified]
    answered = [s for s in sales if s.get("status")]
    reached = lambda *names: sum(any(h["status"] in names for h in s.get("history") or []) for s in sales)
    emails = [x["lead"].get("email", "").lower() for x in qualified if x["lead"].get("email")]
    synced = sum((x.get("crm") or {}).get("mode") in ("live", "dry-run", "duplicate") for x in qualified)
    seen = [x["lead"].get("attribution", {}).get("basis") for x in qualified]
    held = holdout["held_out"]["change"] if holdout["questions"] else None
    rows = [
        _row("Delivery", "Backlog tasks finished on time", back["on_time"], n=back["on_time_n"], note="Of finished tasks that had a due date."),
        _row("Delivery", "Backlog tasks open", back["open"] + back["in_progress"], "count"),
        _row("Delivery", "Backlog tasks overdue", back["overdue"], "count"),
        _row("Measurement", "Run completion", _pct(len(probes), planned) if planned else None, n=planned,
             note=f"Answers recorded of calls planned this week; {len(missed)} call(s) returned nothing."),
        _row("Measurement", "Observations with the raw answer kept", _pct(with_text, len(probes)), n=len(probes)),
        _row("Measurement", "Classifier precision on the audited sample", acc["precision"], n=acc["reviewed"]),
        _row("Measurement", "Classifier recall on the audited sample", acc["recall"], n=acc["reviewed"]),
        _row("Measurement", "Cost per answer", cost.get("per_answer"), "usd", note="An estimate from the price per call that was set; nothing for simulated answers."),
        _row("Visibility", "Mention rate", m["mention"]["pct"], n=m["mention"]["n"], note=_range(m["mention"])),
        _row("Visibility", "Recommendation rate", m["recommendation"]["pct"], n=m["recommendation"]["n"], note=_range(m["recommendation"])),
        _row("Visibility", "Named in the first three", m["top3"]["pct"], n=m["top3"]["n"], note=_range(m["top3"])),
        _row("Visibility", "Own-site citation rate", m["citation"]["pct"], n=m["citation"]["n"], note=_range(m["citation"])),
        _row("Visibility", "Facts about the brand correct", acc["factual"]["accurate"], n=acc["factual"]["checked"], note="Of the answers a person checked."),
        _row("Optimisation", "Content actions shipped", sum(b["status"] in ("shipped", "verified") for b in briefs), "count"),
        _row("Optimisation", "Backlog tasks done", back["done"], "count"),
        _row("Optimisation", "Website check: faults open", check["summary"]["fail"] if check else None, "count",
             note=("An example check for a demo client." if check and check["mode"] != "live" else "") if check else "Not run yet."),
        _row("Optimisation", "Held-out questions, change on last week", held, "pts", n=holdout["questions"],
             note="Movement here is not the content work." if holdout["questions"] else "No questions are held out."),
        _row("Pipeline", "Conversations that reached a decision", _pct(decided, conversations), n=conversations),
        _row("Pipeline", "Qualified leads accepted by sales", _pct(sum(s["status"] != "rejected" for s in answered), len(answered)), n=len(answered)),
        _row("Pipeline", "Qualified leads delivered to the CRM", _pct(synced, len(qualified)), n=len(qualified), note="A dry run counts as delivered: no CRM sandbox is connected."),
        _row("Pipeline", "Duplicate contacts among qualified leads", _pct(len(emails) - len(set(emails)), len(emails)), n=len(emails)),
        _row("Pipeline", "Leads past the response time", sum(lead_overdue(x, sla_hours) for x in leads), "count", note=f"No answer from sales within {sla_hours} hours."),
        _row("Pipeline", "Meetings booked", reached("meeting"), "count"),
        _row("Pipeline", "Opportunities created", reached("opportunity", "won", "lost"), "count"),
        _row("Pipeline", "Qualified leads with an AI referral seen or reported", _pct(sum(b in ("observed", "self-reported") for b in seen), len(qualified)), n=len(qualified)),
    ]
    return {"rows": rows, "backlog": back,
            "note": "Each figure shows the number of items behind it. Routing time, consent rate and the commercial "
                    "figures (revenue, hours, margin) are not recorded by this system."}


def _range(r):
    return f"95% range {r['range'][0]:.0f} to {r['range'][1]:.0f}%" if r.get("range") else ""
