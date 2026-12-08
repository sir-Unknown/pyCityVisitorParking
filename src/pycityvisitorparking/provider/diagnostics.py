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
MAX_KEYS = 20
MAX_LIST_ITEMS = 3
BRIEF_LIST_ITEMS = 1
MAX_SAFE_LIST_ITEMS = 31
MAX_DEPTH = 12
MAX_TEXT_CHARS = 200

_VERSION_SEGMENT_RE = re.compile(r"v\d+")
_MAX_PATH_SEGMENT_CHARS = 32


def sanitize(
    value: Any,
    safe_keys: frozenset[str],
    *,
    list_items: int = MAX_LIST_ITEMS,
    keep: bool = False,
    depth: int = 0,
) -> Any:
    """Return ``value`` with every scalar replaced by its type, except under ``safe_keys``.

    A scalar keeps its value only when it lies below a mapping key in
    ``safe_keys``. ``None`` and booleans are kept everywhere. Lists keep their
    first ``list_items`` items, or ``MAX_SAFE_LIST_ITEMS`` below a safe key so
    a whole schedule stays readable, followed by a count of the omitted ones.
    """
    if depth > MAX_DEPTH:
        return "<nested>"
    if isinstance(value, dict):
        return {
            str(key): sanitize(
                item,
                safe_keys,
                list_items=list_items,
                keep=keep or key in safe_keys,
                depth=depth + 1,
            )
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        limit = MAX_SAFE_LIST_ITEMS if keep else list_items
        items = [
            sanitize(item, safe_keys, list_items=list_items, keep=keep, depth=depth + 1)
            for item in value[:limit]
        ]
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
    """Keep recent provider responses, sanitized when they are recorded.

    Two views are kept. The full view holds the latest ``MAX_ENTRIES``
    individual entries. The brief view holds one entry per request (method and
    redacted path) with a counter: the latest success and, separately, the
    latest failure, so repeated successes never push a failure out. Each view
    keeps at most ``MAX_KEYS`` requests, dropping the least recently seen.

    Raw responses are never stored, so nothing outside ``safe_keys`` can leak
    from memory into a diagnostics download.
    """

    def __init__(self, safe_keys: frozenset[str]) -> None:
        self._safe_keys = safe_keys
        self._entries: deque[dict[str, Any]] = deque(maxlen=MAX_ENTRIES)
        self._successes: dict[tuple[str, str], dict[str, Any]] = {}
        self._failures: dict[tuple[str, str], dict[str, Any]] = {}
        self._total = 0
        self._failed = 0
        self._last_success_at: str | None = None
        self._last_failure_at: str | None = None
        self._failed_by_error: dict[str, int] = {}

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
        """Record one response, or the error that replaced it, and return the full entry.

        Only the media type of ``content_type`` is kept, without parameters.
        """
        timestamp = format_utc_timestamp(at)
        key = (method.upper(), redact_path(url))
        media_type = (content_type or "").split(";", 1)[0].strip().lower()

        def details(list_items: int) -> dict[str, Any]:
            result: dict[str, Any] = {"status": status}
            if media_type:
                result["content_type"] = media_type
            if request is not None:
                result["request"] = sanitize(request, self._safe_keys, list_items=list_items)
            if error is not None:
                result["error"] = error
                if error_code is not None:
                    result["error_code"] = error_code
            else:
                result["response"] = sanitize(response, self._safe_keys, list_items=list_items)
            return result

        entry: dict[str, Any] = {
            "at": timestamp,
            "method": key[0],
            "path": key[1],
            **details(MAX_LIST_ITEMS),
        }
        self._entries.append(entry)
        self._total += 1
        if error is None:
            self._last_success_at = timestamp
            _count(self._successes, key, timestamp, details(BRIEF_LIST_ITEMS))
        else:
            self._failed += 1
            self._last_failure_at = timestamp
            label = error_code or error
            self._failed_by_error[label] = self._failed_by_error.get(label, 0) + 1
            _count(self._failures, key, timestamp, details(BRIEF_LIST_ITEMS))
        return entry

    def entries(self) -> list[dict[str, Any]]:
        """Return a copy of the latest individual entries, oldest first."""
        return copy.deepcopy(list(self._entries))

    def successes(self) -> list[dict[str, Any]]:
        """Return a copy of the latest success per request, least recently seen first."""
        return copy.deepcopy(list(self._successes.values()))

    def failures(self) -> list[dict[str, Any]]:
        """Return a copy of the latest failure per request, least recently seen first."""
        return copy.deepcopy(list(self._failures.values()))

    def summary(self) -> dict[str, Any]:
        """Return counts of every request recorded, including those no longer kept.

        Failures are counted per ``error_code``, or per error type when a
        failure has no code.
        """
        return {
            "total": self._total,
            "failed": self._failed,
            "last_success_at": self._last_success_at,
            "last_failure_at": self._last_failure_at,
            "failed_by_error": dict(self._failed_by_error),
        }


def _count(
    entries: dict[tuple[str, str], dict[str, Any]],
    key: tuple[str, str],
    timestamp: str,
    details: dict[str, Any],
) -> None:
    """Replace the entry of ``key`` with ``details``, counted and moved to the end."""
    previous = entries.pop(key, None)
    if previous is None and len(entries) >= MAX_KEYS:
        del entries[next(iter(entries))]
    entries[key] = {
        "method": key[0],
        "path": key[1],
        "count": previous["count"] + 1 if previous is not None else 1,
        "first_at": previous["first_at"] if previous is not None else timestamp,
        "last_at": timestamp,
        **details,
    }
