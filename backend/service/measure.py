"""Measurement rigour: uncertainty ranges, the branded split, the holdout set, extra rates,
the classifier audit, the evidence export and the cost estimate of a live run.

Everything here is computed from the stored observations, so nothing has to be migrated.
"""
import csv
import io
import math
import os
import re

from ..config import ENGINES, MARKETS, RUNS_PER_CELL
from ..connectors import engines

VERDICTS = ("named", "cited", "absent")
FRAMINGS = ("positive", "neutral", "negative")
DEFAULT_COST = 0.03   # US dollars per live call: a placeholder until set from the provider's price list


def wilson(k, n, z=1.96):
    """95% Wilson range for k of n, in percent. It treats each observation as independent;
    repeated runs of one question are not fully independent, so the true range is a little wider."""
    if not n:
        return None
    p, d = k / n, 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(100 * max(0.0, centre - half), 1), round(100 * min(1.0, centre + half), 1)]


def rate(probes, test=lambda p: p["status"] == "named"):
    k, n = sum(1 for p in probes if test(p)), len(probes)
    return {"pct": round(100 * k / n, 1) if n else None, "range": wilson(k, n), "k": k, "n": n}


def kind(client, q):
    """A question that names the brand is branded: it measures how the brand is described, not
    whether a buyer who has not heard of it would find it."""
    low = q["text"].lower()
    return "branded" if any(re.search(r"\b" + re.escape(a.lower()) + r"\b", low)
                            for a in client["aliases"]) else "non-branded"


def split(client, probes):
    kinds = {q["id"]: kind(client, q) for q in client["questions"]}
    out = {}
    for name in ("non-branded", "branded"):
        ids = [qid for qid, k in kinds.items() if k == name]
        out[name] = {**rate([p for p in probes if kinds.get(p["q"]) == name]), "questions": len(ids)}
    return out


def holdout(client, now, before):
    """The held-out questions against the ones being worked on, this week and last. If both
    groups move together, the movement is not the content work."""
    held = {q["id"] for q in client["questions"] if q.get("holdout")}
    out = {"questions": len(held)}
    for name, ids in (("held_out", held), ("worked", {q["id"] for q in client["questions"]} - held)):
        cur = rate([p for p in now if p["q"] in ids])
        prev = rate([p for p in before if p["q"] in ids])
        both = cur["pct"] is not None and prev["pct"] is not None
        out[name] = {**cur, "previous": prev["pct"], "change": round(cur["pct"] - prev["pct"], 1) if both else None}
    return out


def metrics(client, probes):
    """Rates beyond the headline. Recommendation and citation need the answer text, so they are
    taken over the answers that have it."""
    with_text = [p for p in probes if "text" in p]
    return {"mention": rate(probes),
            "recommendation": rate(with_text, lambda p: p["status"] == "named" and p.get("rank") is not None),
            "top3": rate(with_text, lambda p: p["status"] == "named" and (p.get("rank") or 99) <= 3),
            "citation": rate(with_text, lambda p: any(engines.is_own(client, c) for c in p.get("citations") or [])),
            "note": "Mention: the brand is named. Recommendation: named as one of the numbered options the "
                    "answer puts forward, not only in passing. Top three: named in the first three of a numbered list. "
                    "Citation: the brand's own site is among the sources, named or not."}


def reading(score, delta, first, rng, hold, now, before, set_changes):
    """What this week's numbers do and do not show, in plain sentences. It compares and warns; it
    never says what caused a change."""
    if score is None:
        return []
    if first:
        return ["This is the first measurement, so it is the baseline. There is no change to read yet."]
    out = []
    half = (rng[1] - rng[0]) / 2 if rng else 0
    if abs(delta) <= half:
        out.append(f"The change of {delta:+.0f} points is inside the 95% range of this week's score "
                   f"({rng[0]:.0f} to {rng[1]:.0f}%), so it may be sampling noise and not a real move.")
    else:
        out.append(f"The change of {delta:+.0f} points is larger than the 95% range allows for "
                   f"({rng[0]:.0f} to {rng[1]:.0f}%), so it is unlikely to be sampling noise alone.")
    w, h = hold["worked"]["change"], hold["held_out"]["change"]
    if hold["questions"] and w is not None and h is not None:
        out.append(f"Questions being worked on moved {w:+.0f} points and held-out questions {h:+.0f}. "
                   f"At most the difference of {w - h:+.0f} points can be put down to the content work, "
                   "and that is a comparison, not proof of cause.")
    elif not hold["questions"]:
        out.append("No questions are held out, so a change cannot be separated from what the engines did on their own.")
    models = lambda rows: {(p["engine"], p["model"]) for p in rows if p.get("mode") == "live" and p.get("model")}
    swapped = sorted({e for e, _ in models(now) ^ models(before)} & {e for e, _ in models(before)})
    if swapped:
        out.append("An engine's model changed since last week (" + ", ".join(swapped) + "), so some movement may come from the engine.")
    if set_changes:
        out.append(f"The question set changed before this run ({set_changes} change(s)), so this week and last are not like for like.")
    return out


def pkey(p):
    return (p["q"], p["engine"], p["market"], p["run"])


def review_queue(probes, reviews, week, limit=12):
    """A random sample of this week's answers that nobody has checked yet. The order is fixed by a
    hash, not by how doubtful the answer looks, so the accuracy figures are not skewed."""
    done = {(r["q"], r["engine"], r["market"], r["run"]) for r in reviews if r["week"] == week}
    todo = [p for p in probes if "text" in p and pkey(p) not in done]
    todo.sort(key=lambda p: engines._unit("review", week, *pkey(p)))
    return [{"q": p["q"], "engine": p["engine"], "market": p["market"], "run": p["run"], "machine": p["status"],
             "rank": p.get("rank"), "text": p["text"], "citations": p.get("citations") or [],
             "doubtful": confidence(p) == "low"}
            for p in todo[:limit]]


def accuracy(reviews):
    """How the classifier compares with people, over every answer a person has checked."""
    n = len(reviews)
    agree = sum(r["machine"] == r["human"] for r in reviews)
    tp = sum(r["machine"] == "named" and r["human"] == "named" for r in reviews)
    fp = sum(r["machine"] == "named" and r["human"] != "named" for r in reviews)
    fn = sum(r["machine"] != "named" and r["human"] == "named" for r in reviews)
    facts = [r for r in reviews if r.get("accurate") is not None]
    framed = [r for r in reviews if r.get("framing")]

    def pct(a, b):
        return round(100 * a / b, 1) if b else None
    return {"reviewed": n, "agreement": pct(agree, n), "agreement_range": wilson(agree, n),
            "precision": pct(tp, tp + fp), "recall": pct(tp, tp + fn),
            "factual": {"checked": len(facts), "accurate": pct(sum(bool(r["accurate"]) for r in facts), len(facts))},
            "framing": {f: sum(r["framing"] == f for r in framed) for f in FRAMINGS},
            "note": "Precision: of the answers the classifier called named, the share a person agreed with. "
                    "Recall: of the answers a person called named, the share the classifier caught. "
                    "A person's verdict is recorded beside the classifier's and does not change the score."}


def cost_per_call(engine_id):
    try:
        return max(float(os.environ.get("AEO_COST_" + engine_id.upper(), DEFAULT_COST)), 0.0)
    except ValueError:
        return DEFAULT_COST


def budget_cap():
    try:
        return float(os.environ["AEO_RUN_BUDGET_USD"])
    except (KeyError, ValueError):
        return None


def run_cost(client, probes=None):
    """Estimated spend of a weekly run on live engines. Simulated answers cost nothing."""
    live = engines.engines_for(client) if client.get("live_only") else []
    per_engine = len(client["questions"]) * len(MARKETS) * RUNS_PER_CELL
    planned = sum(per_engine * cost_per_call(e["id"]) for e in live)
    spent = sum(cost_per_call(p["engine"]) for p in probes or [] if p.get("mode") == "live")
    answered = sum(1 for p in probes or [] if p.get("mode") == "live")
    return {"planned": round(planned, 2), "last_run": round(spent, 2), "cap": budget_cap(),
            "per_answer": round(spent / answered, 3) if answered else None,
            "per_call": {e["id"]: cost_per_call(e["id"]) for e in live},
            "note": "An estimate: calls times a price per call that you set per engine (AEO_COST_<ENGINE>, "
                    f"default ${DEFAULT_COST:.2f}). It is not read from the provider's bill."}


def confidence(p):
    """How sure the classifier is. Cited-only, and named without a place in a list, are the cases
    it most often gets wrong, so those are marked low and are worth a person's look."""
    return "low" if p["status"] == "cited" or (p["status"] == "named" and p.get("rank") is None) else "high"


def surface(p):
    """Which product surface answered: the engine's name alone does not say whether it searched."""
    if p.get("mode") != "live":
        return "simulated"
    return "API, web search on" if p.get("searched") else "API, web search off"


EXPORT_COLUMNS = ["client", "week", "question_id", "question", "kind", "holdout", "persona", "stage", "engine",
                  "market", "run", "status", "rank", "parser_confidence", "mode", "surface", "searched", "model", "prompt_version",
                  "parser_version", "observed_at", "competitors", "citations", "human_verdict", "answer"]


def _safe(value):
    """A cell that starts with a formula character is prefixed, so a spreadsheet shows it as text."""
    text = "" if value is None else str(value)
    return "'" + text if text and text[0] in "=+-@\t\r" else text


def export_csv(client, week, probes, reviews):
    qmeta = {q["id"]: q for q in client["questions"]}
    names = {e["id"]: e["name"] for e in ENGINES}
    human = {(r["q"], r["engine"], r["market"], r["run"]): r["human"] for r in reviews if r["week"] == week}
    buf = io.StringIO()
    out = csv.writer(buf, lineterminator="\n")
    out.writerow(EXPORT_COLUMNS)
    for p in probes:
        q = qmeta.get(p["q"]) or {}
        out.writerow([_safe(x) for x in (
            client["name"], week, p["q"], q.get("text"), kind(client, q) if q else "", bool(q.get("holdout")),
            q.get("persona"), q.get("stage"), names.get(p["engine"], p["engine"]), p["market"], p["run"],
            p["status"], p.get("rank"), confidence(p), p.get("mode"), surface(p), p.get("searched"), p.get("model"), p.get("prompt"),
            p.get("parser"), p.get("at"), "; ".join(p.get("competitors") or []),
            "; ".join(p.get("citations") or []), human.get(pkey(p)), p.get("text"))])
    return buf.getvalue()
