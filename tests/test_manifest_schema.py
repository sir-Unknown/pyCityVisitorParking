import json
from importlib import resources

import jsonschema
import pytest


def test_manifest_schema_validation() -> None:
    root = resources.files("pycityvisitorparking.provider")
    schema = json.loads((root / "manifest.schema.json").read_text(encoding="utf-8"))
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        manifest_path = entry / "manifest.json"
        if not manifest_path.is_file():
            continue
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        jsonschema.validate(instance=data, schema=schema)


def test_manifest_schema_rejects_legacy_capability_flags() -> None:
    root = resources.files("pycityvisitorparking.provider")
    schema = json.loads((root / "manifest.schema.json").read_text(encoding="utf-8"))
    legacy = {
        "id": "legacy",
        "name": "Legacy",
        "capabilities": {
            "favorite_update_fields": [],
            "reservation_update_fields": [],
        },
        "favorite_update_possible": False,
        "reservation_update_possible": True,
    }
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(instance=legacy, schema=schema)


@pytest.mark.parametrize(
    ("value", "valid"), [("list", True), ("free_input", True), ("zones", False)]
)
def test_manifest_schema_restricts_reservation_target_selection(value: str, valid: bool) -> None:
    root = resources.files("pycityvisitorparking.provider")
    schema = json.loads((root / "manifest.schema.json").read_text(encoding="utf-8"))
    manifest = {
        "id": "targets",
        "name": "Targets",
        "capabilities": {
            "favorite_update_fields": [],
            "reservation_update_fields": [],
            "reservation_target_selection": value,
        },
    }
    if valid:
        jsonschema.validate(instance=manifest, schema=schema)
    else:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(instance=manifest, schema=schema)


@pytest.mark.parametrize(
    ("capabilities", "valid"),
    [
        (
            {"reservation_target_selection": "list", "reservation_target_paid_hours_only": True},
            True,
        ),
        ({"reservation_target_paid_hours_only": False}, True),
        ({"reservation_target_paid_hours_only": True}, False),
        (
            {"reservation_target_selection": "list", "reservation_target_paid_hours_only": "yes"},
            False,
        ),
    ],
)
def test_manifest_schema_restricts_reservation_target_paid_hours_only(
    capabilities: dict[str, object], valid: bool
) -> None:
    root = resources.files("pycityvisitorparking.provider")
    schema = json.loads((root / "manifest.schema.json").read_text(encoding="utf-8"))
    manifest = {
        "id": "targets",
        "name": "Targets",
        "capabilities": {
            "favorite_update_fields": [],
            "reservation_update_fields": [],
            **capabilities,
        },
    }
    if valid:
        jsonschema.validate(instance=manifest, schema=schema)
    else:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(instance=manifest, schema=schema)
