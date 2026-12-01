"""Native file metadata with no sidecars or independent object tags."""
import errno
import os
import stat
from contextlib import contextmanager

from vsem_fms.app.exceptions.file_exceptions import StorageBackendError
from vsem_fms.app.schemas.custom_metadata import decode_metadata, encode_metadata

XATTR_NAME = "user.vsem_fms.custom_metadata"
S3_METADATA_KEY = "vsem-custom-metadata"
_NO_ATTRIBUTE = {getattr(errno, "ENODATA", -1), getattr(errno, "ENOATTR", -1)}
_UNSUPPORTED = {errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}


def read_local_metadata(fd: int) -> dict[str, str]:
    if not hasattr(os, "getxattr"):
        return {}
    try:
        raw = os.getxattr(fd, XATTR_NAME)
    except OSError as exc:
        if exc.errno in _NO_ATTRIBUTE | _UNSUPPORTED:
            return {}
        raise StorageBackendError("Unable to read local custom metadata.") from None
    try:
        return decode_metadata(raw)
    except (ValueError, TypeError):
        raise StorageBackendError("Invalid stored custom metadata.") from None


def write_local_metadata(fd: int, value: dict[str, str]) -> None:
    if not hasattr(os, "setxattr"):
        raise StorageBackendError("Local custom metadata requires filesystem xattr support.")
    try:
        if value:
            os.setxattr(fd, XATTR_NAME, encode_metadata(value))
        else:
            try:
                os.removexattr(fd, XATTR_NAME)
            except OSError as exc:
                if exc.errno not in _NO_ATTRIBUTE:
                    raise
    except OSError:
        raise StorageBackendError("Unable to write local custom metadata; check filesystem xattr support.") from None


@contextmanager
def open_regular_file(path: str, *, dir_fd: int | None = None):
    """Pin a regular inode; never follow a final-component symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise StorageBackendError("Custom metadata requires a regular file.")
        yield fd
    finally:
        os.close(fd)


def read_s3_metadata(response: dict) -> dict[str, str]:
    raw = (response.get("Metadata") or {}).get(S3_METADATA_KEY)
    if raw is None:
        return {}
    try:
        return decode_metadata(raw)
    except (ValueError, TypeError):
        raise StorageBackendError("Invalid stored custom metadata.") from None
