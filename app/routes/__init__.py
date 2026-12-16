"""路由模块。

The application entry point predates the commerce portal and mounts the
``agent_auth`` router directly.  Keep that public integration stable while
registering the new ``agent_portal`` routes on the same router without a
second ``/agent`` prefix.
"""

from fastapi.responses import HTMLResponse
from fastapi.routing import APIRoute

from . import agent_auth as agent_auth
from . import agent_portal as agent_portal
from .agent_portal import router as agent_portal_router
from .support_conversations import agent_router as support_conversation_router


def _replace_application_status_route() -> None:
    """Keep agent_auth ownership while adding its pending-application context."""
    for index, route in enumerate(list(agent_auth.router.routes)):
        if not isinstance(route, APIRoute):
            continue
        if route.path != "/agent/application-status" or route.methods != {"GET"}:
            continue
        agent_auth.router.routes.pop(index)
        agent_auth.router.add_api_route(
            "/application-status",
            agent_portal.application_status_with_context,
            response_class=HTMLResponse,
            include_in_schema=False,
            name="application_status_page",
        )
        return


def _register_agent_portal_routes() -> None:
    existing = {
        (route.path, tuple(sorted(route.methods or ())))
        for route in agent_auth.router.routes
        if isinstance(route, APIRoute)
    }
    for route in agent_portal_router.routes:
        if not isinstance(route, APIRoute):
            continue
        # Nested routers can be lazy rather than APIRoute entries. Mount this
        # subrouter explicitly below, also avoiding duplicates on older FastAPI.
        if route.endpoint.__module__ == "app.routes.support_conversations":
            continue
        path = route.path
        if path == "/agent":
            path = ""
        elif path.startswith("/agent"):
            path = path[len("/agent"):] or "/"
        key = (path, tuple(sorted(route.methods or ())))
        if key in existing:
            continue
        agent_auth.router.add_api_route(
            path,
            route.endpoint,
            response_model=route.response_model,
            status_code=route.status_code,
            tags=list(route.tags or ()),
            dependencies=list(route.dependencies or ()),
            summary=route.summary,
            description=route.description,
            response_description=route.response_description,
            responses=route.responses,
            deprecated=route.deprecated,
            methods=list(route.methods or ()),
            operation_id=route.operation_id,
            response_model_include=route.response_model_include,
            response_model_exclude=route.response_model_exclude,
            response_model_by_alias=route.response_model_by_alias,
            response_model_exclude_unset=route.response_model_exclude_unset,
            response_model_exclude_defaults=route.response_model_exclude_defaults,
            response_model_exclude_none=route.response_model_exclude_none,
            include_in_schema=route.include_in_schema,
            name=route.name,
            openapi_extra=route.openapi_extra,
        )
        existing.add(key)


_replace_application_status_route()
_register_agent_portal_routes()
agent_auth.router.include_router(support_conversation_router)

__all__ = ["agent_auth"]
