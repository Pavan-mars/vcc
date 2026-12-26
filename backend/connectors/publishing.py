"""Publishing connector: pushes an approved brief to the client CMS and third-party placements.

No CMS adapter is built yet, so every publish is a dry run that returns the planned actions.
"""


def publish(client, brief):
    return {"mode": "dry-run", "detail": "No CMS connector configured; actions listed for manual publishing",
            "actions": [{"where": p["where"], "action": p["action"], "status": "queued"}
                        for p in brief["placements"]]}
