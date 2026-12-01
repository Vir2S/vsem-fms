"""Folder inventory and confirmed deletion response models."""
from pydantic import BaseModel


class FolderSummary(BaseModel):
    storage_id: str
    file_count: int
    used_bytes: int


class FolderList(BaseModel):
    folders: list[FolderSummary]


class ParentFolderSummary(FolderSummary):
    folder: str
    subfolders: list[FolderSummary]


class SubfolderSummary(FolderSummary):
    folder: str
    subfolder: str


class FolderDeletionResponse(BaseModel):
    deleted_count: int
