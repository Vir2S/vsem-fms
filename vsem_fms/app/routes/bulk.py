"""Bulk file operations with per-item authorization and failure isolation."""
from pathlib import PurePosixPath
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from vsem_fms.app.core.api_keys import APIPrincipal, APIScope
from vsem_fms.app.core.auth import require_scope
from vsem_fms.app.core.bulk import execute_bulk
from vsem_fms.app.routes.copy import _execute_copy
from vsem_fms.app.routes.delete import _execute_delete
from vsem_fms.app.routes.move import MovePrincipal, _execute_move
from vsem_fms.app.schemas.bulk_schemas import (
    BulkCopyItem, BulkCopyRequest, BulkDeleteRequest, BulkLocation, BulkMoveItem,
    BulkMoveRequest, BulkResponse,
)
from vsem_fms.app.services.file_service import FileService

router = APIRouter(prefix="/files", tags=["Files"])
BULK_RESPONSES = {
    200: {"description": "Batch processed; inspect each item's status_code"},
    401: {"description": "Unauthorized"},
    403: {"description": "Required operation scope missing"},
    422: {"description": "Invalid batch; no operations performed"},
}


@router.post("/bulk-delete", summary="Delete multiple files", response_model=BulkResponse,
             response_model_exclude_none=True, responses=BULK_RESPONSES)
async def bulk_delete(
    request: Request,
    principal: Annotated[APIPrincipal, Depends(require_scope(APIScope.FILES_DELETE))],
    file_service: Annotated[FileService, Depends(FileService)],
    data: BulkDeleteRequest,
) -> BulkResponse:
    async def operation(item: BulkLocation) -> str:
        await _execute_delete(request, principal, file_service, *item.parts())
        return str(PurePosixPath(*item.parts()))

    return await execute_bulk(data.items, folders=lambda item: (item.folder,),
                              operation=operation, success_status=204)


@router.post("/bulk-copy", summary="Copy multiple files", response_model=BulkResponse,
             response_model_exclude_none=True, responses=BULK_RESPONSES)
async def bulk_copy(
    request: Request,
    principal: Annotated[APIPrincipal, Depends(require_scope(
        APIScope.FILES_READ, additional_scopes=(APIScope.FILES_WRITE,),
    ))],
    file_service: Annotated[FileService, Depends(FileService)],
    data: BulkCopyRequest,
) -> BulkResponse:
    async def operation(item: BulkCopyItem) -> str:
        return await _execute_copy(request, principal, file_service, item)

    return await execute_bulk(data.items, folders=lambda item: (item.source.folder, item.destination.folder),
                              operation=operation, success_status=201)


@router.post("/bulk-move", summary="Move multiple files", response_model=BulkResponse,
             response_model_exclude_none=True, responses=BULK_RESPONSES)
async def bulk_move(
    request: Request,
    principal: MovePrincipal,
    file_service: Annotated[FileService, Depends(FileService)],
    data: BulkMoveRequest,
) -> BulkResponse:
    async def operation(item: BulkMoveItem) -> str:
        return await _execute_move(request, principal, file_service, item)

    return await execute_bulk(data.items, folders=lambda item: (item.source.folder, item.destination.folder),
                              operation=operation, success_status=201)
