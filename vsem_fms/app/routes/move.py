from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from vsem_fms.app.core.api_keys import APIPrincipal, APIScope
from vsem_fms.app.core.auth import authorize_folder_access, require_scope
from vsem_fms.app.exceptions.file_exceptions import (
    MoveIncompleteError, CopyStagingSpaceError, FileAlreadyExistsError, FileNotFound, FileSizeError, FileWriteError,
    FolderNotFoundError, InsufficientStorageError, InvalidFileNameError, StorageQuotaExceededError,
)
from vsem_fms.app.schemas.copy_schemas import MoveRequest, RenameRequest
from vsem_fms.app.schemas.upload_schemas import UploadResponse
from vsem_fms.app.services.file_service import FileService

router = APIRouter(prefix="/files", tags=["Files"])


MOVE_RESPONSES = {
    400: {"description": "Invalid filename or size limit exceeded"},
    401: {"description": "Unauthorized"},
    403: {"description": "Source or destination access denied"},
    404: {"description": "Source file or folder not found"},
    409: {"description": "Destination already exists, source changed, or storage conflict"},
    422: {"description": "Invalid logical locations"},
    500: {"description": "File move failed or source deletion unconfirmed"},
    507: {"description": "Insufficient storage or destination quota exceeded"},
}

MovePrincipal = Annotated[APIPrincipal, Depends(require_scope(
    APIScope.FILES_READ, additional_scopes=(APIScope.FILES_WRITE, APIScope.FILES_DELETE),
))]


@router.post(
    "/move", summary="Move a file", status_code=201, response_model=UploadResponse,
    responses=MOVE_RESPONSES,
)
async def move_file(
    request: Request,
    principal: MovePrincipal,
    file_service: Annotated[FileService, Depends(FileService)],
    data: MoveRequest,
) -> UploadResponse:
    path = await _execute_move(request, principal, file_service, data)
    return UploadResponse(message="File moved successfully.", path=path)


@router.post(
    "/rename", summary="Rename a file", status_code=201, response_model=UploadResponse,
    responses=MOVE_RESPONSES,
)
async def rename_file(
    request: Request,
    principal: MovePrincipal,
    file_service: Annotated[FileService, Depends(FileService)],
    data: RenameRequest,
) -> UploadResponse:
    path = await _execute_move(request, principal, file_service, data.to_move_request())
    return UploadResponse(message="File renamed successfully.", path=path)


async def _execute_move(
    request: Request,
    principal: APIPrincipal,
    file_service: FileService,
    data: MoveRequest,
) -> str:
    """Share authorization and error mapping for both move and rename."""
    for location, scope in ((data.source, APIScope.FILES_READ), (data.source, APIScope.FILES_DELETE),
                            (data.destination, APIScope.FILES_WRITE)):
        authorize_folder_access(principal, scope, folder=location.folder, subfolder=location.subfolder)
    try:
        return await file_service.move_file(data, request.app.state.storage_quotas)
    except MoveIncompleteError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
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
