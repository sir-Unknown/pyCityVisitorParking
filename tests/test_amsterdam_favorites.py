from __future__ import annotations

import importlib
from typing import Any

import pytest

from pycityvisitorparking.exceptions import NotFoundError, ValidationError
from pycityvisitorparking.models import Favorite
from pycityvisitorparking.provider.loader import ProviderManifest

Provider = importlib.import_module("pycityvisitorparking.provider.amsterdam.api").Provider


def _provider(favorites: list[Favorite]) -> tuple[Any, list[tuple[str, Any]]]:
    manifest = ProviderManifest(
        id="amsterdam",
        name="Amsterdam",
        favorite_update_fields=("license_plate", "name"),
        reservation_update_fields=("end_time",),
    )
    provider = Provider(object(), manifest)  # type: ignore[arg-type]
    calls: list[tuple[str, Any]] = []

    async def request_json(method: str, path: str, *, json: Any = None, **_: Any) -> Any:
        calls.append(("add", json))
        favorites.append(Favorite(id="new", name=json["description"], license_plate=json["vrn"]))
        return {"code": 201}

    async def request_text(method: str, path: str, **_: Any) -> str:
        calls.append(("delete", path))
        favorites[:] = [item for item in favorites if f"/{item.id}/" not in path]
        return ""

    async def list_favorites() -> list[Favorite]:
        return list(favorites)

    provider._request_json = request_json  # type: ignore[method-assign]
    provider._request_text = request_text  # type: ignore[method-assign]
    provider.list_favorites = list_favorites  # type: ignore[method-assign]
    return provider, calls


@pytest.mark.asyncio
async def test_update_favorite_removes_old_then_adds_new() -> None:
    favorites = [Favorite(id="old", name="TEST", license_plate="AA12BB")]
    provider, calls = _provider(favorites)

    result = await provider.update_favorite("old", license_plate="aa12cc")

    assert (result.id, result.license_plate, result.name) == ("new", "AA12CC", "TEST")
    assert [kind for kind, _ in calls] == ["delete", "add"]
    assert [item.id for item in favorites] == ["new"]


@pytest.mark.asyncio
async def test_update_favorite_name_only_keeps_plate() -> None:
    favorites = [Favorite(id="old", name="TEST", license_plate="AA12BB")]
    provider, _ = _provider(favorites)

    result = await provider.update_favorite("old", name="Renamed")

    assert (result.id, result.name, result.license_plate) == ("new", "Renamed", "AA12BB")


@pytest.mark.asyncio
async def test_update_favorite_unknown_id_changes_nothing() -> None:
    favorites = [Favorite(id="old", name="TEST", license_plate="AA12BB")]
    provider, calls = _provider(favorites)

    with pytest.raises(NotFoundError):
        await provider.update_favorite("missing", name="x")

    assert calls == []


@pytest.mark.asyncio
async def test_update_favorite_invalid_plate_removes_nothing() -> None:
    favorites = [Favorite(id="old", name="TEST", license_plate="AA12BB")]
    provider, calls = _provider(favorites)

    with pytest.raises(ValidationError):
        await provider.update_favorite("old", license_plate="  ")

    assert calls == []
    assert [item.id for item in favorites] == ["old"]
