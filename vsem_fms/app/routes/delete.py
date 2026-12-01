from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from loguru import logger

from vsem_fms.app.core.api_keys import APIPrincipal, APIScope
from vsem_fms.app.core.conditional import PRECONDITION_PARAMETERS
from vsem_fms.app.core.auth import authorize_folder_access, require_scope
from vsem_fms.app.exceptions.file_exceptions import FileNotFound, FolderNotFoundError, InvalidFileNameError
from vsem_fms.app.services.file_service import FileService


router = APIRouter(prefix="/files", tags=["Files"])


@router.delete(
    "/{folder}/{subfolder}/{filename}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a file",
    description="Delete a file by its original logical filename.",
    openapi_extra={"parameters": [p for p in PRECONDITION_PARAMETERS if p["name"] != "If-Modified-Since"]},
    responses={
        412: {"description": "Precondition failed"},
        status.HTTP_401_UNAUTHORIZED: {"description": "Unauthorized"},
        status.HTTP_403_FORBIDDEN: {"description": "Forbidden"},
        status.HTTP_404_NOT_FOUND: {"description": "File or folder not found"},
        status.HTTP_400_BAD_REQUEST: {"description": "Invalid filename"},
    },
)
async def delete_file(
    request: Request,
    principal: Annotated[APIPrincipal, Depends(require_scope(APIScope.FILES_DELETE))],
    file_service: Annotated[FileService, Depends(FileService)],
    folder: str,
    subfolder: str,
    filename: str,
) -> Response:
    await _execute_delete(request, principal, file_service, folder, subfolder, filename, conditional=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _execute_delete(
    request: Request, principal: APIPrincipal, file_service: FileService,
    folder: str, subfolder: str, filename: str, *, conditional: bool = False,
) -> None:
    """Share guarded deletion with the bulk endpoint."""
    authorize_folder_access(principal, APIScope.FILES_DELETE, folder=folder, subfolder=subfolder)
    try:
        async with request.app.state.storage_quotas.guard(folder):
            if conditional and any(name in request.headers for name in ("If-Match", "If-None-Match", "If-Unmodified-Since")):
                await file_service.conditional_delete(folder, subfolder, filename, request.headers)
            else:
                await file_service.delete_file(folder=folder, subfolder=subfolder, filename=filename)
    except (FileNotFound, FolderNotFoundError) as exc:
        logger.warning("Failed to delete file '{}' from {}/{}", filename, folder, subfolder)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=exc.detail) from exc
    except InvalidFileNameError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=exc.detail) from exc
