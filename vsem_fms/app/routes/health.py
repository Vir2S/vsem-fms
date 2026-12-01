"""Public, minimal infrastructure health endpoints."""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from vsem_fms.app.config import settings
from vsem_fms.app.storage.dependencies import get_storage_backend


router = APIRouter(tags=["Health"])


@router.get("/health/live", summary="Check API process liveness")
async def live() -> JSONResponse:
    return JSONResponse({"status": "alive"}, headers={"Cache-Control": "no-store"})


@router.get(
    "/health/ready",
    summary="Check storage readiness",
    responses={503: {"description": "Storage is not ready"}},
)
async def ready(request: Request) -> JSONResponse:
    available = await request.app.state.storage_readiness.check(
        lambda: get_storage_backend(request), settings.READINESS_TIMEOUT_SECONDS,
    )
    return JSONResponse(
        {"status": "ready" if available else "not_ready"},
        status_code=200 if available else 503,
        headers={"Cache-Control": "no-store"},
    )
