"""Authenticated Prometheus exposition endpoint."""
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from vsem_fms.app.core.api_keys import APIPrincipal, APIScope
from vsem_fms.app.core.auth import require_scope


router = APIRouter()


@router.get("/metrics", include_in_schema=False)
def scrape_metrics(
    request: Request,
    principal: Annotated[APIPrincipal, Depends(require_scope(APIScope.ADMIN, rate_limited=False))],
) -> Response:
    return Response(
        content=generate_latest(request.app.state.http_metrics.registry),
        headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"},
    )
