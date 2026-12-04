from __future__ import annotations

import pytest

from pycityvisitorparking.provider.diagnostics import MAX_DEPTH, redact_path, sanitize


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
