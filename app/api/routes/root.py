"""Service identification."""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.api.schemas import ServiceInfo
from app.core.config import SERVICE_NAME, SERVICE_TITLE, SERVICE_VERSION

router = APIRouter(tags=["service"])


@router.get("/", summary="Identify this service")
def service_info(request: Request) -> ServiceInfo:
    settings = request.app.state.settings
    # Set by the ASGI server (UVICORN_ROOT_PATH) when the service runs behind the gateway.
    root_path = request.scope.get("root_path", "")
    return ServiceInfo(
        service=SERVICE_NAME,
        name=SERVICE_TITLE,
        version=SERVICE_VERSION,
        environment=settings.app_env,
        docs_url=f"{root_path}/docs",
    )
