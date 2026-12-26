"""The client-facing weekly report as one printable page, carrying the agency's branding.

Rendered on the server from the same numbers the console shows. It names the agency and the
client only, so the agency can send it as its own.
"""
import re
import time
from html import escape as e


def _bars(rows, label, value, accent, mark=None, unit="%"):
    out = []
    for r in rows:
        if r[value] is None:   # nothing recorded: say so instead of drawing a zero bar
            out.append(f'<tr><td class="n">{e(str(r[label]))}</td><td class="b"></td>'
                       f'<td class="v" style="white-space:nowrap">not measured</td></tr>')
            continue
        strong = mark and r.get(mark)
        out.append(f'<tr><td class="n">{"<b>" if strong else ""}{e(str(r[label]))}{"</b>" if strong else ""}</td>'
                   f'<td class="b"><i style="width:{max(0, min(100, r[value]))}%;'
                   f'background:{accent if (strong or not mark) else "#9aa3b2"}"></i></td>'
                   f'<td class="v">{r[value]}{unit}</td></tr>')
    return "<table>" + "".join(out) + "</table>"


def _money(n):
    return "$" + f"{int(n):,}"


def render(brand, rep, comp, src, pil, pipe):
    accent = brand["accent"] if re.fullmatch(r"#[0-9a-fA-F]{6}", brand.get("accent", "")) else "#4338ca"
    delta = rep["delta"]
    trend = rep["trend"]
    measured = rep["measured"]
    chart = '<p class="muted">The trend line appears after the second weekly measurement.</p>'
    if len(trend) > 1:
        lo, hi = min(trend) - 2, max(trend) + 2
        step = 560 / (len(trend) - 1)
        points = " ".join(f"{20 + i * step:.1f},{90 - (v - lo) / (hi - lo) * 70:.1f}" for i, v in enumerate(trend))
        chart = (f'<svg viewBox="0 0 600 100" width="100%" role="img" aria-label="Weekly share of answer">'
                 f'<polyline fill="none" stroke="{accent}" stroke-width="2.5" stroke-linejoin="round" points="{points}"/></svg>')
    if not measured:
        change = "not measured yet"
    elif rep["first_measurement"]:
        change = "first measurement"
    else:
        change = f"{'+' if delta > 0 else ''}{delta} pts on last week"
    losses = "".join(f"<li>{e(x['question'])} on {e(x['engine_name'])}: named in {x['before']}% of answers last "
                     f"week, {x['now']}% this week</li>" for x in rep["losses"]) or "<li>No losses flagged this week.</li>"
    actions = "".join(f"<li>{e(a['question'])} on {e(a['engine'])}: {e(a['status_label'])}"
                      + (f" ({round(a['before'])}% to {round(a['after'])}% share of answer)" if a.get("after") is not None else "")
                      + "</li>" for a in rep["actions"]) or "<li>No content actions yet.</li>"
    targets = "".join(f"<li><b>{e(t['domain'])}</b>: cited in {t['answers']} answers that leave "
                      f"{e(rep['client'])} out</li>" for t in src["targets"]) or "<li>No third-party sources recorded yet.</li>"
    pillars = _bars([{"name": p["name"], "score": p["score"]} for p in pil["pillars"]], "name", "score", accent, unit="")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(rep['client'])} · AEO report · week {rep['week']}</title>
<style>
body{{margin:0;background:#eef0f4;font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:#111827}}
.page{{max-width:860px;margin:24px auto;background:#fff;padding:44px 52px;border-radius:10px}}
header{{display:flex;justify-content:space-between;align-items:flex-end;border-bottom:3px solid {accent};padding-bottom:14px}}
.agency{{font-weight:700;font-size:15px;color:{accent};letter-spacing:.02em}}
h1{{font-size:26px;margin:4px 0 0}} h2{{font-size:13px;text-transform:uppercase;letter-spacing:.08em;color:#5b6474;margin:28px 0 8px}}
.kpis{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin-top:20px}}
.kpi{{border:1px solid #e3e6ec;border-radius:8px;padding:12px}} .kpi b{{display:block;font-size:26px;line-height:1.1}}
.kpi span{{color:#5b6474;font-size:12px}}
table{{width:100%;border-collapse:collapse}} td{{padding:5px 0}} td.n{{width:38%}} td.v{{width:52px;text-align:right;font-weight:600}}
td.b{{background:#eef0f4;border-radius:4px;padding:0}} td.b i{{display:block;height:10px;border-radius:4px}}
.two{{display:grid;grid-template-columns:1fr 1fr;gap:28px}} ul{{margin:0;padding-left:18px}} li{{margin-bottom:4px}}
.muted{{color:#5b6474;font-size:12px}} footer{{margin-top:30px;border-top:1px solid #e3e6ec;padding-top:10px}}
.bar{{position:sticky;top:0;background:#111827;color:#fff;padding:8px 16px;display:flex;gap:12px;align-items:center;font-size:13px}}
.bar button,.bar a{{font:inherit;color:#fff;background:#374151;border:0;border-radius:6px;padding:6px 12px;cursor:pointer;text-decoration:none}}
@media print{{body{{background:#fff}}.bar{{display:none}}.page{{margin:0;padding:0;max-width:none;border-radius:0}}h2{{break-after:avoid}}}}
@media(max-width:700px){{.kpis,.two{{grid-template-columns:1fr 1fr}}.page{{padding:24px}}}}
</style></head><body>
<div class="bar"><a href="/">Back to console</a><button onclick="print()">Print or save as PDF</button>
<span>Client-facing report: carries the agency's name only.</span></div>
<main class="page">
<header><div><div class="agency">{e(brand['agency'])}</div><h1>{e(rep['client'])}</h1>
<div class="muted">AI answer visibility report · week {rep['week']} · prepared {time.strftime('%d %B %Y')}</div></div>
<div class="muted">{e(brand.get('footer', ''))}</div></header>

<div class="kpis">
<div class="kpi"><b>{f"{round(rep['score'])}%" if measured else "–"}</b><span>share of answer ({change})</span></div>
<div class="kpi"><b>{f"{comp['position']} of {comp['of']}" if comp['position'] else "–"}</b><span>rank against listed competitors</span></div>
<div class="kpi"><b>{pil['overall'] if pil['overall'] is not None else "–"}</b><span>AEO scorecard, out of 100</span></div>
<div class="kpi"><b>{_money(pipe['pipeline_value'])}</b><span>pipeline from {pipe['qualified']} AI-qualified lead(s)</span></div>
</div>

<h2>Share of answer over time</h2>
{chart}
<p class="muted">{e(rep['client'])} was named in {rep['named']} of {rep['probes']} AI answers this week. Its site was
cited without the brand being named in {rep['cited']}; it was absent from {rep['absent']}.</p>

<div class="two">
<div><h2>By AI engine</h2>{_bars(rep['by_engine'], 'name', 'pct', accent)}</div>
<div><h2>By market</h2>{_bars(rep['by_market'], 'name', 'pct', accent)}</div>
</div>

<h2>Against competitors · share of answers that name each</h2>
{_bars(comp['overall'], 'name', 'pct', accent, mark='brand')}

<div class="two">
<div><h2>AEO scorecard · five pillars, each out of 100</h2>{pillars}</div>
<div><h2>Where to place content next</h2><ul>{targets}</ul>
<p class="muted">Third-party sites the engines cite in answers that do not name {e(rep['client'])}.</p></div>
</div>

<div class="two">
<div><h2>Losses this week</h2><ul>{losses}</ul></div>
<div><h2>Content actions</h2><ul>{actions}</ul></div>
</div>

<h2>AI sales pipeline</h2>
<p>{pipe['conversations']} buyer conversation(s): {pipe['qualified']} qualified and sent to sales,
{pipe['screened_out']} screened out, {pipe['in_progress']} in progress. Pipeline value {_money(pipe['pipeline_value'])};
expected revenue {_money(pipe['expected_revenue'])} at a {round(100 * pipe['close_rate'])}% close rate.</p>
<p class="muted">{e(pipe['note'])}</p>

<footer class="muted"><b>Method.</b> {e(rep['method'])}</footer>
</main></body></html>"""


def widget(client, key):
    """A minimal buyer chat page: the client's name only, no console, no sign-in."""
    import json
    cfg = json.dumps({"client": client["id"], "key": key, "opening": client["agent_opening"]}).replace("<", "\\u003c")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(client['name'])} · chat</title>
<style>
body{{margin:0;font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:#111827;background:#f5f6f8}}
main{{max-width:520px;margin:0 auto;height:100vh;display:flex;flex-direction:column;background:#fff}}
h1{{font-size:16px;margin:0;padding:14px 16px;border-bottom:1px solid #e3e6ec}}
#log{{flex:1;overflow:auto;padding:14px;display:flex;flex-direction:column;gap:8px}}
.m{{max-width:85%;padding:9px 13px;border-radius:14px;white-space:pre-wrap}}
.a{{background:#eef0f4;align-self:flex-start}} .u{{background:#111827;color:#fff;align-self:flex-end}}
form{{display:flex;gap:8px;padding:12px;border-top:1px solid #e3e6ec}}
input{{flex:1;font:inherit;padding:9px 12px;border:1px solid #c9ced8;border-radius:10px}}
button{{font:inherit;font-weight:600;padding:9px 16px;border:0;border-radius:10px;background:#111827;color:#fff;cursor:pointer}}
button:disabled,input:disabled{{opacity:.5}}
</style></head><body><main>
<h1>{e(client['name'])}</h1>
<div id="log" aria-live="polite"></div>
<form id="f"><input id="t" aria-label="Your message" placeholder="Type your message" autocomplete="off"><button>Send</button></form>
</main><script>
const C={cfg}, log=document.getElementById("log"), t=document.getElementById("t"), f=document.getElementById("f");
const sid=Date.now().toString(36)+Math.random().toString(36).slice(2,10);
// Where the visitor came from, as the embedding page passed it (?ref=, ?utm_source=) or as this page saw it.
// The server records these as reported by the browser and unverified: they are evidence, not proof.
const qs=new URLSearchParams(location.search), ref=qs.get("ref")||document.referrer||"", utm=qs.get("utm_source")||"";
const visit={{utm_medium:qs.get("utm_medium")||"",utm_campaign:qs.get("utm_campaign")||"",landing:qs.get("page")||""}};
function say(w,x){{const d=document.createElement("div");d.className="m "+w;d.textContent=x;log.append(d);log.scrollTop=1e6}}
say("a",C.opening);
f.onsubmit=async ev=>{{ev.preventDefault();const x=t.value.trim();if(!x)return;t.value="";say("u",x);t.disabled=true;
  try{{const r=await fetch("/api/public/chat",{{method:"POST",headers:{{"Content-Type":"application/json"}},body:JSON.stringify({{client:C.client,key:C.key,session:sid,message:x,referrer:ref,utm_source:utm,...visit}})}});
    const d=await r.json();say("a",d.reply||d.detail||"Sorry, something went wrong. Please try again.");
    if(d.outcome==="qualified"||d.outcome==="screened_out"||d.outcome==="closed"){{f.querySelector("button").disabled=true;return}}}}
  catch(err){{say("a","Sorry, the connection dropped. Please try again.")}}
  t.disabled=false;t.focus()}};
</script></body></html>"""
