from pydantic import BaseModel, Field


class FileMetadata(BaseModel):
    """Public metadata exposed for a stored file."""

    filename: str
    size: int
    content_type: str
    modified_at: str
    sha256: str
    custom_metadata: dict[str, str] = Field(default_factory=dict)


class FileMetadataList(BaseModel):
    """Metadata listing for files in a logical folder."""

    files: list[FileMetadata]
