"""Privacy-safe record of recent provider responses for diagnostics downloads."""

from __future__ import annotations

import copy
import re
from collections import deque
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from ..util import format_utc_timestamp

MAX_ENTRIES = 20
MAX_LIST_ITEMS = 3
MAX_SAFE_LIST_ITEMS = 31
MAX_DEPTH = 12
MAX_TEXT_CHARS = 200

_VERSION_SEGMENT_RE = re.compile(r"v\d+")
_MAX_PATH_SEGMENT_CHARS = 32


def sanitize(value: Any, safe_keys: frozenset[str], *, keep: bool = False, depth: int = 0) -> Any:
    """Return ``value`` with every scalar replaced by its type, except under ``safe_keys``.

    A scalar keeps its value only when it lies below a mapping key in
    ``safe_keys``. ``None`` and booleans are kept everywhere. Lists keep their
    first ``MAX_LIST_ITEMS`` items, or ``MAX_SAFE_LIST_ITEMS`` below a safe
    key so a whole schedule stays readable, followed by a count of the omitted ones.
    """
    if depth > MAX_DEPTH:
        return "<nested>"
    if isinstance(value, dict):
        return {
            str(key): sanitize(item, safe_keys, keep=keep or key in safe_keys, depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        limit = MAX_SAFE_LIST_ITEMS if keep else MAX_LIST_ITEMS
        items = [sanitize(item, safe_keys, keep=keep, depth=depth + 1) for item in value[:limit]]
        if len(value) > limit:
            items.append(f"<{len(value) - limit} more>")
        return items
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        if not keep:
            return f"<str:{len(value)}>"
        return (
            value
            if len(value) <= MAX_TEXT_CHARS
            else f"{value[:MAX_TEXT_CHARS]}<+{len(value) - MAX_TEXT_CHARS}>"
        )
    if isinstance(value, int | float):
        return value if keep else f"<{type(value).__name__}>"
    return f"<{type(value).__name__}>"


def redact_path(url: str) -> str:
    """Return the path of ``url`` without query, with identifier-like segments as ``{id}``.

    A segment counts as an identifier when it contains a digit (other than an
    API version such as ``v1``) or is longer than 32 characters.
    """
    segments = urlsplit(url).path.split("/")
    return "/".join(
        "{id}"
        if len(segment) > _MAX_PATH_SEGMENT_CHARS
        or (any(char.isdigit() for char in segment) and not _VERSION_SEGMENT_RE.fullmatch(segment))
        else segment
        for segment in segments
    )


class ResponseRecorder:
    """Keep the most recent provider responses, sanitized when they are recorded.

    Raw responses are never stored, so nothing outside ``safe_keys`` can leak
    from memory into a diagnostics download.
    """

    def __init__(self, safe_keys: frozenset[str]) -> None:
        self._safe_keys = safe_keys
        self._entries: deque[dict[str, Any]] = deque(maxlen=MAX_ENTRIES)

    def record(
        self,
        *,
        at: datetime,
        method: str,
        url: str,
        status: int | None,
        content_type: str | None = None,
        request: Any = None,
        response: Any = None,
        error: str | None = None,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        """Record one response, or the error that replaced it, and return the entry.

        Only the media type of ``content_type`` is kept, without parameters.
        """
        entry: dict[str, Any] = {
            "at": format_utc_timestamp(at),
            "method": method.upper(),
            "path": redact_path(url),
            "status": status,
        }
        media_type = (content_type or "").split(";", 1)[0].strip().lower()
        if media_type:
            entry["content_type"] = media_type
        if request is not None:
            entry["request"] = sanitize(request, self._safe_keys)
        if error is not None:
            entry["error"] = error
            if error_code is not None:
                entry["error_code"] = error_code
        else:
            entry["response"] = sanitize(response, self._safe_keys)
        self._entries.append(entry)
        return entry

    def snapshot(self) -> list[dict[str, Any]]:
        """Return a copy of the recorded entries, oldest first."""
        return copy.deepcopy(list(self._entries))
