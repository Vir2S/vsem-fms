from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from vsem_fms.app.core.api_keys import APIPrincipal, APIScope
from vsem_fms.app.core.auth import authorize_folder_access, require_scope
from vsem_fms.app.exceptions.file_exceptions import (
    CopyStagingSpaceError, FileAlreadyExistsError, FileNotFound, FileSizeError, FileWriteError,
    FolderNotFoundError, InsufficientStorageError, InvalidFileNameError, StorageQuotaExceededError,
)
from vsem_fms.app.schemas.copy_schemas import CopyRequest
from vsem_fms.app.schemas.upload_schemas import UploadResponse
from vsem_fms.app.services.file_service import FileService

router = APIRouter(prefix="/files", tags=["Files"])


@router.post(
    "/copy", summary="Copy a file", status_code=201, response_model=UploadResponse,
    responses={
        400: {"description": "Invalid filename or size limit exceeded"},
        401: {"description": "Unauthorized"},
        403: {"description": "Source or destination access denied"},
        404: {"description": "Source file or folder not found"},
        409: {"description": "Destination already exists or storage conflict"},
        422: {"description": "Invalid logical locations"},
        500: {"description": "File copy failed"},
        507: {"description": "Insufficient storage or destination quota exceeded"},
    },
)
async def copy_file(
    request: Request,
    principal: Annotated[APIPrincipal, Depends(require_scope(
        APIScope.FILES_READ, additional_scopes=(APIScope.FILES_WRITE,),
    ))],
    file_service: Annotated[FileService, Depends(FileService)],
    data: CopyRequest,
) -> UploadResponse:
    path = await _execute_copy(request, principal, file_service, data)
    return UploadResponse(message="File copied successfully.", path=path)


async def _execute_copy(
    request: Request, principal: APIPrincipal, file_service: FileService, data: CopyRequest,
) -> str:
    """Share authorization and error mapping with bulk copy."""
    for location, scope in ((data.source, APIScope.FILES_READ), (data.destination, APIScope.FILES_WRITE)):
        authorize_folder_access(principal, scope, folder=location.folder, subfolder=location.subfolder)
    try:
        return await file_service.copy_file(data, request.app.state.storage_quotas)
    except (FileSizeError, InvalidFileNameError) as exc:
        raise HTTPException(status_code=400, detail=exc.detail) from exc
    except (FileNotFound, FolderNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=exc.detail) from exc
    except FileAlreadyExistsError as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    except (CopyStagingSpaceError, InsufficientStorageError, StorageQuotaExceededError) as exc:
        raise HTTPException(status_code=507, detail=exc.detail) from exc
    except FileWriteError as exc:
        raise HTTPException(status_code=500, detail=exc.detail) from exc
