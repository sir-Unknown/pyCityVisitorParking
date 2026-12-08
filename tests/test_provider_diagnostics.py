from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from pycityvisitorparking.provider.diagnostics import (
    MAX_DEPTH,
    MAX_KEYS,
    MAX_LIST_ITEMS,
    MAX_SAFE_LIST_ITEMS,
    ResponseRecorder,
    redact_path,
    sanitize,
)

_START = datetime(2030, 1, 1, 10, tzinfo=UTC)


def _at(minute: int) -> datetime:
    return _START + timedelta(minutes=minute)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://e.com/api/v1/client_product/139681", "/api/v1/client_product/{id}"),
        ("https://e.com/api/v2/session/48558643/edit?vrn=AB12CD", "/api/v2/session/{id}/edit"),
        ("https://e.com/reservation/AB-12-CD", "/reservation/{id}"),
        ("https://e.com/xas/", "/xas/"),
        (f"https://e.com/token/{'a' * 40}", "/token/{id}"),
    ],
)
def test_redact_path_drops_query_and_identifiers(url: str, expected: str) -> None:
    assert redact_path(url) == expected


def test_sanitize_keeps_everything_below_a_safe_key() -> None:
    value = {"schedule": {"days": [[{"start": 900}]], "label": "Mon"}, "name": "Jan"}

    assert sanitize(value, frozenset({"schedule"})) == {
        "schedule": {"days": [[{"start": 900}]], "label": "Mon"},
        "name": "<str:3>",
    }


def test_sanitize_shortens_long_safe_text() -> None:
    result = sanitize({"note": "x" * 250}, frozenset({"note"}))

    assert result == {"note": "x" * 200 + "<+50>"}


def test_sanitize_keeps_a_whole_week_below_a_safe_key_but_shortens_other_lists() -> None:
    week = [[{"startTime": 900 + day}] for day in range(7)]
    sessions = list(range(MAX_SAFE_LIST_ITEMS + 2))

    result = sanitize(
        {"schedule": week, "ids": sessions, "history": sessions}, frozenset({"schedule", "history"})
    )

    assert result["schedule"] == week
    assert result["ids"] == [
        *(["<int>"] * MAX_LIST_ITEMS),
        f"<{len(sessions) - MAX_LIST_ITEMS} more>",
    ]
    assert result["history"] == [*sessions[:MAX_SAFE_LIST_ITEMS], "<2 more>"]


def test_sanitize_masks_values_of_unknown_types_and_deep_nesting() -> None:
    nested: object = "leaf"
    for _ in range(MAX_DEPTH + 2):
        nested = {"level": nested}

    result = sanitize({"raw": b"\x00", "deep": nested}, frozenset({"raw", "deep"}))

    assert result["raw"] == "<bytes>"
    inner = result["deep"]
    for _ in range(MAX_DEPTH):
        inner = inner["level"]
    assert inner == "<nested>"


def test_brief_view_keeps_one_list_item_outside_safe_keys_and_all_below() -> None:
    recorder = ResponseRecorder(frozenset({"schedule"}))
    week = [[{"start": 900 + day}] for day in range(7)]

    entry = recorder.record(
        at=_at(0),
        method="get",
        url="https://e.com/permit",
        status=200,
        request={"ids": [1, 2, 3]},
        response={"schedule": week, "sessions": [{"plate": "AB12CD"}] * 4},
    )

    [brief] = recorder.successes()
    assert brief["request"] == {"ids": ["<int>", "<2 more>"]}
    assert brief["response"] == {"schedule": week, "sessions": [{"plate": "<str:6>"}, "<3 more>"]}
    # The full entry, also the one logged, keeps three items.
    assert entry["response"]["sessions"] == [*([{"plate": "<str:6>"}] * 3), "<1 more>"]
    assert recorder.entries() == [entry]


def test_repeated_requests_collapse_per_method_and_path() -> None:
    recorder = ResponseRecorder(frozenset())
    calls = [
        ("GET", "https://e.com/permit/1?plate=AB12CD", 200),
        ("POST", "https://e.com/permit/1", 201),
        ("GET", "https://e.com/permit/2", 200),
        ("GET", "https://e.com/permit/3", 204),
    ]

    for minute, (method, url, status) in enumerate(calls):
        recorder.record(at=_at(minute), method=method, url=url, status=status, response={})

    assert [
        (e["method"], e["path"], e["count"], e["first_at"], e["last_at"], e["status"])
        for e in recorder.successes()
    ] == [
        ("POST", "/permit/{id}", 1, "2030-01-01T10:01:00Z", "2030-01-01T10:01:00Z", 201),
        ("GET", "/permit/{id}", 3, "2030-01-01T10:00:00Z", "2030-01-01T10:03:00Z", 204),
    ]
    assert recorder.failures() == []


def test_each_view_keeps_the_most_recently_seen_requests() -> None:
    recorder = ResponseRecorder(frozenset())
    recorder.record(at=_at(0), method="GET", url="https://e.com/broken", status=500, error="E")
    paths = [f"/{'x' * (n + 1)}" for n in range(MAX_KEYS)]
    for minute, path in enumerate(paths, start=1):
        recorder.record(at=_at(minute), method="GET", url=f"https://e.com{path}", status=200)
    # Seeing the oldest request again keeps it; the next new request evicts the second.
    recorder.record(at=_at(30), method="GET", url="https://e.com/x", status=200)
    recorder.record(at=_at(31), method="GET", url="https://e.com/new", status=200)

    kept = [entry["path"] for entry in recorder.successes()]
    assert kept == [*paths[2:], "/x", "/new"]
    assert [entry["path"] for entry in recorder.failures()] == ["/broken"]

    for minute in range(MAX_KEYS + 1):
        recorder.record(
            at=_at(40 + minute),
            method="DELETE",
            url=f"https://e.com/{'y' * (minute + 1)}",
            status=None,
            error="ClientError",
        )
    failures = recorder.failures()
    assert len(failures) == MAX_KEYS
    assert failures[0]["path"] == "/yy"
    # The summary counts every request, also those no longer kept.
    assert recorder.summary() == {
        "total": 1 + MAX_KEYS + 2 + MAX_KEYS + 1,
        "failed": 1 + MAX_KEYS + 1,
        "last_success_at": "2030-01-01T10:31:00Z",
        "last_failure_at": _format_at(40 + MAX_KEYS),
        "failed_by_error": {"E": 1, "ClientError": MAX_KEYS + 1},
    }


def _format_at(minute: int) -> str:
    return _at(minute).strftime("%Y-%m-%dT%H:%M:%SZ")
