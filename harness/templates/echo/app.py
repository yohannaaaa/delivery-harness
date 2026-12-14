"""Fallback app used when no domain playbook matches (and by the contract check).
It acknowledges every delivery without acting on the world."""


def handle(delivery, ctx):
    kind = delivery.get("kind", "?")
    return {"status": "handled", "summary": f"received {kind}; no action configured for this product yet"}
