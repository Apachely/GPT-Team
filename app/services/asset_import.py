"""Determine an imported account's seat grade without guessing from plan names."""
import asyncio
from sqlalchemy import select
from app.models import Team
from app.services.chatgpt import ChatGPTService
from app.services.encryption import encryption_service
from app.services.json_delivery import JsonDeliveryError, asset_seat_type, normalize_email, validate_payload


async def resolve_import(db, payload, email="", seat_type="auto", *, require_live=False):
    payload = validate_payload(payload)
    email = normalize_email(email or payload.get("email"))
    if payload.get("email") and normalize_email(payload["email"]) != email:
        raise JsonDeliveryError("填写邮箱与 JSON 中的邮箱不一致")
    if seat_type not in {"", "auto", "standard", "premium"}:
        raise JsonDeliveryError("席位类型不正确")
    workspace_id = str(payload.get("workspace_account_id") or payload.get("chatgpt_account_id") or payload.get("account_id") or "")
    if len(workspace_id) > 255 or any(c.isspace() for c in workspace_id):
        raise JsonDeliveryError("工作区编号格式不正确")
    detected = asset_seat_type(payload)
    if seat_type in {"standard", "premium"}:
        if detected and detected != seat_type:
            raise JsonDeliveryError("所选席位类型与账号文件不一致")
        if not require_live:
            return email, seat_type, workspace_id, "manual"
    if detected and not require_live:
        return email, detected, workspace_id, "file"
    nested = payload.get("tokens") if isinstance(payload.get("tokens"), dict) else {}
    token = payload.get("access_token") or nested.get("access_token")
    if not token:
        raise JsonDeliveryError("文件未包含明确席位类型或可查询的 Access Token，请核实后手动选择")
    service = ChatGPTService()
    try:
        info = await asyncio.wait_for(service.get_account_info(str(token), db, identifier="asset-import-seat"), timeout=10)
        candidates = [account for account in info.get("accounts", []) if account.get("has_active_subscription")
                      and not account.get("is_deactivated") and not account.get("is_delinquent")
                      and (not workspace_id or account.get("account_id") == workspace_id)]
        if not info.get("success") or len(candidates) != 1:
            raise JsonDeliveryError("无法唯一确认工作区和席位，请核实文件后手动选择类型")
        target = candidates[0]
        workspace_id = str(target["account_id"])
        account = (target.get("seat_meta") or {}).get("account") or {}
        explicit_user_type = account.get("account_user_seat_type") or account.get("current_user_seat_type")
        detected = asset_seat_type({"seat_type": explicit_user_type})
        if not detected:
            team = await db.scalar(select(Team).where(Team.account_id == workspace_id).limit(1))
            if team and team.access_token_encrypted:
                members = await asyncio.wait_for(service.get_members(encryption_service.decrypt_token(team.access_token_encrypted),
                    workspace_id, db, identifier="asset-import-member-seat"), timeout=10)
                from app.services.team import TeamService
                member = next((item for item in members.get("members", []) if TeamService._member_email_from_payload(item) == email), None)
                if members.get("success") and member:
                    detected = asset_seat_type({"seat_type": member.get("seat_type") or member.get("provider_seat_type")})
        if not detected:
            raise JsonDeliveryError("上游没有返回该成员的明确席位类型，请核实后手动选择；未默认按标准入库")
        if require_live and seat_type in {"standard","premium"} and detected!=seat_type:
            raise JsonDeliveryError("实际成员席位与文件声明不一致，未放入可售库存")
        return email, detected, workspace_id, "provider"
    except JsonDeliveryError:
        raise
    except Exception as exc:
        raise JsonDeliveryError("自动识别暂不可用，请核实账号席位后手动选择") from exc
    finally:
        await service.close()
