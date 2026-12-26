"""Analysis over stored probes: competitor share, the source map, the five pillars and pipeline value.

Every function takes the data it needs and returns plain dictionaries, so the API and the client
report share one definition of each number.
"""
import re

from ..config import DEFAULT_DEAL, ENGINES, MARKETS, PILLARS, RUNS_PER_CELL, STAGES
from ..connectors import engines
from . import kpis

ENGINE_NAMES = {e["id"]: e["name"] for e in ENGINES}


def _pct(part, whole):
    return round(100 * part / whole) if whole else 0


def _rivals(client, probe):
    found = probe.get("competitors")
    return found if found is not None else engines.mentions(client, probe.get("text"))


def competitor_share(client, probes):
    """How often the brand and each listed competitor are named, over probes that hold answer text."""
    answered = [p for p in probes if p.get("text")]
    names = [client["name"]] + list(client["competitors"])

    def named(name, items):
        if name == client["name"]:
            return sum(p["status"] == "named" for p in items)
        return sum(name in _rivals(client, p) for p in items)

    overall = sorted(({"name": n, "brand": n == client["name"], "named": named(n, answered),
                       "pct": _pct(named(n, answered), len(answered))} for n in names),
                     key=lambda r: (-r["pct"], not r["brand"]))
    by_engine = []
    for e in ENGINES:
        items = [p for p in answered if p["engine"] == e["id"]]
        if items:
            by_engine.append({"engine": e["name"], "values": [_pct(named(n, items), len(items)) for n in names]})
    by_question = []
    for q in client["questions"]:
        items = [p for p in answered if p["q"] == q["id"]]
        if not items:
            continue
        scores = {n: _pct(named(n, items), len(items)) for n in names}
        leader = max(names, key=lambda n: (scores[n], n == client["name"]))
        by_question.append({"q": q["id"], "question": q["short"], "brand": scores[client["name"]],
                            "leader": leader, "leader_pct": scores[leader],
                            "gap": scores[leader] - scores[client["name"]]})
    by_question.sort(key=lambda r: -r["gap"])
    position = next(i for i, r in enumerate(overall) if r["brand"]) + 1 if answered else None
    return {"samples": len(answered), "names": names, "overall": overall, "by_engine": by_engine,
            "by_question": by_question, "position": position, "of": len(names)}


_domain = engines.domain_of


def source_map(client, probes):
    """Which sites the engines cite, and which of them appear where the brand is missing."""
    answered = [p for p in probes if p.get("text")]
    rows = {}
    for p in answered:
        for dom in {_domain(c) for c in p.get("citations") or [] if c}:
            row = rows.setdefault(dom, {"domain": dom, "own": engines.is_own(client, dom),
                                        "cited": 0, "with_brand": 0, "without_brand": 0, "engines": set()})
            row["cited"] += 1
            row["with_brand" if p["status"] == "named" else "without_brand"] += 1
            row["engines"].add(ENGINE_NAMES.get(p["engine"], p["engine"]))
    out = []
    for row in rows.values():
        out.append({**row, "engines": sorted(row["engines"]), "pct": _pct(row["cited"], len(answered)),
                    "brand_rate": _pct(row["with_brand"], row["cited"])})
    out.sort(key=lambda r: -r["cited"])
    # A placement target is a third-party site the engines lean on in answers that leave the brand out.
    targets = sorted((r for r in out if not r["own"] and r["without_brand"]),
                     key=lambda r: -r["without_brand"])[:5]
    with_sources = sum(bool(p.get("citations")) for p in answered)
    return {"samples": len(answered), "with_sources": with_sources, "sources": out[:20],
            "targets": [{"domain": r["domain"], "answers": r["without_brand"], "engines": r["engines"]}
                        for r in targets],
            # Counted per answer, so one that cites the main site and a subdomain counts once.
            "own_pct": _pct(sum(any(engines.is_own(client, c) for c in p.get("citations") or [] if c)
                                for p in answered), len(answered))}


def pillars(client, probes, briefs):
    """An indicative 0-100 score for each of the five pillars, from what the platform has measured.

    These are platform-side measures with stated bases, not the VSS scoring rubric: the weights are
    placeholders for VSS to replace.
    """
    questions = client["questions"]
    n_q = max(len(questions), 1)
    engine_ids = [e["id"] for e in engines.engines_for(client)]

    stages = len({q["stage"] for q in questions}) / len(STAGES)
    personas = min(1, len({q["persona"] for q in questions}) / 4)
    volume = min(1, len(questions) / 30)
    mapping = round(100 * (0.4 * stages + 0.3 * personas + 0.3 * volume))

    cells = {}
    for p in probes:
        cells.setdefault((p["q"], p["engine"]), []).append(p["status"] == "named")
    gaps = {key for key, hits in cells.items() if sum(hits) * 2 < len(hits)}
    live_briefs = [b for b in briefs if b["status"] in ("approved", "shipped", "verified")]
    covered = {(b["q"], b["engine"]) for b in live_briefs}
    # A gap that a brief has closed is no longer a gap this week, but it still counts as one that
    # was found and addressed; otherwise a successful fix would lower the score.
    found = gaps | covered
    content = _pct(len(covered), len(found)) if found else (100 if probes else 0)

    answered = [p for p in probes if p.get("text")]
    cited_own = sum(any(engines.is_own(client, c) for c in p.get("citations") or []) for p in answered)
    authority = _pct(cited_own, len(answered))

    published = {b["q"] for b in briefs if b["status"] in ("shipped", "verified")}
    schema = _pct(len(published), n_q)

    probed_q = len({p["q"] for p in probes})
    expected = n_q * len(engine_ids) * len(MARKETS) * RUNS_PER_CELL
    monitoring = round(70 * probed_q / n_q + 30 * min(1, len(probes) / expected)) if expected else 0

    scores = [mapping, content, authority, schema, monitoring]
    basis = [
        f"{len(questions)} questions across {len({q['persona'] for q in questions})} personas and "
        f"{len({q['stage'] for q in questions})} of {len(STAGES)} buying stages; 30 or more questions scores full volume",
        (f"{len(covered)} of {len(found)} gaps found have an approved or published answer-first brief"
         if found else ("No gaps found this week" if probes else "Nothing measured yet")),
        f"The brand's own site is cited in {cited_own} of {len(answered)} answers",
        f"Schema markup published through the platform for {len(published)} of {len(questions)} questions; "
        "existing site markup is not audited",
        f"{probed_q} of {len(questions)} questions probed this week on {len(engine_ids)} engine(s)",
    ]
    # With no answers recorded there is nothing to score: the overall figure is withheld.
    return {"overall": round(sum(scores) / len(scores)) if probes else None, "measured": bool(probes),
            "pillars": [{"name": n, "score": s, "basis": b} for n, s, b in zip(PILLARS, scores, basis)],
            "note": "Indicative platform measures. The weights are placeholders for the VSS scoring rubric."}


def pipeline(client, leads, conversations, sla_hours=24):
    """The AI sales pipeline as a funnel, with value at the client's own deal assumptions."""
    deal = {**DEFAULT_DEAL, **(client.get("deal") or {})}
    qualified = [x for x in leads if x["outcome"] == "qualified"]
    screened = [x for x in leads if x["outcome"] == "screened_out"]
    value = len(qualified) * deal["avg_value"]
    by_engine, basis = {}, {"observed": 0, "self-reported": 0, "demo": 0, "none": 0}
    late = sum(kpis.lead_overdue(x, sla_hours) for x in leads)
    for x in qualified:
        seen = x["lead"].get("attribution") or {}
        name = x["lead"].get("engine") or "Not from an AI engine"
        by_engine[name] = by_engine.get(name, 0) + 1
        basis[seen.get("basis") if seen.get("basis") in basis else "none"] += 1
    attributed = basis["observed"] + basis["self-reported"]
    sales = [x.get("sales") or {} for x in qualified]
    answered = [s for s in sales if s.get("status")]
    accepted = [s for s in answered if s["status"] != "rejected"]
    won = [s for s in answered if s["status"] == "won"]
    return {"conversations": conversations, "qualified": len(qualified), "screened_out": len(screened),
            "in_progress": max(conversations - len(qualified) - len(screened), 0),
            "qualified_rate": _pct(len(qualified), len(qualified) + len(screened)),
            "avg_value": deal["avg_value"], "close_rate": deal["close_rate"],
            "pipeline_value": value, "expected_revenue": round(value * deal["close_rate"]),
            "attribution": basis, "ai_attributed_rate": _pct(attributed, len(qualified)),
            # Reported apart, so a visit that was seen is never added to one that was only said.
            "value_by_attribution": {k: v * deal["avg_value"] for k, v in basis.items()},
            "sla": {"hours": sla_hours, "overdue": late},
            "sales": {"answered": len(answered), "accepted": len(accepted),
                      "acceptance_rate": _pct(len(accepted), len(answered)), "won": len(won),
                      # The average stands in only for a deal with no recorded value; a recorded zero is a zero.
                      "won_value": sum(deal["avg_value"] if s.get("value") is None else s["value"] for s in won),
                      "rejected_reasons": sorted({s["reason"] for s in answered
                                                  if s["status"] == "rejected" and s.get("reason")})},
            "by_engine": [{"engine": k, "leads": v} for k, v in sorted(by_engine.items(), key=lambda kv: -kv[1])],
            "note": "Value is the number of qualified leads times the client's average deal value; "
                    "expected revenue applies the client's close rate. Both are the client's assumptions, in US dollars."}
