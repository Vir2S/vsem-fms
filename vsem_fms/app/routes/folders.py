"""Folder discovery, statistics and explicitly confirmed deletion."""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request

from vsem_fms.app.core.api_keys import APIPrincipal, APIScope
from vsem_fms.app.core.auth import authorize_folder_access, require_scope
from vsem_fms.app.schemas.folder_schemas import (
    FolderDeletionResponse, FolderList, ParentFolderSummary, SubfolderSummary,
)
from vsem_fms.app.schemas.upload_schemas import _PATH_SEGMENT_PATTERN, _validate_routeable_path_segment
from vsem_fms.app.services.folder_service import FolderService

router = APIRouter(prefix="/folders", tags=["Folders"])
Segment = Annotated[str, Path(min_length=1, pattern=_PATH_SEGMENT_PATTERN)]
ListPrincipal = Annotated[APIPrincipal, Depends(require_scope(APIScope.FILES_LIST))]
DeletePrincipal = Annotated[APIPrincipal, Depends(require_scope(APIScope.FILES_DELETE))]
Service = Annotated[FolderService, Depends(FolderService)]
RESPONSES = {401: {"description": "Unauthorized"}, 403: {"description": "Forbidden"},
             404: {"description": "No managed files in the folder"}}
DELETE_RESPONSES = {**RESPONSES, 409: {"description": "Deletion limit or concurrent conflict"},
                    422: {"description": "Invalid path or missing confirmation"}}


def validate_access(principal: APIPrincipal, scope: APIScope, folder: str, subfolder: str | None = None) -> None:
    try:
        _validate_routeable_path_segment(folder)
        if subfolder is not None:
            _validate_routeable_path_segment(subfolder)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if subfolder is None:
        # A subfolder-restricted key must never enumerate or delete its siblings.
        if principal.folder_prefix is not None and principal.folder_prefix != folder:
            raise HTTPException(status_code=403, detail="API key is not authorized for this operation")
    else:
        authorize_folder_access(principal, scope, folder=folder, subfolder=subfolder)


@router.get("", response_model=FolderList, responses=RESPONSES, summary="List populated storage folder IDs")
async def list_folders(
    principal: Annotated[APIPrincipal, Depends(require_scope(APIScope.ADMIN))], service: Service,
) -> FolderList:
    if principal.folder_prefix is not None:
        raise HTTPException(status_code=403, detail="API key is not authorized for this operation")
    return FolderList(folders=service.summarize(await service.inventory()))


@router.get("/{folder}", response_model=ParentFolderSummary, responses=RESPONSES,
            summary="Inspect a logical folder and discover populated subfolder IDs")
async def get_folder(request: Request, principal: ListPrincipal, service: Service, folder: Segment) -> ParentFolderSummary:
    validate_access(principal, APIScope.FILES_LIST, folder)
    async with request.app.state.storage_quotas.guard(folder):
        entries = await service.inventory(folder)
    return ParentFolderSummary(folder=folder, **service.summarize(entries)[0].model_dump(),
                               subfolders=service.summarize(entries, subfolders=True))


@router.get("/{folder}/{subfolder}", response_model=SubfolderSummary, responses=RESPONSES,
            summary="Inspect a logical subfolder")
async def get_subfolder(request: Request, principal: ListPrincipal, service: Service,
                        folder: Segment, subfolder: Segment) -> SubfolderSummary:
    validate_access(principal, APIScope.FILES_LIST, folder, subfolder)
    async with request.app.state.storage_quotas.guard(folder):
        entries = await service.inventory(folder, subfolder)
    return SubfolderSummary(folder=folder, subfolder=subfolder,
                            **service.summarize(entries, subfolders=True)[0].model_dump())


@router.delete("/{folder}", response_model=FolderDeletionResponse, responses=DELETE_RESPONSES,
               summary="Delete all managed files in a logical parent folder")
async def delete_folder(request: Request, principal: DeletePrincipal, service: Service, folder: Segment,
                        confirm: Annotated[Literal["true"], Query(description="Explicit confirmation of recursive deletion")]) -> FolderDeletionResponse:
    validate_access(principal, APIScope.FILES_DELETE, folder)
    async with request.app.state.storage_quotas.guard(folder):
        count = await service.delete(folder)
    return FolderDeletionResponse(deleted_count=count)


@router.delete("/{folder}/{subfolder}", response_model=FolderDeletionResponse, responses=DELETE_RESPONSES,
               summary="Delete all managed files in a logical subfolder")
async def delete_subfolder(request: Request, principal: DeletePrincipal, service: Service,
                           folder: Segment, subfolder: Segment,
                           confirm: Annotated[Literal["true"], Query(description="Explicit confirmation of recursive deletion")]) -> FolderDeletionResponse:
    validate_access(principal, APIScope.FILES_DELETE, folder, subfolder)
    async with request.app.state.storage_quotas.guard(folder):
        count = await service.delete(folder, subfolder)
    return FolderDeletionResponse(deleted_count=count)
