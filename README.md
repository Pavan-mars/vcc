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

Then open http://localhost:8765. Two demo clients are seeded: an illustrative manufacturer-side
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

Model tags, engines, CRMs, clients, questions and fit criteria are all in `backend/data.py`.

## Layout

- `backend/graphs.py`: the three LangGraph agents
- `backend/engines.py`: engine probes (live or simulated) and the answer classifier
- `backend/llm.py`: provider-neutral chat client for the agent models
- `backend/crm.py`: lead mapping for Salesforce, Dynamics 365, Oracle CX Sales, HubSpot, Zoho
- `backend/app.py`: FastAPI service and API
- `frontend/index.html`: the console

## Not built yet

Claude engine adapter (official SDK), browser/SERP capture for Copilot and Google AI Overviews,
persistence, authentication, multi-tenant client onboarding, scheduled weekly runs.
