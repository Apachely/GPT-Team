"""
API 路由
处理 AJAX 请求的 API 端点
"""
from fastapi import APIRouter, status
from fastapi.responses import JSONResponse

from app.routes.scoped_api import router as scoped_router


# 创建路由器。Team 刷新已经统一收口到受保护的
# POST /admin/teams/batch-refresh，避免 GET 请求意外修改数据库状态。
router = APIRouter(
    prefix="/api",
    tags=["api"]
)
router.include_router(scoped_router)


@router.get("/teams/{team_id}/refresh")
async def retired_get_refresh(team_id: int):
    """旧 GET 刷新入口明确拒绝，防止书签/爬虫执行写操作。"""
    return JSONResponse(
        status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
        content={
            "success": False,
            "error_code": "method_not_allowed",
            "error": "Team 刷新必须使用管理员批量刷新接口",
        },
        headers={"Allow": "POST"},
    )
