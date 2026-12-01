import hashlib
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse

from vsem_fms.app.core.api_keys import APIPrincipal, APIScope
from vsem_fms.app.core.conditional import (
    PRECONDITION_PARAMETERS, PRECONDITION_RESPONSES, conditional_result, file_validators,
)
from vsem_fms.app.core.auth import authorize_folder_access, require_scope
from vsem_fms.app.core.pagination import MAX_PAGE_SIZE
from vsem_fms.app.exceptions.file_exceptions import (
    FileNotFound,
    FolderNotFoundError,
    InvalidCursorError,
    InvalidFileNameError,
    FileSizeError, InsufficientStorageError, CopyStagingSpaceError,
)
from pydantic import ValidationError

from vsem_fms.app.schemas.copy_schemas import FileLocation
from vsem_fms.app.schemas.custom_metadata import CustomMetadataRequest
from vsem_fms.app.schemas.file_metadata import FileMetadata, FileMetadataList
from vsem_fms.app.schemas.pagination import FileMetadataPage
from vsem_fms.app.services.file_service import FileService


router = APIRouter(prefix="/files", tags=["Files"])


def _metadata_headers(metadata: dict[str, object]) -> dict[str, str]:
    return {
        "Content-Length": str(metadata["size"]),
        "Content-Type": str(metadata["content_type"]),
        **file_validators(metadata),
    }


@router.get(
    "/{folder}/{subfolder}/metadata",
    response_model=FileMetadataPage | FileMetadataList,
    summary="List file metadata",
    description=(
        "Retrieve size, content type, modification time, SHA-256, and custom attributes for files in a folder. "
        "Supplying limit or cursor enables cursor pagination."
    ),
    responses={
        401: {"description": "Unauthorized"},
        403: {"description": "Forbidden"},
        409: {"description": "Concurrent storage conflict"},
    },
)
async def list_metadata(
    principal: Annotated[APIPrincipal, Depends(require_scope(APIScope.FILES_LIST))],
    file_service: Annotated[FileService, Depends(FileService)],
    folder: str,
    subfolder: str,
    limit: Annotated[
        int | None,
        Query(ge=1, le=MAX_PAGE_SIZE, description="Page size. Supplying it enables cursor pagination."),
    ] = None,
    cursor: Annotated[
        str | None,
        Query(min_length=1, max_length=2048, description="Opaque cursor returned by the previous page."),
    ] = None,
) -> FileMetadataPage | FileMetadataList:
    authorize_folder_access(principal, APIScope.FILES_LIST, folder=folder, subfolder=subfolder)
    try:
        if limit is None and cursor is None:
            files = await file_service.list_file_metadata(folder=folder, subfolder=subfolder)
            return FileMetadataList(files=[FileMetadata.model_validate(item) for item in files])

        page = await file_service.list_file_metadata_page(
            folder=folder,
            subfolder=subfolder,
            limit=limit,
            cursor=cursor,
        )
        return FileMetadataPage(
            files=[FileMetadata.model_validate(item) for item in page["files"]],
            has_more=bool(page["has_more"]),
            next_cursor=str(page["next_cursor"]) if page["next_cursor"] is not None else None,
        )
    except InvalidCursorError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail) from exc
    except FolderNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.detail) from exc


@router.get(
    "/{folder}/{subfolder}/{filename}/metadata",
    response_model=FileMetadata,
    summary="Get file metadata",
    description="Retrieve size, content type, modification time, SHA-256, and custom attributes for a file.",
    openapi_extra={"parameters": [p for p in PRECONDITION_PARAMETERS if p["name"] in ("If-Match", "If-None-Match")]},
    responses={
        **PRECONDITION_RESPONSES,
        401: {"description": "Unauthorized"},
        403: {"description": "Forbidden"},
        409: {"description": "Concurrent storage conflict"},
    },
)
async def get_metadata(
    request: Request,
    principal: Annotated[APIPrincipal, Depends(require_scope(APIScope.FILES_READ))],
    file_service: Annotated[FileService, Depends(FileService)],
    folder: str,
    subfolder: str,
    filename: str,
) -> Response:
    authorize_folder_access(principal, APIScope.FILES_READ, folder=folder, subfolder=subfolder)
    try:
        metadata = await file_service.get_file_metadata(folder=folder, subfolder=subfolder, filename=filename)
        response = JSONResponse(FileMetadata.model_validate(metadata).model_dump(mode="json"))
        validators = {
            "ETag": f'"metadata-sha256:{hashlib.sha256(response.body).hexdigest()}"',
            "Cache-Control": "private, no-cache", "Vary": "X-API-Key",
        }
        response.headers.update(validators)
        return conditional_result(request.headers, validators) or response
    except (FileNotFound, FolderNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.detail) from exc
    except InvalidFileNameError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail) from exc


@router.head(
    "/{folder}/{subfolder}/{filename}",
    summary="Get file headers",
    description="Retrieve file metadata as HTTP headers without returning the file body.",
    openapi_extra={"parameters": PRECONDITION_PARAMETERS},
    responses={
        **PRECONDITION_RESPONSES,
        401: {"description": "Unauthorized"},
        403: {"description": "Forbidden"},
        409: {"description": "Concurrent storage conflict"},
    },
)
async def head_file(
    request: Request,
    principal: Annotated[APIPrincipal, Depends(require_scope(APIScope.FILES_READ))],
    file_service: Annotated[FileService, Depends(FileService)],
    folder: str,
    subfolder: str,
    filename: str,
) -> Response:
    authorize_folder_access(principal, APIScope.FILES_READ, folder=folder, subfolder=subfolder)
    try:
        metadata = await file_service.get_file_metadata(folder=folder, subfolder=subfolder, filename=filename)
        result = conditional_result(request.headers, file_validators(metadata), method="HEAD")
        return result or Response(status_code=status.HTTP_200_OK, headers=_metadata_headers(metadata))
    except (FileNotFound, FolderNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.detail) from exc
    except InvalidFileNameError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail) from exc


@router.put(
    "/{folder}/{subfolder}/{filename}/metadata",
    response_model=CustomMetadataRequest,
    summary="Replace custom file metadata",
    description="Replace all custom attributes. Supply an empty map to clear them. File contents are unchanged.",
    responses={
        400: {"description": "File exceeds the configured size limit"},
        401: {"description": "Unauthorized"}, 403: {"description": "Forbidden"},
        404: {"description": "File not found"}, 409: {"description": "Concurrent storage conflict"},
        422: {"description": "Invalid path or attributes"}, 429: {"description": "Rate limit exceeded"},
        502: {"description": "Storage error"}, 503: {"description": "Storage unavailable"},
        504: {"description": "Storage timeout"}, 507: {"description": "Insufficient temporary disk space"},
    },
)
async def replace_metadata(
    request: Request,
    principal: Annotated[APIPrincipal, Depends(require_scope(APIScope.FILES_WRITE))],
    file_service: Annotated[FileService, Depends(FileService)],
    folder: str, subfolder: str, filename: str, data: CustomMetadataRequest,
) -> CustomMetadataRequest:
    authorize_folder_access(principal, APIScope.FILES_WRITE, folder=folder, subfolder=subfolder)
    try:
        FileLocation(folder=folder, subfolder=subfolder, filename=filename)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid logical file location.") from exc
    try:
        async with request.app.state.storage_quotas.guard(folder):
            await file_service.replace_custom_metadata(folder, subfolder, filename, data.custom_metadata)
    except (FileNotFound, FolderNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc
    except FileSizeError as exc:
        raise HTTPException(status_code=400, detail=exc.detail) from exc
    except (InsufficientStorageError, CopyStagingSpaceError) as exc:
        raise HTTPException(status_code=507, detail=exc.detail) from exc
    return data
