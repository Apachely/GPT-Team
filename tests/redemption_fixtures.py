"""Explicit consent for synthetic card verification in business-flow tests."""
from app.services.redemption_terms import VERSION


async def verify_card(client, session_factory, code, **extras):
    return await client.post("/redeem/verify", json={
        "code": code, "terms_version": VERSION, "terms_accepted": True, **extras,
    })
