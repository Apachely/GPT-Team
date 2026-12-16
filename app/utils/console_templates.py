"""Opt-in, bounded JSON projections of the existing authenticated page queries.

Only explicitly listed contexts participate. ORM serialization is deliberately
closed: adding a model column cannot accidentally publish it to the console.
"""
from datetime import date, datetime
from decimal import Decimal

from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.engine import Row

from app.models import CardProduct, WarrantyTicket
from app.utils.branding import site_logo_url


PAGE_FIELDS = {
    "admin/index.html": "teams stats pagination search status_filter",
    "admin/codes/index.html": "codes card_products stats list_stats pagination search status_filter",
    "admin/records/index.html": "records stats pagination filters teams search email code team_id status_filter",
    "admin/json_assets/index.html": (
        "json_section json_assets json_jobs json_mailboxes json_job_status_counts "
        "json_query json_status json_status_options json_total json_list_total json_page "
        "json_page_count json_pending_batches json_available_mailboxes json_table_revision json_accounts"
    ),
    "admin/transactions/deliveries.html": "rows q mode total page pages",
    "admin/transactions/support.html": "tickets q state support_states total page pages",
    "admin/settings/index.html": (
        "proxy_enabled proxy log_level webhook_url low_stock_threshold "
        "token_refresh_interval_minutes token_refresh_window_hours token_refresh_client_id "
        "periodic_team_sync_enabled periodic_team_sync_interval_hours periodic_team_sync_days "
        "warranty_auto_kick_enabled warranty_auto_kick_interval_minutes auto_kick_usage_period_days "
        "auto_kick_unauthorized_enabled auto_kick_admin_invited_enabled auto_kick_admin_invited_period_days "
        "default_team_max_members invite_precheck_seats_enabled seat_capacity_margin warranty_expiration_mode redemption_concurrency "
        "epay_recharge_fee_percent epay_merchant_config "
        "delivery_mode agent_registration_enabled turnstile_enabled turnstile_site_key turnstile_secret_configured "
        "ui_theme ui_style smtp_config seat_template admin_profile "
        "redeem_card_purchase_url agent_card_purchase_url "
        "maintenance_enabled maintenance_title maintenance_message maintenance_eta maintenance_contact"
    ),
    "agent/products.html": "products purchase_url purchase_channel pagination",
    "agent/level.html": "level_progress level_history",
    "agent/pricing.html": "pricing direct_count pagination",
    "agent/invites.html": "invite_summary invite_codes pagination can_create create_invite_reason",
    "agent/network.html": "network network_summary pagination filters",
    "agent/orders/list.html": "orders filters pagination order_stats can_view_customer_orders",
    "agent/orders/detail.html": "order",
    "agent/ledger.html": "ledger purchase_url purchase_channel ledger_summary pagination",
    "agent/announcements_manage.html": "",
    "agent/profile.html": "profile",
    "agent/support.html": "tickets support_states pagination",
}
MODEL_FIELDS = {
    CardProduct: (
        "id sku name standard_price seat_type delivery_mode status has_warranty warranty_hours "
        "valid_hours_after_redeem first_redeem_days validity_days seat_allocation_mode delivery_delay_minutes"
    ),
    WarrantyTicket: (
        "id order_id redemption_code_id asset_id requester_type requester_id status reason resolution "
        "handled_at created_at updated_at"
    ),
}
# Defense in depth for the pre-existing dictionary DTOs; secrets have separate,
# explicit reveal/download operations, never automatic page-list projection.
PRIVATE_FIELDS = {
    "password", "password_hash", "api_key", "secret_key", "access_token", "id_token",
    "refresh_token", "session_token", "verification_url", "payload_json",
}


def project_value(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {
            str(key): project_value(item) for key, item in value.items()
            if str(key) not in PRIVATE_FIELDS and not str(key).endswith(("_encrypted", "_hash"))
        }
    if isinstance(value, (list, tuple, Row)):
        return [project_value(item) for item in value]
    fields = MODEL_FIELDS.get(type(value))
    if fields is not None:
        return {field: project_value(getattr(value, field)) for field in fields.split()}
    raise TypeError(f"Console projection not defined for {type(value).__name__}")


class ConsoleTemplates(Jinja2Templates):
    def TemplateResponse(self, *args, **kwargs):
        request = kwargs.get("request", args[0] if args else None)
        name = kwargs.get("name", args[1] if len(args) > 1 else None)
        context = kwargs.get("context", args[2] if len(args) > 2 else None)
        # The settings editor keeps the original value so saving unrelated
        # fields never replaces the uploaded image stored in the database.
        if isinstance(context, dict) and "site_logo" in context and name != "admin/settings/index.html":
            context = {**context, "site_logo": site_logo_url(context["site_logo"])}
            if "context" in kwargs:
                kwargs["context"] = context
            else:
                args = (*args[:2], context, *args[3:])
        if (
            hasattr(request, "headers")
            and request.method == "GET"
            and request.headers.get("x-workspace-data") == "1"
            and name in PAGE_FIELDS
            and isinstance(context, dict)
        ):
            fields = PAGE_FIELDS[name].split() + ["site_name", "site_logo", "app_version"]
            if str(name).startswith("agent/"):
                fields.extend(["agent_summary", "agent_announcements"])
            data = {key: project_value(context[key]) for key in fields if key in context}
            if name == "admin/settings/index.html":
                data["webhook_api_key_configured"] = bool(context.get("api_key"))
            return JSONResponse(data, headers={
                "Cache-Control": "no-store", "Vary": "Accept, X-Workspace-Data",
            })
        return super().TemplateResponse(*args, **kwargs)
