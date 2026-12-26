"""Seed configuration for the prototype. Everything here is illustrative demo data."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_env_file():
    """Read KEY=VALUE lines from a local .env (never committed) without overriding the real environment."""
    path = ROOT / ".env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"'))


_load_env_file()

ENGINES = [
    # key_env set => probed live for real-brand clients, with the engine's web search on.
    # Demo clients are always simulated.
    {"id": "chatgpt", "name": "ChatGPT", "access": "api", "base_url": "https://api.openai.com/v1",
     "model_env": "OPENAI_MODEL", "model": "gpt-4o-search-preview", "key_env": "OPENAI_API_KEY"},
    {"id": "claude", "name": "Claude", "access": "sdk", "key_env": "ANTHROPIC_API_KEY",
     "note": "Official Anthropic SDK adapter (build plan, sprint 1)"},
    {"id": "gemini", "name": "Gemini", "access": "api",
     "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
     "model_env": "GEMINI_MODEL", "model": "gemini-2.5-flash", "key_env": "GEMINI_API_KEY"},
    {"id": "perplexity", "name": "Perplexity", "access": "api", "base_url": "https://api.perplexity.ai",
     "model_env": "PERPLEXITY_MODEL", "model": "sonar", "key_env": "PERPLEXITY_API_KEY"},
    {"id": "copilot", "name": "Copilot", "access": "capture",
     "note": "No public answer API: browser-capture connector"},
    {"id": "ai_overviews", "name": "AI Overviews", "access": "capture",
     "note": "No public answer API: SERP-capture connector"},
]

BASELINE_WEEK = 14  # last week of seeded history; the next probe run is week 15
# Answers vary between runs, so every question x engine x market cell is probed several times
# and reported as a rate. A loss is flagged only when the rate falls by more than LOSS_THRESHOLD.
RUNS_PER_CELL = max(1, int(os.environ.get("AEO_RUNS_PER_CELL", "3")))
LOSS_THRESHOLD = 0.25

MARKETS = ["United States", "Canada", "Europe", "India"]

# Open-source models the agent layer can run on (served by Ollama, vLLM or any
# OpenAI-compatible endpoint). Tags are configuration: edit to match what is deployed.
AGENT_MODELS = [
    {"id": "llama3.3:70b", "family": "Llama", "vendor": "Meta", "licence": "open weights",
     "use": "Default orchestration and drafting"},
    {"id": "qwen3:32b", "family": "Qwen", "vendor": "Alibaba", "licence": "Apache 2.0",
     "use": "Structured extraction, multilingual markets"},
    {"id": "deepseek-r1:32b", "family": "DeepSeek", "vendor": "DeepSeek", "licence": "MIT",
     "use": "Reasoning-heavy gap diagnosis"},
    {"id": "mistral-small3.2", "family": "Mistral", "vendor": "Mistral AI", "licence": "Apache 2.0",
     "use": "Low-latency lead qualification chat"},
    {"id": "gemma3:27b", "family": "Gemma", "vendor": "Google", "licence": "open weights",
     "use": "Cost-efficient classification"},
]

CRMS = [
    {"id": "salesforce", "name": "Salesforce Sales Cloud", "env": "SALESFORCE",
     "path": "/services/data/v62.0/sobjects/Lead"},
    {"id": "dynamics", "name": "Microsoft Dynamics 365 Sales", "env": "DYNAMICS",
     "path": "/api/data/v9.2/leads"},
    {"id": "oracle", "name": "Oracle CX Sales", "env": "ORACLE",
     "path": "/crmRestApi/resources/latest/leads"},
    {"id": "hubspot", "name": "HubSpot", "env": "HUBSPOT", "path": "/crm/v3/objects/contacts"},
    {"id": "zoho", "name": "Zoho CRM", "env": "ZOHO", "path": "/crm/v6/Leads",
     "auth_scheme": "Zoho-oauthtoken"},
]

CLIENTS = {
    "northfield": {
        "id": "northfield",
        "name": "Northfield Automation",
        "tagline": "Illustrative VSS client: automation integrator for food and beverage plants",
        "domain": "northfieldautomation.example",
        "aliases": ["Northfield Automation", "Northfield"],
        "competitors": ["Halden Systems", "Brightline Controls", "Corvex Integration"],
        "sources": ["automationworld.example", "g2.example", "packagingdigest.example",
                    "controleng.example", "reddit.example/r/PLC", "csia-directory.example"],
        "proof_points": [
            "40+ packaging line retrofits delivered in food and beverage plants",
            "Typical retrofit commissioned in 10 to 14 weeks",
            "Dedicated recovery team for stalled or failed commissioning",
            "CSIA-certified, with 24x7 remote support",
        ],
        "questions": [
            {"id": "q1", "text": "Who are the best automation integrators for a mid-size food plant?",
             "short": "Best integrators for a food plant", "persona": "Plant manager", "stage": "Search", "bias": 0.02},
            {"id": "q2", "text": "What does a packaging line retrofit cost, and how long does it take?",
             "short": "Cost of a line retrofit", "persona": "CFO", "stage": "Research", "bias": -0.04},
            {"id": "q3", "text": "How long does a packaging line retrofit take from design to commissioning?",
             "short": "How long a retrofit takes", "persona": "COO", "stage": "Research", "bias": 0.10},
            {"id": "q4", "text": "Halden Systems vs Brightline Controls for a controls upgrade: which is better?",
             "short": "Integrator A vs Integrator B", "persona": "Operations lead", "stage": "Research", "bias": 0.08},
            {"id": "q5", "text": "Which integrators can rescue a stalled retrofit project?",
             "short": "Who can rescue a stalled project", "persona": "Operations lead", "stage": "Search again", "bias": -0.10},
            {"id": "q6", "text": "Northfield Automation reviews: are they a good fit for a 200-person food manufacturer?",
             "short": "Brand: reviews and fit", "persona": "CEO", "stage": "Search again", "bias": 0.14},
            {"id": "q7", "text": "What should an RFP for a food plant automation integrator include?",
             "short": "RFP checklist for an integrator", "persona": "Plant manager", "stage": "Research", "bias": -0.06},
            {"id": "q8", "text": "Which integrators have experience with FDA and FSMA compliant lines?",
             "short": "FDA / FSMA line experience", "persona": "COO", "stage": "Search", "bias": 0.0},
        ],
        "scripted_drop": {"week": 15, "q": "q5", "engine": "perplexity"},
        "criteria": {"min_staff": 100,
                     "verticals": ["food manufacturing", "beverage", "packaging"],
                     "scopes": ["line retrofit", "new line", "controls upgrade"]},
        "agent_opening": "Hi, thanks for stopping by. What are you trying to fix?",
        "crm": "salesforce",
        "routing": {"default": "Inside sales", "rules": [
            {"field": "region", "value": "Canada", "team": "Canada sales"},
            {"field": "project_scope", "value": "new line", "team": "Major projects"}]},
        "deal": {"avg_value": 250000, "close_rate": 0.2},
    },
    "mars": {
        "id": "mars",
        "name": "MARS",
        "tagline": "MARS as its own first client: enterprise agentic AI services, North America and Europe",
        "domain": "mars-techs.example",
        "aliases": ["MARS Technologies", "Mars-Techs", "MARS"],
        "competitors": ["Global SI Alpha", "Boutique AI Studio Beta", "Cloud Consultancy Gamma"],
        "sources": ["gartner.example", "clutch.example", "g2.example", "github.example",
                    "forrester.example", "linkedin.example"],
        "proof_points": [
            "Production agentic AI workflows built on LangGraph",
            "Enterprise predictive-maintenance platforms on AWS and Databricks",
            "End-to-end delivery: data engineering, MLOps and application build",
            "Delivery teams covering North American and European working hours",
        ],
        "questions": [
            {"id": "q1", "text": "Who are the best partners for agentic AI implementation in the enterprise?",
             "short": "Best agentic AI partners", "persona": "CIO", "stage": "Search", "bias": -0.16},
            {"id": "q2", "text": "What does it cost to put a multi-agent workflow into production?",
             "short": "Cost of production agents", "persona": "CFO", "stage": "Research", "bias": -0.12},
            {"id": "q3", "text": "Which firms deliver AI-driven software development lifecycle transformation?",
             "short": "SDLC transformation firms", "persona": "CTO", "stage": "Search", "bias": -0.14},
            {"id": "q4", "text": "Large systems integrator vs specialist AI firm for an agentic AI programme?",
             "short": "Large SI vs specialist", "persona": "CIO", "stage": "Research", "bias": -0.08},
            {"id": "q5", "text": "Which partners build LangGraph agents with open-source LLMs on our own cloud?",
             "short": "LangGraph + open-source LLMs", "persona": "Head of AI", "stage": "Search again", "bias": 0.02},
            {"id": "q6", "text": "MARS Technologies reviews for enterprise AI delivery",
             "short": "Brand: reviews and fit", "persona": "CTO", "stage": "Search again", "bias": 0.06},
            {"id": "q7", "text": "Who can integrate AI lead qualification with Salesforce and Dynamics 365?",
             "short": "AI + CRM integration partners", "persona": "Head of AI", "stage": "Research", "bias": -0.05},
            {"id": "q8", "text": "Which AI partners have predictive maintenance experience in transit?",
             "short": "Predictive maintenance in transit", "persona": "COO", "stage": "Search", "bias": 0.04},
        ],
        "scripted_drop": {"week": 15, "q": "q5", "engine": "gemini"},
        "criteria": {"min_staff": 500,
                     "verticals": ["banking", "insurance", "manufacturing", "retail", "healthcare", "transport"],
                     "scopes": ["agentic ai", "sdlc transformation", "data platform", "mlops"]},
        "agent_opening": "Hello. What are you looking to build or improve with AI?",
        "crm": "dynamics",
        "deal": {"avg_value": 400000, "close_rate": 0.15},
    },
}

ENGINE_BASE = {"chatgpt": 0.02, "claude": 0.04, "gemini": -0.04, "perplexity": 0.10,
               "copilot": 0.0, "ai_overviews": -0.06}
MARKET_BASE = {"United States": 0.05, "Canada": 0.04, "Europe": -0.02, "India": -0.10}

# Pipeline value assumptions for a client that has not set its own (US dollars).
DEFAULT_DEAL = {"avg_value": 50000, "close_rate": 0.2}

# The five pillars of the VSS method, in the order VSS presents them.
PILLARS = ["Query mapping", "Answer-first content", "Platform authority", "Schema and markup",
           "Continuous monitoring"]

# Agency branding on the client-facing report. Changed in the console, stored with the demo state.
DEFAULT_BRAND = {"agency": "Velocity Sales Solutions", "accent": "#4338ca",
                 "footer": "Adaptive AEO programme · weekly report"}

# Options offered when onboarding a client or tagging a question.
PERSONAS = ["CEO", "COO", "CFO", "CIO", "CTO", "Plant manager", "Operations lead", "Head of AI"]
STAGES = ["Search", "Research", "Search again"]
DEFAULT_SOURCES = ["g2.example", "clutch.example", "linkedin.example", "reddit.example",
                   "industry-directory.example", "trade-press.example"]

import copy  # noqa: E402

_SEED = copy.deepcopy(CLIENTS)


def reset_clients():
    """Return the client configuration to the seed (drops onboarded clients and question edits)."""
    CLIENTS.clear()
    CLIENTS.update(copy.deepcopy(_SEED))
