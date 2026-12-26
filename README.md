# AEO Delivery Console (prototype)

MARS delivery prototype for the Velocity Sales Solutions (VSS) Adaptive AEO programme.
It shows the two VSS components working end to end on LangGraph agents:

1. **Share of answer**: a monitoring agent probes buyer questions across six AI engines and four
   markets, classifies each answer (named, cited, absent), scores the week and flags losses.
   A content agent then diagnoses the gap and drafts the answer-first page, FAQ, schema markup
   and placement plan. Marking it shipped re-probes the cell.
2. **AI sales pipeline**: a qualifying agent talks to an AI-referred buyer, applies the client's
   fit filters, and routes a qualified lead to the CRM or screens it out.

## Run

```powershell
.\run.ps1
```

Then open http://localhost:8770. Two demo clients are seeded: an illustrative manufacturer-side
client and MARS as its own first client.

## What is real and what is simulated

| Part | Status |
|---|---|
| LangGraph graphs (monitor, content, qualify), scoring, change detection, fit filters | Real, runs on every click |
| Engine answers | Simulated unless an engine API key is set (see below) |
| Agent model (drafting, extraction) | Rules fallback unless an open-source model endpoint is reachable |
| CRM push | Dry run (payload shown) unless sandbox credentials are set |
| Website check | Real for a client onboarded as a real brand (it fetches the site); a fixed, marked example for demo clients |
| Lead attribution | Real: an AI referral is claimed only when the visit showed one or the buyer said so. Leads played from the console are labelled as a demo |

Live paths are implemented but have not been exercised against real endpoints yet.

## Configuration (environment variables)

| Purpose | Variables |
|---|---|
| Open-source agent model (Ollama, vLLM, any OpenAI-compatible server) | `AGENT_LLM_BASE_URL` (default `http://localhost:11434/v1`), `AGENT_LLM_MODEL`, `AGENT_LLM_API_KEY` |
| Live engine probes, used only for clients onboarded as a real brand (demo clients are always simulated) | `OPENAI_API_KEY`, `GEMINI_API_KEY`, `PERPLEXITY_API_KEY` (optional `*_MODEL` overrides); `AEO_LIVE_TIMEOUT` (seconds per call, default 30), `AEO_RUN_BUDGET_SECONDS` (per engine per run, default 200) |
| Cost of a live run | `AEO_COST_<ENGINE>` (US dollars per call, default 0.03: a placeholder, not read from the provider's bill) and `AEO_RUN_BUDGET_USD` (a run whose estimate exceeds it is refused). A value that is not a number of zero or more is refused too, never read as "no cap" |
| CRM sandbox push | `SALESFORCE_BASE_URL` + `SALESFORCE_TOKEN`; same pattern for `DYNAMICS`, `ORACLE`, `HUBSPOT`, `ZOHO`. Add `<CRM>_CUSTOM_FIELDS=1` only when the org has the custom AEO fields |
| Sign-in | `AEO_ADMIN_USER` (default `admin`), `AEO_ADMIN_PASSWORD`, `AEO_SECRET` (signs session cookies and public chat links; without it a key is generated once and kept in storage). `AEO_TRUSTED_PROXY_HOPS`: how many proxies sit in front of the app, so rate limits use the address the proxy reports; unset, the connection's own address is used and `X-Forwarded-For` is ignored (Vercel is treated as one hop) |
| Storage | `DATABASE_URL` for PostgreSQL (needs `pip install "psycopg[binary]"`); otherwise SQLite at `data/aeo.db` or `AEO_DB_PATH`. `AEO_PERSIST=0` keeps everything in memory. A PostgreSQL server that is not on this machine is connected with TLS and a verified certificate (`sslmode=verify-full` against the system's trusted authorities, or the `certifi` bundle where the host has none, unless the URL names its own `sslrootcert`); `AEO_DB_SSLMODE` overrides the mode for a private network, and `AEO_DB_CONNECT_TIMEOUT` (default 5 seconds) bounds the wait when the database is down |

These can also go in a `.env` file at the repo root, which is not committed.

Model tags, engines, CRMs, clients, questions and fit criteria are all in `backend/config.py`.

## Framework

The prototype follows the delivery strategy document: eight modules, a nine-step weekly loop
and a layered architecture.

| Console tab | Strategy module |
|---|---|
| 1 Questions | Question workspace: add, tag and remove priority questions |
| 2 Share of answer | Probe and monitoring, the dashboard, and the weekly loop tracker |
| 3 Content actions | Briefs with their status: draft, approved, published and re-probed |
| 4 AI sales pipeline | Qualifying agent |
| 5 Leads into CRM | Fit and routing, with the payload for each CRM |
| 6 Onboarding | Create a client from configuration only |
| 7 Reports and audit | Weekly client report and the audit trail |
| 8 Platform | Layer map, model routing by task, engines, CRM and fit settings |

A brief cannot be published until a reviewer approves it; the API refuses the request otherwise.

Every question, engine and market cell is probed several times (`AEO_RUNS_PER_CELL`, default 3) and
reported as a rate. A loss is flagged only when a cell's rate falls by more than 25 points, so a
probe landing differently between runs is not reported as a loss.

Each weekly run compares against the previous week's stored observations, and a week's score is
frozen once the next run starts, so adding or removing a question never rewrites history. A new
question reads "new" on the grid until the next run probes it. A brief is marked verified only when
the re-probe names the brand; until then it stays "published, not yet verified".

## Access

Every screen needs a sign-in. There are three roles: administrator (everything, including users and
the demo reset), strategist (all client work) and client (read-only, limited to one client). On the
first start with no `AEO_ADMIN_PASSWORD` set, an `admin` user is created with a generated password,
which is written to `.env`; read it there (if `.env` cannot be written, no account is created and sign-in stays off until the password is set). More users are added on the Platform tab. A demo reset keeps staff accounts and removes the accounts of clients it removes. The API refuses
requests from other origins. Set CRM credentials only for a sandbox org, because a qualifying
conversation writes a lead to it.

## What the demo upgrade added

| Feature | Where |
|---|---|
| Portfolio of all clients, biggest loss first | `/api/portfolio`, Portfolio tab |
| Share of answer against competitors, source map, five-pillar scorecard | `backend/service/insights.py`, Competitors and sources tab |
| Question discovery agent (up to 200 candidates, 30 to 50 proposed) | `backend/agents/discovery.py`, Questions tab |
| Pipeline value from qualified leads and the client's deal assumptions | `insights.pipeline`, Leads tab |
| Client-ready printable report with the agency's branding | `/report?client=...`, `backend/service/report_page.py` |
| Real brand mode: live engine answers only, never simulated | "Real brand" tick box at onboarding; needs an engine API key |
| Storage that survives a restart, and sign-in with roles | `backend/store/persist.py`, `snapshot.py`, `backend/service/auth.py` |

## What measurement and leads added

| Feature | Where |
|---|---|
| 95% range on the score, branded and non-branded questions scored apart, mention, recommendation, top-three and own-site citation rates | `backend/service/measure.py`, Share of answer tab |
| Holdout questions: probed every week, never given content, compared with the questions being worked on | Questions tab ("Hold out"), `measure.holdout` |
| "How to read this week": whether a change is inside the range, what the holdout comparison allows, a model change, a changed question set. It never states a cause | `measure.reading` |
| Question-set version and change log, shown beside the score | `question_set` in `/api/soa` |
| Every observation keeps its model, prompt version, parser version, time and raw answer; CSV export of the week | `/api/export` |
| A person reviews a random sample of answers; precision, recall, factual accuracy and framing are reported beside the classifier, never over it | `/api/review`, `/api/accuracy` |
| Cost estimate and budget cap for live runs | `measure.run_cost` |
| Lead attribution by basis (observed, self-reported, demo, none), with the visit's campaign and landing page; pipeline value reported per basis | `backend/agents/qualification.py`, `insights.pipeline` |
| Routing rules to a named sales team, a response time, hard disqualifiers kept apart from fit, a priority score with its parts | Platform tab ("Lead routing"), `qualification.assign`, `qualification.priority` |
| Sales feedback on each lead (accepted, rejected with reason, meeting, opportunity, won, lost) | Leads tab, `/api/leads/feedback` |
| Website check: crawler access per engine, sitemap, indexability, text readable without JavaScript, titles, structured data, freshness, broken links. It proposes fixes and changes nothing | `backend/service/sitecheck.py`, Site check and backlog tab |
| Implementation backlog: issue, evidence, action, owner, due date, expected outcome, status history | `/api/backlog`, Site check and backlog tab |
| Pilot scorecard: delivery, measurement, visibility, optimisation and pipeline figures, each with the count behind it | `backend/service/kpis.py`, Reports tab |

Notes on these:

- The range treats observations as independent. Repeated runs of one question are not fully independent, so the true range is somewhat wider.
- The website check only fetches the client's own domain, only public addresses, and caps requests and response size. llms.txt is reported for information: Google says no special file is needed for its AI features.
- An "observed" referral is what the visitor's browser reported (its referrer, or a `utm_source` tag on the link). The server cannot verify either, so they are recorded as medium and low confidence and are evidence, not proof. A caller who wants to fake one can.
- The agent asks where the buyer's site is only when the client's fit rules (`criteria.regions`, set on the Platform tab) or a routing rule use the region. It recognises four regions. An answer it cannot read is sent to sales as "Not recognised"; only a recognised region outside the served list screens a buyer out.
- Storage: a version of the code never deletes a stored key of a kind it does not write, so an older instance running beside a newer one cannot erase the newer one's records. The version deployed before this change does not have that guard.
- The priority score orders the sales inbox; it does not qualify a lead. Its weights are an illustration (`scoring` on a client in `backend/config.py`) until calibrated against sales outcomes. Decision authority and budget are not asked, so they are not scored.
- Simulated answers always place the brand inside the numbered list, so mention, recommendation and top-three rates are equal for demo clients.

## Layout

| Layer | Code |
|---|---|
| Experience | `frontend/index.html` |
| Service | `backend/service/api.py`, `measure.py`, `kpis.py`, `sitecheck.py`, `insights.py`, `backend/config.py` (`backend/app.py` is the uvicorn entry point) |
| Agents (LangGraph) | `backend/agents/monitoring.py`, `content.py`, `qualification.py` |
| Models | `backend/models/gateway.py`: OpenAI-compatible client, per-task routing, rules fallback |
| Connectors | `backend/connectors/engines.py`, `crm.py`, `publishing.py` |
| Data | `backend/store/db.py` (operational state and evidence), `audit.py` (audit trail) |

## Not built yet

Scheduled weekly runs, a CMS publishing adapter (publishing is a dry run),
the Claude engine adapter (official SDK), and capture routes for Copilot and Google AI Overviews.

Held for the privacy review, and deliberately absent: a consent step and privacy notice in the buyer chat,
the statement that the buyer is talking to an AI, lead retention and deletion, and company enrichment
from outside data providers. Until these are settled the public chat page should not be put in front of real buyers.

Also not built: nurture messages after qualification, round-robin and account-owner routing,
matching a new lead to an existing CRM contact (a repeat push for one conversation is blocked; the same person
in two conversations is only counted), and a full crawl of the site (the website check reads a sample).

## Pitch deck and strategy document

`docs/deck.html` is the pitch deck and `docs/strategy.pdf` the delivery strategy; the console serves
both to signed-in staff and links to them from its header.

## Production (Vercel)

The console runs at https://vcc-aeo-console.vercel.app. The Vercel project `vcc-aeo-console` is
connected to this repository: a merge to `main` rebuilds production, and every pull request gets a
preview build. `main.py` is the entry point Vercel uses.

| Part | Setup |
|---|---|
| Sign-in | `AEO_ADMIN_PASSWORD` and `AEO_SECRET` are set on the project for the production environment as sensitive variables (hidden once entered). The user is `admin`. Without `AEO_ADMIN_PASSWORD` sign-in stays off |
| Storage | A Neon PostgreSQL database (`vcc-aeo-console-db`), added through the Vercel Marketplace and connected to production only; the integration sets `DATABASE_URL`. Without a database the store is a SQLite file in the instance's temporary folder and is lost when the instance is recycled |
| Certificates | The database connection is verified against a CA bundle file (`certifi` is a declared dependency for this), because the driver's own "system" lookup finds nothing on the Vercel runtime |
| Preview builds | They have no database or sign-in settings, so sign-in is off on them |
| Engines | No engine keys are set. Demo clients are always probed with simulated answers; a probe run for a client onboarded as a real brand is refused until a key is set |
| Agent models | No model endpoint is reachable from production, so every agent step uses the rules fallback. If `AGENT_LLM_BASE_URL` pointed at a reachable server it would be called, with or without `AGENT_LLM_API_KEY` |
| CRMs | No CRM credentials are set, so a qualified lead is not sent anywhere: the push is a dry run that returns the payload it would have sent |

To set the same up on another Vercel project:

```powershell
vercel env add AEO_ADMIN_PASSWORD production --sensitive
```

```powershell
vercel env add AEO_SECRET production --sensitive
```

```powershell
vercel integration add neon -e production --no-env-pull
```

```powershell
vercel deploy --prod
```

Settings take effect on the next deployment. Keep the two values somewhere private; a file named
`.env.production.local` at the repo root is ignored by git (`.env*` in `.gitignore`) and left out of
Vercel uploads (`.env*` in `.vercelignore`).

If the database cannot be reached, the server still starts and the page still loads. What else
answers depends on whether the instance had loaded the store before the outage:

- An instance that starts during the outage holds no store, so every request except the page gets
  "Storage is not reachable just now" with a 503, the session check and sign-out included. It tries
  to load the store again on a later request, at most once every 3 seconds, and nothing is seeded
  in memory meanwhile, so stored data is not overwritten.
- An instance that was already running keeps answering the session check and sign-out from memory.
  A new sign-in and any request that needs data get the same 503. It checks storage again on every
  such request, with no spacing between attempts; each attempt is bounded by
  `AEO_DB_CONNECT_TIMEOUT`.
