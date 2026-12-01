from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from loguru import logger

from vsem_fms.app.core.api_keys import APIPrincipal, APIScope
from vsem_fms.app.core.auth import authorize_folder_access, require_scope
from vsem_fms.app.core.conditional import PRECONDITION_PARAMETERS, PRECONDITION_RESPONSES
from vsem_fms.app.exceptions.file_exceptions import (
    FileNotFound,
    FolderNotFoundError,
    InvalidFileEncodingError,
    InvalidFileNameError,
)
from vsem_fms.app.services.file_service import FileService


router = APIRouter(prefix="/files", tags=["Files"])


class GuardedContentResponse(Response):
    """Keep the folder guard and snapshot alive until the ASGI body finishes."""

    def __init__(self, request: Request, service: FileService, folder: str, subfolder: str, filename: str):
        super().__init__()
        self.request = request
        self.service = service
        self.location = folder, subfolder, filename

    async def __call__(self, scope, receive, send):
        folder, _, filename = self.location
        try:
            async with self.request.app.state.storage_quotas.guard(folder):
                async with self.service.conditional_content(*self.location, self.request.headers) as response:
                    await response(scope, receive, send)
        except (FileNotFound, FolderNotFoundError) as exc:
            logger.warning("File or folder not found: '{}'", filename)
            raise HTTPException(status_code=404, detail=exc.detail) from exc
        except (InvalidFileEncodingError, InvalidFileNameError) as exc:
            raise HTTPException(status_code=400, detail=exc.detail) from exc


@router.get(
    "/{folder}/{subfolder}/{filename}",
    status_code=status.HTTP_200_OK,
    summary="Get file content",
    description=(
        "Retrieve a file. Supported UTF-8 text files are returned as JSON; "
        "all other files are streamed as downloads."
    ),
    openapi_extra={"parameters": PRECONDITION_PARAMETERS},
    responses={
        **PRECONDITION_RESPONSES,
        409: {"description": "Concurrent storage conflict"},
        status.HTTP_401_UNAUTHORIZED: {"description": "Unauthorized"},
        status.HTTP_403_FORBIDDEN: {"description": "Forbidden"},
        status.HTTP_404_NOT_FOUND: {"description": "File or folder not found"},
        status.HTTP_400_BAD_REQUEST: {"description": "Invalid filename or text encoding"},
    },
)
async def get_file(
    request: Request,
    principal: Annotated[APIPrincipal, Depends(require_scope(APIScope.FILES_READ))],
    file_service: Annotated[FileService, Depends(FileService)],
    folder: str,
    subfolder: str,
    filename: str,
) -> Response:
    authorize_folder_access(principal, APIScope.FILES_READ, folder=folder, subfolder=subfolder)
    return GuardedContentResponse(request, file_service, folder, subfolder, filename)
