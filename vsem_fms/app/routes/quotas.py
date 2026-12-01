from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel

from vsem_fms.app.config import settings
from vsem_fms.app.core.api_keys import APIPrincipal, APIScope
from vsem_fms.app.core.auth import require_scope
from vsem_fms.app.schemas.upload_schemas import _validate_routeable_path_segment
from vsem_fms.app.storage.base import StorageBackend
from vsem_fms.app.storage.dependencies import get_storage_backend


router = APIRouter(prefix="/quotas", tags=["Storage quotas"])


class QuotaUsageResponse(BaseModel):
    folder: str
    used_bytes: int
    limit_bytes: int | None
    remaining_bytes: int | None


@router.get(
    "/{folder}", response_model=QuotaUsageResponse,
    summary="Get usage across a logical parent folder",
    responses={401: {"description": "Unauthorized"}, 403: {"description": "Forbidden"}},
)
async def get_quota_usage(
    request: Request,
    principal: Annotated[APIPrincipal, Depends(require_scope(APIScope.ADMIN))],
    backend: Annotated[StorageBackend, Depends(get_storage_backend)],
    folder: Annotated[str, Path(min_length=1, pattern=r"^[^/\\\x00]+$")],
) -> QuotaUsageResponse:
    try:
        _validate_routeable_path_segment(folder)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # A subfolder-scoped admin must not see usage of sibling subfolders.
    if principal.folder_prefix is not None and principal.folder_prefix != folder:
        raise HTTPException(status_code=403, detail="API key is not authorized for this operation")
    limit = settings.STORAGE_FOLDER_QUOTAS_BYTES.get(folder)
    if limit is None:
        usage = await backend.get_folder_usage(folder)
    else:
        async with request.app.state.storage_quotas.guard(folder):
            usage = await backend.get_folder_usage(folder)
    return QuotaUsageResponse(
        folder=folder, used_bytes=usage.used_bytes, limit_bytes=limit,
        remaining_bytes=None if limit is None else max(0, limit - usage.used_bytes),
    )
