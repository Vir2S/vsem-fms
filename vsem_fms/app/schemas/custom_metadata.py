"""Bounded, portable user-defined file attributes."""
import base64
import json
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

MetadataKey = Annotated[str, Field(strict=True, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")]
MetadataValue = Annotated[StrictStr, Field(max_length=256)]


class CustomMetadataRequest(BaseModel):
    """Replace the entire custom metadata map; an empty map clears it."""

    model_config = ConfigDict(extra="forbid")
    custom_metadata: dict[MetadataKey, MetadataValue] = Field(max_length=16)

    @field_validator("custom_metadata")
    @classmethod
    def limit_encoded_size(cls, value: dict[str, str]) -> dict[str, str]:
        if len(encode_metadata(value)) > 1024:
            raise ValueError("Encoded custom metadata must not exceed 1024 bytes.")
        return value


def encode_metadata(value: dict[str, str]) -> bytes:
    """ASCII-safe encoding for S3 HTTP headers and local xattrs."""
    return base64.b64encode(json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def decode_metadata(value: bytes | str) -> dict[str, str]:
    if len(value) > 1024:
        raise ValueError("Invalid stored custom metadata.")
    return CustomMetadataRequest(custom_metadata=json.loads(base64.b64decode(value, validate=True))).custom_metadata
