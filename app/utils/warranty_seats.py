"""Seat-specific warranty routing, retaining legacy Team defaults."""
from sqlalchemy import func

from app.models import Team


def _field(seat_type):
    if seat_type in ("premium", "prolite"):
        return "warranty_premium_enabled"
    if seat_type in ("standard", "default"):
        return "warranty_standard_enabled"
    raise ValueError("Unsupported warranty seat type")


def team_warranty_enabled(team, seat_type):
    value = getattr(team, _field(seat_type), None)
    return bool(getattr(team, "warranty_seat_enabled", False) if value is None else value)


def warranty_seat_enabled_clause(seat_type, required=True, team_model=Team):
    return func.coalesce(getattr(team_model, _field(seat_type)),
                         team_model.warranty_seat_enabled, False).is_(bool(required))


def team_warranty_fields(team):
    standard = team_warranty_enabled(team, "standard")
    premium = team_warranty_enabled(team, "premium")
    return {"warranty_standard_enabled": standard, "warranty_premium_enabled": premium,
            "warranty_seat_enabled": standard or premium}


def set_team_warranty_fields(team, *, standard=None, premium=None):
    """Materialize both defaults before changing either; never move the other pool."""
    previous = team_warranty_fields(team)
    team.warranty_standard_enabled = previous["warranty_standard_enabled"] if standard is None else bool(standard)
    team.warranty_premium_enabled = previous["warranty_premium_enabled"] if premium is None else bool(premium)
    team.warranty_seat_enabled = team.warranty_standard_enabled or team.warranty_premium_enabled

