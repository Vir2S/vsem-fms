"""HTTP preconditions for authenticated file and metadata representations."""
import re
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime

from fastapi import HTTPException, Response
from starlette.datastructures import Headers

_TAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e\x80-\xff]*"')
PRECONDITION_PARAMETERS = [
    {"name": name, "in": "header", "required": False, "schema": {"type": "string"}}
    for name in ("If-Match", "If-Unmodified-Since", "If-None-Match", "If-Modified-Since")
]
PRECONDITION_RESPONSES = {
    304: {"description": "Not modified"},
    412: {"description": "Precondition failed"},
}


def _tags(value: str) -> list[str]:
    if value.strip() == "*":
        return ["*"]
    # Commas are legal within opaque tags; splitting on commas is incorrect.
    tags = []
    pos = 0
    while pos < len(value):
        while pos < len(value) and value[pos] in " \t,":
            pos += 1
        if pos == len(value):
            break
        match = _TAG.match(value, pos)
        if match is None:
            raise HTTPException(400, "Invalid conditional entity tag header.")
        tags.append(match.group())
        pos = match.end()
        while pos < len(value) and value[pos] in " \t":
            pos += 1
        if pos < len(value) and value[pos] != ",":
            raise HTTPException(400, "Invalid conditional entity tag header.")
    if not tags:
        raise HTTPException(400, "Invalid conditional entity tag header.")
    return tags


def _date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        result = parsedate_to_datetime(value)
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
        return result.astimezone(timezone.utc).replace(microsecond=0)
    except (ValueError, TypeError, OverflowError):
        return None


def file_validators(metadata: dict[str, object]) -> dict[str, str]:
    modified = datetime.fromisoformat(str(metadata["modified_at"]).replace("Z", "+00:00"))
    return {
        "ETag": f'"sha256:{metadata["sha256"]}"',
        "Last-Modified": format_datetime(modified.astimezone(timezone.utc), usegmt=True),
        "X-Checksum-SHA256": str(metadata["sha256"]),
        "Cache-Control": "private, no-cache",
        "Vary": "X-API-Key",
    }


def precondition_status(headers: Headers, validators: dict[str, str], *, method: str = "GET") -> int | None:
    """Evaluate RFC 9110 ordering for an existing representation."""
    etag = validators["ETag"]
    modified = _date(validators.get("Last-Modified"))
    if_match = headers.getlist("if-match")
    if if_match:
        tags = _tags(",".join(if_match))
        if "*" not in tags and etag not in tags:
            return 412
    elif modified is not None:
        since = _date(headers.get("if-unmodified-since"))
        if since is not None and modified > since:
            return 412

    if_none = headers.getlist("if-none-match")
    if if_none:
        tags = _tags(",".join(if_none))
        if "*" in tags or any(tag.removeprefix("W/") == etag for tag in tags):
            return 304 if method in {"GET", "HEAD"} else 412
    elif method in {"GET", "HEAD"} and modified is not None:
        since = _date(headers.get("if-modified-since"))
        if since is not None and modified <= since:
            return 304
    return None


def conditional_result(headers: Headers, validators: dict[str, str], *, method: str = "GET") -> Response | None:
    code = precondition_status(headers, validators, method=method)
    if code is not None:
        # Do not reuse the original Content-Length or Content-Type on an empty response.
        return Response(status_code=code, headers=validators)
    return None
