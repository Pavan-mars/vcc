"""CRM adapters: one qualified lead, mapped to each CRM's own lead object.

Field mappings are indicative and are confirmed against the client's org (custom
fields especially) during onboarding. A push is live only when <ENV>_BASE_URL and
<ENV>_TOKEN are set; otherwise the payload is returned as a dry run.
"""
import os

import httpx

from ..config import CRMS


def _summary(lead):
    fit = ", ".join(k for k, v in lead.get("fit", {}).items() if v)
    return (f"AI search referral. Asked: {lead.get('question_asked', '')} | "
            f"Problem: {lead.get('problem', '')} | Timeline: {lead.get('timeline', '')} | "
            f"Fit passed: {fit} | Trail: {' > '.join(lead.get('trail', []))}")


def _split(name):
    parts = (name or "Unknown").split()
    return (" ".join(parts[:-1]) or "", parts[-1])


def build_payload(crm_id, lead):
    first, last = _split(lead.get("name"))
    company = lead.get("company") or "Unknown company"
    staff = lead.get("company_size")
    desc = _summary(lead)
    if crm_id == "salesforce":
        return {"FirstName": first, "LastName": last, "Company": company, "Email": lead.get("email"),
                "NumberOfEmployees": staff, "Industry": (lead.get("vertical") or "").title(),
                "LeadSource": "AI Search Referral", "Status": "Open - Not Contacted", "Rating": "Hot",
                "Description": desc, "AEO_Question__c": lead.get("question_asked"),
                "AEO_Engine__c": lead.get("engine"), "AEO_Persona__c": lead.get("persona")}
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
        return {"properties": {"firstname": first, "lastname": last, "email": lead.get("email"),
                               "company": company, "numberofemployees": staff,
                               "industry": lead.get("vertical"), "hs_lead_status": "NEW",
                               "lifecyclestage": "salesqualifiedlead", "aeo_question": lead.get("question_asked"),
                               "message": desc}}
    if crm_id == "zoho":
        return {"data": [{"First_Name": first, "Last_Name": last, "Company": company,
                          "Email": lead.get("email"), "No_of_Employees": staff,
                          "Industry": lead.get("vertical"), "Lead_Source": "AI Search Referral",
                          "Description": desc}]}
    raise ValueError(f"Unknown CRM {crm_id}")


def push(crm_id, lead):
    crm = next(c for c in CRMS if c["id"] == crm_id)
    payload = build_payload(crm_id, lead)
    base, token = os.environ.get(crm["env"] + "_BASE_URL"), os.environ.get(crm["env"] + "_TOKEN")
    result = {"crm": crm["name"], "endpoint": "POST " + crm["path"], "payload": payload}
    if not (base and token):
        return {**result, "mode": "dry-run", "detail": "No sandbox credentials configured"}
    try:
        r = httpx.post(base.rstrip("/") + crm["path"], json=payload, timeout=20,
                       headers={"Authorization": f"{crm.get('auth_scheme', 'Bearer')} {token}"})
        ok = 200 <= r.status_code < 300
        return {**result, "mode": "live" if ok else "failed", "detail": f"HTTP {r.status_code}",
                "response": r.text[:400]}
    except Exception as exc:
        return {**result, "mode": "failed", "detail": str(exc)[:200]}
