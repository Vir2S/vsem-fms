from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from vsem_fms.app.schemas.upload_schemas import (
    _PATH_SEGMENT_PATTERN,
    _validate_routeable_path_segment,
)


class FileLocation(BaseModel):
    """A logical file location, never a physical storage path."""

    folder: str = Field(min_length=1, pattern=_PATH_SEGMENT_PATTERN)
    subfolder: str = Field(min_length=1, pattern=_PATH_SEGMENT_PATTERN)
    filename: str = Field(min_length=1, pattern=_PATH_SEGMENT_PATTERN)

    @field_validator("folder", "subfolder", "filename")
    @classmethod
    def validate_segment(cls, value: str) -> str:
        return _validate_routeable_path_segment(value)

    @field_validator("filename")
    @classmethod
    def reject_internal_filename(cls, value: str) -> str:
        if value.startswith(".upload-"):
            raise ValueError("Internal upload filenames are reserved.")
        return value

    def parts(self) -> tuple[str, str, str]:
        return self.folder, self.subfolder, self.filename


class CopyRequest(BaseModel):
    """Copy an existing file without deleting its source."""

    source: FileLocation
    destination: FileLocation
    overwrite: bool = Field(default=False, description="Allow replacing the destination file.")

    @model_validator(mode="after")
    def distinct_locations(self) -> "CopyRequest":
        if self.source.parts() == self.destination.parts():
            raise ValueError("Source and destination must differ.")
        return self


class MoveRequest(CopyRequest):
    """Move an existing file after its destination is safely committed."""


class RenameRequest(BaseModel):
    """Change only the filename within its existing logical folder."""

    model_config = ConfigDict(extra="forbid")

    source: FileLocation
    new_filename: str = Field(min_length=1, pattern=_PATH_SEGMENT_PATTERN)
    overwrite: bool = Field(default=False, description="Allow replacing the destination file.")

    @field_validator("new_filename")
    @classmethod
    def validate_new_filename(cls, value: str) -> str:
        return FileLocation.reject_internal_filename(FileLocation.validate_segment(value))

    @model_validator(mode="after")
    def distinct_filename(self) -> "RenameRequest":
        if self.source.filename == self.new_filename:
            raise ValueError("Source and new filename must differ.")
        return self

    def to_move_request(self) -> MoveRequest:
        return MoveRequest(
            source=self.source,
            destination=FileLocation(
                folder=self.source.folder,
                subfolder=self.source.subfolder,
                filename=self.new_filename,
            ),
            overwrite=self.overwrite,
        )
