"""One account-oriented index over registration, authorization and asset work."""
from sqlalchemy import select, literal, union_all, func, case
from app.models import ProvisioningJob, ProvisioningMailbox, ProvisioningBatch, CredentialAsset, AssetReservation, RedemptionCode, CredentialDeliveryRecord
from app.register.models import RegisteredAccount
from app.register.join import list_accounts

def _mask_code(value):
    value = str(value or '').strip()
    return value if len(value) <= 8 else f'{value[:4]}-****-{value[-4:]}'


def _workbench_index():
    """账号/待处理任务/资产的统一视图（窗口函数去重，避免相关子查询笛卡尔积）。"""
    stage = case((CredentialAsset.status == "ready", "stock"), (RegisteredAccount.asset_id.is_not(None), CredentialAsset.status),
        (RegisteredAccount.oauth_status == "running", "processing"),
        (RegisteredAccount.oauth_status != "completed", "oauth"),
        (RegisteredAccount.join_status == "joining", "processing"), else_="workspace")
    accounts = select(literal("account").label("kind"), RegisteredAccount.id.label("object_id"), RegisteredAccount.email.label("email"),
        RegisteredAccount.updated_at.label("updated_at"), stage.label("state"), ProvisioningJob.execution_batch_id.label("batch_id"))
    accounts = accounts.select_from(RegisteredAccount).outerjoin(ProvisioningJob, ProvisioningJob.id == RegisteredAccount.source_job_id).outerjoin(CredentialAsset, CredentialAsset.id == RegisteredAccount.asset_id)
    accounts = accounts.where(RegisteredAccount.archived_at.is_(None))

    rn_job = func.row_number().over(partition_by=ProvisioningMailbox.email_normalized, order_by=ProvisioningJob.id.desc())
    pending = select(literal("job").label("kind"), ProvisioningJob.id.label("object_id"), ProvisioningMailbox.email_normalized.label("email"),
        ProvisioningJob.updated_at.label("updated_at"), case((ProvisioningJob.error_code == "BATCH_CANCELLED", "cancelled"),
            (ProvisioningBatch.state == "paused", "paused"), else_=ProvisioningJob.status).label("state"),
        ProvisioningJob.execution_batch_id.label("batch_id"), rn_job.label("_rn"))
    pending = pending.join(ProvisioningMailbox, ProvisioningMailbox.id == ProvisioningJob.mailbox_id).outerjoin(ProvisioningBatch, ProvisioningBatch.id == ProvisioningJob.execution_batch_id)
    pending = pending.where(~select(RegisteredAccount.id).where(RegisteredAccount.email == ProvisioningMailbox.email_normalized).exists())
    pending = pending.subquery()
    pending = select(pending.c.kind, pending.c.object_id, pending.c.email, pending.c.updated_at, pending.c.state, pending.c.batch_id).select_from(pending).where(pending.c._rn == 1)

    rn_asset = func.row_number().over(partition_by=CredentialAsset.email_normalized, order_by=CredentialAsset.id.desc())
    assets = select(literal("asset").label("kind"), CredentialAsset.id.label("object_id"), CredentialAsset.email_normalized.label("email"),
        CredentialAsset.updated_at.label("updated_at"), CredentialAsset.status.label("state"), literal(None).label("batch_id"), rn_asset.label("_rn"))
    assets = assets.where(CredentialAsset.archived_at.is_(None))
    assets = assets.where(~select(RegisteredAccount.id).where(RegisteredAccount.email == CredentialAsset.email_normalized).exists())
    assets = assets.subquery()
    assets = select(assets.c.kind, assets.c.object_id, assets.c.email, assets.c.updated_at, assets.c.state, assets.c.batch_id).select_from(assets).where(assets.c._rn == 1)

    return union_all(accounts, pending, assets).subquery()


def workbench_account_filters(index, *, query="", status="", batch_id=None):
    # 必须通过 index.c 引用列；通过 Select.c 引用会在部分 SQLAlchemy 版本里
    # 把 FROM 重复渲染成两份，导致笛卡尔积膨胀计数。
    stmt = select(index)
    if query:
        stmt = stmt.where(index.c.email.contains(query, autoescape=True))
    if status == "attention":
        stmt = stmt.where(index.c.state.notin_(("stock", "ready", "delivered", "completed", "cancelled")))
    elif status:
        stmt = stmt.where(index.c.state == status)
    if batch_id:
        stmt = stmt.where(index.c.batch_id == batch_id)
    return stmt


async def matching_account_ids(db, *, query="", status="", batch_id=None, limit=2000):
    """按工作台筛选条件解析全部匹配的账号 ID（跨页全选批量操作）。"""
    index = _workbench_index()
    stmt = workbench_account_filters(index, query=query, status=status, batch_id=batch_id)
    stmt = stmt.where(index.c.kind == "account")
    return [row["object_id"] for row in (await db.execute(stmt.limit(limit))).mappings().all()]


async def page(db, *, query="", status="", page=1, batch_id=None):
    index=_workbench_index()
    stmt=workbench_account_filters(index,query=query,status=status,batch_id=batch_id)
    total=await db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    page=max(1,min(page,max(1,(total+24)//25)))
    selected=(await db.execute(stmt.order_by(index.c.updated_at.desc(),index.c.kind,index.c.object_id.desc()).offset((page-1)*25).limit(25))).mappings().all()
    ids=[row["object_id"] for row in selected if row["kind"]=="account"]
    details={item["id"]:item for item in await list_accounts(db,account_ids=ids)} if ids else {}
    account_asset_ids = [item.get("asset_id") for item in details.values() if item.get("asset_id")]
    account_asset_ids.extend(row["object_id"] for row in selected if row["kind"] == "asset")
    account_asset_ids = list(set(account_asset_ids))
    card_codes = {}
    if account_asset_ids:
        for asset_id, code in (await db.execute(
            select(AssetReservation.asset_id, RedemptionCode.code)
            .join(RedemptionCode, RedemptionCode.id == AssetReservation.redemption_code_id)
            .where(AssetReservation.asset_id.in_(account_asset_ids)).order_by(AssetReservation.id.desc())
        )).all():
            card_codes.setdefault(asset_id, _mask_code(code))
        for asset_id, code in (await db.execute(
            select(CredentialDeliveryRecord.asset_id, RedemptionCode.code)
            .join(RedemptionCode, RedemptionCode.id == CredentialDeliveryRecord.redemption_code_id)
            .where(CredentialDeliveryRecord.asset_id.in_(account_asset_ids)).order_by(CredentialDeliveryRecord.id.desc())
        )).all():
            card_codes.setdefault(asset_id, _mask_code(code))
    items=[]
    labels={"stock":"已形成交付资产","oauth":"待补授权","workspace":"待加入工作区","processing":"执行中","queued":"排队中",
        "paused":"已暂停派发","cancelled":"已取消","completed":"已完成","manual_required":"待处理","retryable_failed":"等待重试",
        "permanent_failed":"未完成","quarantined":"待核验","ready":"成品可售","reserved":"已预留","delivered":"已分配交付","revoked":"已撤销","expired":"已过期"}
    for row in selected:
        item={"kind":row["kind"],"email":row["email"],"stage_label":labels.get(row["state"],row["state"]),"state":row["state"],
            "execution_batch_id":row["batch_id"],"updated_at":str(row["updated_at"])}
        if row["kind"]=="account":
            item.update(details[row["object_id"]])
            item["account_id"]=row["object_id"]
            item["card_code"] = card_codes.get(item.get("asset_id"))
            item["error"]=item.get("oauth_error")
            if item.get("asset_id"):
                item["sell_status_label"]=labels.get(row["state"],row["state"])
        elif row["kind"]=="job":
            job=await db.get(ProvisioningJob,row["object_id"])
            item.update(id=f"job:{job.id}",job_id=job.id,source_job_id=job.id,job_status=job.status,error=job.error_message,error_code=job.error_code,
                oauth_status_label="未开始",sms_verified_label="未开始",join_status_label="未开始",sell_status_label="未生成成品")
        else:
            asset=await db.get(CredentialAsset,row["object_id"])
            item.update(id=f"asset:{asset.id}",asset_id=asset.id,asset_status=asset.status,error=asset.validation_error,
                oauth_status_label="文件待核验" if asset.status=="quarantined" else "来自成品文件",sms_verified_label="外部导入",
                join_status_label="按文件核验",sell_status_label=labels.get(asset.status,asset.status))
            item["card_code"] = card_codes.get(asset.id)
        items.append(item)
    return {"json_accounts":items,"json_total":total,"json_page":page,"json_status_options":[["attention","待处理"],["processing","执行中"],["queued","排队中"],["oauth","待补授权"],["workspace","待加入工作区"],["quarantined","待核验"]]}
