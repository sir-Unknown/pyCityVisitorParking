from __future__ import annotations

import importlib
from typing import Any

import pytest

from pycityvisitorparking.exceptions import ProviderError, ValidationError
from pycityvisitorparking.models import Favorite
from pycityvisitorparking.provider.loader import ProviderManifest

Provider = importlib.import_module("pycityvisitorparking.provider.amsterdam.api").Provider


def _provider(
    favorites: list[Favorite],
    *,
    add_error: ProviderError | None = None,
    delete_error: ProviderError | None = None,
    add_visible: bool = True,
) -> tuple[Any, list[tuple[str, Any]]]:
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
        if add_error:
            raise add_error
        if add_visible:
            favorites.append(
                Favorite(id="new", name=json["description"], license_plate=json["vrn"])
            )
        return {"code": 201}

    async def request_text(method: str, path: str, **_: Any) -> str:
        calls.append(("delete", path))
        if delete_error:
            raise delete_error
        favorites[:] = [item for item in favorites if f"/{item.id}/" not in path]
        return ""

    async def list_favorites() -> list[Favorite]:
        return list(favorites)

    provider._request_json = request_json  # type: ignore[method-assign]
    provider._request_text = request_text  # type: ignore[method-assign]
    provider.list_favorites = list_favorites  # type: ignore[method-assign]
    return provider, calls


@pytest.mark.asyncio
async def test_update_favorite_adds_new_before_removing_old() -> None:
    favorites = [Favorite(id="old", name="TEST", license_plate="AA12BB")]
    provider, calls = _provider(favorites)

    result = await provider.update_favorite("old", license_plate="aa12cc")

    assert (result.id, result.license_plate, result.name) == ("new", "AA12CC", "TEST")
    assert [kind for kind, _ in calls] == ["add", "delete"]
    assert [item.id for item in favorites] == ["new"]


@pytest.mark.asyncio
async def test_update_favorite_name_only_keeps_plate() -> None:
    favorites = [
        Favorite(id="old", name="TEST", license_plate="AA12BB"),
        Favorite(id="other", name="Renamed", license_plate="AA12BB"),
    ]
    provider, _ = _provider(favorites)

    result = await provider.update_favorite("old", name="Renamed")

    assert (result.id, result.name, result.license_plate) == ("new", "Renamed", "AA12BB")
    assert [item.id for item in favorites] == ["other", "new"]


@pytest.mark.asyncio
async def test_update_favorite_unknown_id_changes_nothing() -> None:
    favorites = [Favorite(id="old", name="TEST", license_plate="AA12BB")]
    provider, calls = _provider(favorites)

    with pytest.raises(ValidationError, match="favorite_id was not found"):
        await provider.update_favorite("missing", name="x")

    assert calls == []


@pytest.mark.asyncio
async def test_remove_favorite_deletes_only_that_favorite() -> None:
    favorites = [
        Favorite(id="old", name="TEST", license_plate="AA12BB"),
        Favorite(id="other", name="Other", license_plate="AA12CC"),
    ]
    provider, calls = _provider(favorites)

    await provider.remove_favorite("old")

    assert [kind for kind, _ in calls] == ["delete"]
    assert [item.id for item in favorites] == ["other"]


@pytest.mark.asyncio
async def test_remove_favorite_unknown_id_sends_nothing() -> None:
    favorites = [Favorite(id="old", name="TEST", license_plate="AA12BB")]
    provider, calls = _provider(favorites)

    with pytest.raises(ValidationError, match="favorite_id was not found"):
        await provider.remove_favorite("missing")

    assert calls == []
    assert [item.id for item in favorites] == ["old"]


@pytest.mark.asyncio
async def test_update_favorite_invalid_plate_removes_nothing() -> None:
    favorites = [Favorite(id="old", name="TEST", license_plate="AA12BB")]
    provider, calls = _provider(favorites)

    with pytest.raises(ValidationError):
        await provider.update_favorite("old", license_plate="  ")

    assert calls == []
    assert [item.id for item in favorites] == ["old"]


@pytest.mark.asyncio
async def test_update_favorite_keeps_old_when_add_is_rejected() -> None:
    original = Favorite(id="old", name="TEST", license_plate="AA12BB")
    favorites = [original]
    provider, calls = _provider(favorites, add_error=ProviderError("Add rejected"))

    with pytest.raises(ProviderError, match="Add rejected"):
        await provider.update_favorite("old", license_plate="AA12CC")

    assert [kind for kind, _ in calls] == ["add"]
    assert favorites == [original]


@pytest.mark.asyncio
async def test_update_favorite_keeps_old_when_replacement_is_not_visible() -> None:
    original = Favorite(id="old", name="TEST", license_plate="AA12BB")
    favorites = [original, Favorite(id="other", name="Renamed", license_plate="AA12BB")]
    provider, calls = _provider(favorites, add_visible=False)

    with pytest.raises(ProviderError, match="Favorite was not returned"):
        await provider.update_favorite("old", name="Renamed")

    assert [kind for kind, _ in calls] == ["add"]
    assert [item.id for item in favorites] == ["old", "other"]


@pytest.mark.asyncio
async def test_update_favorite_reports_delete_failure_and_leaves_both() -> None:
    favorites = [Favorite(id="old", name="TEST", license_plate="AA12BB")]
    provider, calls = _provider(favorites, delete_error=ProviderError("Delete rejected"))

    with pytest.raises(ProviderError, match="Delete rejected"):
        await provider.update_favorite("old", license_plate="AA12CC")

    assert [kind for kind, _ in calls] == ["add", "delete"]
    assert [(item.id, item.license_plate) for item in favorites] == [
        ("old", "AA12BB"),
        ("new", "AA12CC"),
    ]


@pytest.mark.asyncio
async def test_update_favorite_with_unchanged_values_keeps_id() -> None:
    original = Favorite(id="old", name="TEST", license_plate="AA12BB")
    favorites = [original]
    provider, calls = _provider(favorites)

    result = await provider.update_favorite("old", license_plate="aa-12-bb", name=" TEST ")

    assert result == original
    assert calls == []
