"""Admin-only, read-only vendor queries. These settings do not change job runtime."""
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import ValidationError

from app.database import get_db
from app.dependencies.auth import require_super_admin_session
from app.services import sms_catalog as service

router = APIRouter(prefix="/console-api/sms", dependencies=[Depends(require_super_admin_session)])


def response(data):
    return JSONResponse({"success": True, **data}, headers={"Cache-Control": "no-store"})


async def body(request: Request):
    raw = await request.body()
    if len(raw) > 8192:
        raise HTTPException(413, "配置内容过大")
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, UnicodeError):
        raise HTTPException(422, "配置格式不正确") from None


@router.get("/config")
async def configs(db: AsyncSession = Depends(get_db)):
    try:
        result = {}
        from app.services.production_config import load_config as runtime_config, public_config as runtime_public
        runtime, runtime_raw = await runtime_config(db)
        for provider in service.ENDPOINTS:
            config, raw = await service.load_config(db, provider)
            result[provider] = service.public_config(config, raw)
            result[provider]["endpoint"]=service.ENDPOINTS[provider]
            result[provider].update(service.PROVIDER_INFO[provider])
            result[provider]["runtime_has_key"]=bool(runtime.sms_platform==provider and runtime.sms_api_key)
        return response({"providers": result,"runtime":runtime_public(runtime,runtime_raw)})
    except service.CatalogError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/{provider}/config")
async def save(provider: service.Provider, request: Request, db: AsyncSession = Depends(get_db)):
    try:
        return response(await service.save_config(db, provider, await body(request)))
    except service.CatalogError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/disable")
async def disable_runtime_sms(request:Request,db:AsyncSession=Depends(get_db)):
    from app.services.production_config import save_config
    from app.services.audit import enrich_audit_context
    data=await body(request)
    try:
        result=await save_config(db,{"revision":data.get("revision"),"sms_platform":"disabled"})
    except ValueError:
        raise HTTPException(409,"配置已变化，请重新打开后操作") from None
    enrich_audit_context(target_type="setting",message="关闭后续任务的接码通道")
    return response({"runtime":result})


@router.post("/{provider}/catalogue")
async def catalogue(provider: service.Provider, db: AsyncSession = Depends(get_db)):
    try:
        config, _ = await service.load_config(db, provider)
        if not config.api_key:
            from app.services.production_config import load_config
            runtime,_=await load_config(db)
            if runtime.sms_platform==provider:
                config.api_key=runtime.sms_api_key
        if not config.api_key:
            raise service.CatalogError("请先保存 API Key")
        return response(await service.catalogue(provider, config.api_key))
    except service.CatalogError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/{provider}/prices")
async def prices(provider: service.Provider, request: Request, db: AsyncSession = Depends(get_db)):
    try:
        values = await body(request)
        if set(values) - {"service", "country"}:
            raise service.CatalogError("报价查询参数不正确")
        try:
            query = service.CatalogConfig.model_validate(values)
        except ValueError:
            raise service.CatalogError("报价查询参数不正确") from None
        if not query.service:
            raise service.CatalogError("请先选择项目")
        config, _ = await service.load_config(db, provider)
        if not config.api_key:
            from app.services.production_config import load_config
            runtime,_=await load_config(db)
            if runtime.sms_platform==provider:
                config.api_key=runtime.sms_api_key
        return response(await service.quote_catalogue(provider, config.api_key, query.service, query.country))
    except service.CatalogError as exc:
        # Vendor auth errors must not invalidate the administrator's app session.
        raise HTTPException(422, str(exc)) from None


@router.post("/{provider}/apply")
async def apply_to_runtime(provider: service.Provider, request: Request, db: AsyncSession=Depends(get_db)):
    from app.services.production_config import load_config,save_config,revision,SmsOffer
    from app.services.audit import enrich_audit_context
    data=await body(request)
    allowed={"runtime_revision","catalog_revision","service","country","max_price","budget","timeout","reuse_phone","reuse_max","offers"}
    if set(data)-allowed:
        raise HTTPException(422,"接码设置包含无效选项")
    try:
        runtime,raw=await load_config(db)
        config,catalog_raw=await service.load_config(db,provider)
        if data.get("runtime_revision")!=revision(raw) or data.get("catalog_revision")!=service.revision(catalog_raw):
            raise ValueError("配置已被其他页面修改，请重新打开")
        key=config.api_key or (runtime.sms_api_key if runtime.sms_platform==provider else "")
        query=service.CatalogConfig.model_validate({key:data[key] for key in ("service","country","max_price") if key in data})
        if not key or not query.service or not query.country or not query.max_price:
            raise ValueError("请连接平台并选择项目、地区及单号最高价")
        offers = []
        if "offers" in data:
            if not isinstance(data["offers"], list) or not 1 <= len(data["offers"]) <= 20:
                raise ValueError("请选择 1 至 20 条报价")
            offers = [SmsOffer.model_validate(offer) for offer in data["offers"]]
            if offers[0].country != query.country or any(offer.max_price > query.max_price for offer in offers):
                raise ValueError("已选报价超过单号最高价，请重新核对")
            quotes = (await service.quote_catalogue(provider, key, query.service, ranking=False))["rows"]
            for offer in offers:
                if not any(row["country"] == offer.country and row["provider_id"] == offer.provider_id and row["stock"] > 0 and float(row["price"]) <= offer.max_price for row in quotes):
                    raise ValueError(f"地区 {offer.country} 的已选报价已变化或缺货，请刷新后重新选择")
        else:
            quotes=service.prices(await service.vendor_request(provider,key,"getPrices",service=query.service,country=query.country))
            if not any(row["service"]==query.service and row["country"]==query.country and row["stock"]>0 and float(row["price"])<=query.max_price for row in quotes):
                raise ValueError("当前地区没有符合最高价的库存，请重新选择报价")
        result=await save_config(db,{"revision":revision(raw),"sms_platform":provider,"sms_api_key":key,
            "sms_base_url":service.ENDPOINTS[provider],"sms_service":query.service,"sms_country":query.country,
            "sms_max_price":query.max_price,"sms_budget":data.get("budget",0),"sms_offers":[offer.model_dump() for offer in offers],
            "sms_timeout":data.get("timeout",runtime.sms_timeout),"sms_reuse_phone":data.get("reuse_phone",False),
            "sms_phone_success_max":data.get("reuse_max",1)})
        enrich_audit_context(target_type="setting",message="应用接码平台及报价到运行配置",details={"provider":provider,"country":query.country,"service":query.service,"offers":[offer.model_dump() for offer in offers]})
        return response({"runtime":result,"message":"已应用到后续任务；运行中的批次保持原配置"})
    except ValidationError:
        raise HTTPException(422,"接码设置不符合要求：预算需覆盖单号最高价，请检查金额、等待时间和复用次数") from None
    except (ValueError,service.CatalogError) as exc:
        raise HTTPException(422,str(exc)) from None
