"""Bounded bulk operation requests and ordered per-item results."""
from pydantic import BaseModel, ConfigDict, Field

from vsem_fms.app.schemas.copy_schemas import CopyRequest, FileLocation, MoveRequest

MAX_BULK_ITEMS = 100


class BulkLocation(FileLocation):
    model_config = ConfigDict(extra="forbid")


class BulkCopyItem(CopyRequest):
    model_config = ConfigDict(extra="forbid")
    source: BulkLocation
    destination: BulkLocation


class BulkMoveItem(MoveRequest):
    model_config = ConfigDict(extra="forbid")
    source: BulkLocation
    destination: BulkLocation


class BulkDeleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[BulkLocation] = Field(min_length=1, max_length=MAX_BULK_ITEMS)


class BulkCopyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[BulkCopyItem] = Field(min_length=1, max_length=MAX_BULK_ITEMS)


class BulkMoveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[BulkMoveItem] = Field(min_length=1, max_length=MAX_BULK_ITEMS)


class BulkItemResult(BaseModel):
    index: int
    status_code: int
    path: str | None = None
    detail: str | None = None
    destination_saved: bool | None = None


class BulkResponse(BaseModel):
    succeeded: int
    failed: int
    results: list[BulkItemResult]
