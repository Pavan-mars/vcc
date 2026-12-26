"""CRM adapters: one qualified lead, mapped to each CRM's own lead object.

Field mappings are indicative and are confirmed against the client's org (custom
fields especially) during onboarding. A push is live only when <ENV>_BASE_URL and
<ENV>_TOKEN are set; otherwise the payload is returned as a dry run.
"""
import os

import httpx

from ..config import CRMS
from ..store import persist


def _summary(lead):
    fit = ", ".join(k for k, v in lead.get("fit", {}).items() if v)
    return (f"AI search referral. Asked: {lead.get('question_asked', '')} | "
            f"Problem: {lead.get('problem', '')} | Timeline: {lead.get('timeline', '')} | "
            f"Fit passed: {fit} | Trail: {' > '.join(lead.get('trail', []))}")


def _split(name):
    parts = (name or "Unknown").split()
    return (" ".join(parts[:-1]) or "", parts[-1])


def _custom_fields(crm_id):
    """Custom AEO fields are sent only when the org has them (<ENV>_CUSTOM_FIELDS=1); a stock
    sandbox rejects a lead that carries fields it does not know."""
    crm = next(c for c in CRMS if c["id"] == crm_id)
    return os.environ.get(crm["env"] + "_CUSTOM_FIELDS") == "1"


def is_live(crm):
    return bool(os.environ.get(crm["env"] + "_BASE_URL") and os.environ.get(crm["env"] + "_TOKEN"))


def status():
    return {c["id"]: "live" if is_live(c) else "dry-run" for c in CRMS}


def build_payload(crm_id, lead, custom=None):
    custom = _custom_fields(crm_id) if custom is None else custom
    first, last = _split(lead.get("name"))
    company = lead.get("company") or "Unknown company"
    staff = lead.get("company_size")
    desc = _summary(lead)
    if crm_id == "salesforce":
        out = {"FirstName": first, "LastName": last, "Company": company, "Email": lead.get("email"),
               "NumberOfEmployees": staff, "Industry": (lead.get("vertical") or "").title(),
               "LeadSource": "AI Search Referral", "Status": "Open - Not Contacted", "Rating": "Hot",
               "Description": desc}
        if custom:
            out.update({"AEO_Question__c": lead.get("question_asked"), "AEO_Engine__c": lead.get("engine"),
                        "AEO_Persona__c": lead.get("persona")})
        return out
    if crm_id == "dynamics":
        return {"subject": f"AI-qualified: {lead.get('project_scope') or 'enquiry'} ({company})",
                "firstname": first, "lastname": last, "companyname": company,
                "emailaddress1": lead.get("email"), "numberofemployees": staff,
                "leadsourcecode": 8, "leadqualitycode": 1, "description": desc}
    if crm_id == "oracle":
        return {"Name": f"AI-qualified: {company}", "PrimaryContactFirstName": first,
                "PrimaryContactLastName": last, "PrimaryContactEmailAddress": lead.get("email"),
                "CustomerPartyName": company, "ChannelType": "AI_SEARCH", "Rank": "HOT",
                "Description": desc}
    if crm_id == "hubspot":
        props = {"firstname": first, "lastname": last, "email": lead.get("email"), "company": company,
                 "numberofemployees": staff, "industry": lead.get("vertical"), "hs_lead_status": "NEW",
                 "lifecyclestage": "salesqualifiedlead", "message": desc}
        if custom:
            props["aeo_question"] = lead.get("question_asked")
        return {"properties": props}
    if crm_id == "zoho":
        return {"data": [{"First_Name": first, "Last_Name": last, "Company": company,
                          "Email": lead.get("email"), "No_of_Employees": staff,
                          "Industry": lead.get("vertical"), "Lead_Source": "AI Search Referral",
                          "Description": desc}]}
    raise ValueError(f"Unknown CRM {crm_id}")


def _record_id(response):
    """The new record's id, as each CRM returns it, so the console can point at the record."""
    try:
        body = response.json()
    except ValueError:
        return None
    if isinstance(body, dict):
        for key in ("id", "Id", "leadid", "LeadId"):
            if body.get(key):
                return str(body[key])
        data = body.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return str((data[0].get("details") or {}).get("id") or "") or None
    return response.headers.get("OData-EntityId")


def push(crm_id, lead, idem=None):
    """Send a lead to the CRM. With `idem` (one value per conversation) the push is claimed in
    shared storage first, so a second handler or a retry after a crash does not send it again;
    a push that fails gives the claim back so the next message can retry."""
    crm = next(c for c in CRMS if c["id"] == crm_id)
    payload = build_payload(crm_id, lead)
    base, token = os.environ.get(crm["env"] + "_BASE_URL"), os.environ.get(crm["env"] + "_TOKEN")
    result = {"crm": crm["name"], "endpoint": "POST " + crm["path"], "payload": payload}
    if not is_live(crm):
        return {**result, "mode": "dry-run", "detail": "No sandbox credentials configured"}
    # An unfinished claim older than two minutes belongs to a handler that stopped mid-push.
    if idem and not persist.claim("push:" + idem, ttl=120):
        return {**result, "mode": "duplicate", "detail": "Already sent to the CRM for this conversation"}
    headers = {"Authorization": f"{crm.get('auth_scheme', 'Bearer')} {token}"}
    if idem:
        headers["Idempotency-Key"] = idem   # honoured by CRMs that support it, ignored by the rest
    try:
        r = httpx.post(base.rstrip("/") + crm["path"], json=payload, timeout=20, headers=headers)
        ok = 200 <= r.status_code < 300
    except Exception as exc:
        if idem:
            persist.release("push:" + idem)
        return {**result, "mode": "failed", "detail": str(exc)[:200]}
    if idem:
        (persist.finish if ok else persist.release)("push:" + idem)
    return {**result, "mode": "live" if ok else "failed", "detail": f"HTTP {r.status_code}",
            "record_id": _record_id(r) if ok else None, "response": r.text[:400]}
