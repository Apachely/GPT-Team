"""Export a reviewable legacy-card inventory, or apply explicit per-card rules.

Run after the application's additive schema migration. This script does not
invite or remove members, and never infers quota or duration from a boolean.
"""
import argparse
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app.register.models  # noqa: E402,F401
from app.database import AsyncSessionLocal, close_db  # noqa: E402
from app.models import RedemptionCode  # noqa: E402
from app.services.multi_account_warranty import multi_account_warranty_service as service  # noqa: E402


async def run(args):
    try:
        async with AsyncSessionLocal() as db:
            if args.inventory:
                inventory = await service.migration_inventory(db)
                args.inventory.write_text(json.dumps(inventory, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
                print("Migration inventory saved. Review every card before preparing an apply plan.")
                return
            plan = json.loads(args.plan.read_text(encoding="utf-8-sig"))
            if not isinstance(plan, list) or not plan:
                raise ValueError("The plan must be a nonempty JSON array of explicit per-card configurations")
            seen = set()
            prepared = []
            required = {
                "card_id", "max_redemptions", "max_bindings", "used_redemptions",
                "warranty_start_mode", "warranty_duration_hours", "warranty_started_at",
                "warranty_deadline", "activation_deadline", "history_verified", "note",
            }
            for item in plan:
                if not isinstance(item, dict) or set(item) != required:
                    raise ValueError("Each plan entry must contain exactly the documented migration fields")
                values = dict(item)
                card_id = values.pop("card_id")
                if not isinstance(card_id, int) or isinstance(card_id, bool) or card_id in seen:
                    raise ValueError("card_id must be a unique integer")
                seen.add(card_id)
                for key, minimum, maximum in (
                    ("max_bindings", 1, 1000),
                    ("used_redemptions", 0, None),
                    ("warranty_duration_hours", 1, 87600),
                    ("max_redemptions", 1, None),
                ):
                    value = values[key]
                    if key == "max_redemptions" and value is None:
                        continue
                    if (not isinstance(value, int) or isinstance(value, bool)
                            or value < minimum or (maximum is not None and value > maximum)):
                        raise ValueError(f"Invalid integer configuration: {key}")
                if values["warranty_start_mode"] not in ("creation", "first_success"):
                    raise ValueError("warranty_start_mode must be creation or first_success")
                if (values["max_redemptions"] is not None
                        and values["max_redemptions"] < values["used_redemptions"]):
                    raise ValueError("max_redemptions cannot be below verified used_redemptions")
                for key in ("warranty_started_at", "warranty_deadline", "activation_deadline"):
                    if values[key] is not None:
                        values[key] = datetime.fromisoformat(str(values[key]).replace("Z", "+00:00"))
                        if values[key].tzinfo is None or values[key].utcoffset() is None:
                            raise ValueError(f"{key} must include an explicit timezone")
                if values["history_verified"] is not True or len(str(values["note"]).strip()) < 5:
                    raise ValueError("Every card requires verified history and a written evidence note")
                prepared.append((card_id, values))
            if not args.apply:
                print(f"Plan syntax checked for {len(prepared)} cards. No database changes; use --apply after reviewing the inventory and evidence.")
                return
            for card_id, values in prepared:
                card = await db.get(RedemptionCode, card_id)
                if card is None:
                    raise ValueError(f"Card ID {card_id} does not exist; preceding completed cards remain recorded")
                await service.migrate_card(db, card, **values)
                print(f"Migrated card ID {card_id}; original identity and history retained.")
    finally:
        await close_db()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--inventory", type=Path, help="Write a read-only inventory to this private local JSON file")
    inputs.add_argument("--plan", type=Path, help="Read the explicitly reviewed per-card migration plan")
    parser.add_argument("--apply", action="store_true", help="Apply the plan; omission only checks its syntax")
    args = parser.parse_args()
    if args.apply and not args.plan:
        parser.error("--apply requires --plan")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
