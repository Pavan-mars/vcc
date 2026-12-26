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

Live paths are implemented but have not been exercised against real endpoints yet.

## Configuration (environment variables)

| Purpose | Variables |
|---|---|
| Open-source agent model (Ollama, vLLM, any OpenAI-compatible server) | `AGENT_LLM_BASE_URL` (default `http://localhost:11434/v1`), `AGENT_LLM_MODEL`, `AGENT_LLM_API_KEY` |
| Live engine probes | `OPENAI_API_KEY`, `GEMINI_API_KEY`, `PERPLEXITY_API_KEY` (optional `*_MODEL` overrides) |
| CRM sandbox push | `SALESFORCE_BASE_URL` + `SALESFORCE_TOKEN`; same pattern for `DYNAMICS`, `ORACLE`, `HUBSPOT`, `ZOHO` |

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

There is no sign-in. The console is a single-operator prototype meant to run on localhost: do not
expose the port to a network. The API refuses requests from other origins, and anything that
launches probes or changes state is a POST. Set CRM credentials only for a sandbox org, because a
qualifying conversation writes a lead to it.

## Layout

| Layer | Code |
|---|---|
| Experience | `frontend/index.html` |
| Service | `backend/service/api.py`, `backend/config.py` (`backend/app.py` is the uvicorn entry point) |
| Agents (LangGraph) | `backend/agents/monitoring.py`, `content.py`, `qualification.py` |
| Models | `backend/models/gateway.py`: OpenAI-compatible client, per-task routing, rules fallback |
| Connectors | `backend/connectors/engines.py`, `crm.py`, `publishing.py` |
| Data | `backend/store/db.py` (operational state and evidence), `audit.py` (audit trail) |

## Not built yet

Persistence (the store is in memory and resets on restart), authentication and roles, scheduled
weekly runs, a CMS publishing adapter (publishing is a dry run),
the Claude engine adapter (official SDK), and capture routes for Copilot and Google AI Overviews.

## Pitch deck, strategy document and hosting

`public/deck.html` is the pitch deck and `public/strategy.pdf` the delivery strategy; the console
links to both from its header. `main.py` is the entry point Vercel uses, and Vercel serves
`public/` itself. On Vercel the store lives in the memory of one function instance, so demo state
is lost whenever that instance is recycled.
