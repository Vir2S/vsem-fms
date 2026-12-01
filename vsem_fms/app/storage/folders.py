"""Internal inventory entries for the existing hashed storage layout."""
from dataclasses import dataclass
import re


_HASH = re.compile(r"[0-9a-f]{64}")


def is_storage_id(value: str) -> bool:
    return _HASH.fullmatch(value) is not None


def is_inventory_file(value: str) -> bool:
    return (bool(value) and value not in {".", ".."}
            and not value.startswith(".upload-")
            and not any(char in value for char in ("/", "\\", "\x00")))


@dataclass(frozen=True, slots=True)
class FolderEntry:
    """One current stored file and its deletion precondition, not a public path."""

    folder_id: str
    subfolder_id: str
    filename: str
    size: int
    identity: tuple[int, ...] | str | None
