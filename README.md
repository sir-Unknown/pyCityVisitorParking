<h1 align="center">
  pyCityVisitorParking
  <br>
  <sub><span style="font-size: 0.7em;">Async Python library for Dutch municipal visitor parking providers</span></sub>
</h1>

<p align="center">
  Provider-agnostic async Python library for Dutch municipal visitor parking systems.
  <br>
  Designed for Home Assistant, but usable in any async Python application.
</p>

<p align="center">
  <a href="https://pypi.org/project/pycityvisitorparking/">
    <img src="https://img.shields.io/pypi/v/pycityvisitorparking" alt="PyPI version">
  </a>
  <a href="https://pypi.org/project/pycityvisitorparking/">
    <img src="https://img.shields.io/pypi/pyversions/pycityvisitorparking" alt="Python versions">
  </a>
  <a href="https://github.com/sir-Unknown/pyCityVisitorParking/actions/workflows/ci.yml">
    <img src="https://github.com/sir-Unknown/pyCityVisitorParking/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI">
  </a>
</p>

> [!TIP]
> Looking for the Home Assistant integration? See: [ha_City-Visitor-Parking](https://github.com/sir-Unknown/ha_City-Visitor-Parking)

---

## About this library

**pyCityVisitorParking** is an async Python library for Dutch municipal visitor parking providers.

It exposes a small provider-agnostic API for:

- provider discovery
- permit lookup
- reservation management
- favorites management

The library is designed primarily for Home Assistant use, but it can also be used directly in any async Python application.

---

## Status

Currently bundled providers:

- DVS Portal
- The Hague
- 2park
- Rotterdam
- Amsterdam (meldcode and pincode login)

Provider manifests are discovered from `src/pycityvisitorparking/provider/` without importing all providers up front.

Provider-specific documentation:

- [DVS Portal](https://github.com/sir-Unknown/pyCityVisitorParking/blob/main/src/pycityvisitorparking/provider/dvsportal/README.md)
- [The Hague](https://github.com/sir-Unknown/pyCityVisitorParking/blob/main/src/pycityvisitorparking/provider/the_hague/README.md)
- [2park](https://github.com/sir-Unknown/pyCityVisitorParking/blob/main/src/pycityvisitorparking/provider/2park/README.md)
- [Rotterdam](https://github.com/sir-Unknown/pyCityVisitorParking/blob/main/src/pycityvisitorparking/provider/rotterdam/README.md)
- [Amsterdam](https://github.com/sir-Unknown/pyCityVisitorParking/blob/main/src/pycityvisitorparking/provider/amsterdam/README.md)

---

## Supported municipalities

For the exact `base_url`, `api_uri`, and provider-specific notes, see the provider README files.

- **DVS Portal**: Apeldoorn, Bloemendaal, Delft, Den Bosch, Doetinchem (via Buha), Groningen, Haarlem, Harlingen, Heemstede, Heerenveen, Heerlen, Hengelo, Katwijk, Leiden, Leidschendam-Voorburg, Middelburg, Nissewaard, Oldenzaal, Rijswijk, Roermond, Schouwen-Duiveland, Sittard-Geleen, Smallingerland, Sudwest-Fryslan, Veere, Venlo, Vlissingen, Waadhoeke, Waalwijk, Weert, Zaanstad, Zevenaar, Zutphen, Zwolle
- **The Hague**: The Hague
- **2park**: Amstelveen, Assen, Bergen op Zoom, Breda, Deventer, Dordrecht, Eindhoven, Emmen, Etten-Leur, Gorinchem, Hardenberg, Harderwijk, Maastricht, Oosterhout, Oss, Roosendaal, Sluis, Terneuzen, Tiel, Veenendaal, Vlaardingen
- **Rotterdam**: Rotterdam
- **Amsterdam**: Amsterdam

---

## Installation

Requires **Python 3.14** or newer.

```bash
pip install pycityvisitorparking
```

---

## Quickstart

```python
import asyncio

from pycityvisitorparking import Client


async def main() -> None:
    async with Client(base_url="https://example", api_uri="/api") as client:
        provider = await client.get_provider("dvsportal")
        await provider.login(credentials={"username": "user", "password": "secret"})

        permit = await provider.get_permit()
        reservations = await provider.list_reservations()

        print(permit)
        print(reservations)


asyncio.run(main())
```

---

## Public API

### Client

`Client` is the main entry point.

- `list_providers()` returns available `ProviderInfo` objects
- `get_provider(provider_id, ...)` loads a specific provider on demand
- `Client` accepts an optional injected `aiohttp.ClientSession`
- if you do not inject a session, the client creates and owns its own session

Configuration options:

- `base_url`: provider base URL
- `api_uri`: optional provider API path
- `timeout`: optional `aiohttp.ClientTimeout`
- `retry_count`: retry count for idempotent GET requests

### Data models

Public data models:

- `ProviderInfo`
- `Permit`
- `PaidHoursBlock`
- `ReservationTarget`
- `Reservation`
- `Favorite`

Model highlights:

- `ProviderInfo` includes `id`, `favorite_update_fields`, `reservation_update_fields`, `balance_units`, `reservation_target_selection`, and `reservation_target_paid_hours_only`
- `Permit` includes `id`, `paid_hours`, `balances`, and an optional display `name`; `balances` is a list of `Balance` (`amount`, `unit`, and an optional UTC ISO 8601 `expires_at` when the balance lapses), at most one per unit with the primary balance first, and empty when the provider reports none
- `PaidHoursBlock` contains UTC ISO 8601 `start_time` and `end_time`
- `ReservationTarget` includes an opaque `id`, a display `name`, an optional `description`, and its own `paid_hours`
- `Reservation` includes `id`, `name`, `license_plate`, `start_time`, `end_time`, and `reservation_target_id` (`None` when the provider has no targets)
- `Favorite` includes `id`, `name`, and `license_plate`

### Standardized behavior

- timestamps are returned as UTC ISO 8601 strings
- license plates are normalized and validated
- the public API stays provider-agnostic
- some update operations may be unsupported by a provider; inspect `favorite_update_fields` and `reservation_update_fields`

### Login and provider state

`login()` takes `username` and `password`, plus the optional keys documented in the provider README (for example a `permit_id` to select a permit).

`list_permits()` returns every permit the account can use, independent of the selected permit. Pass a `Permit.id` from it as `login(permit_id=...)` to act on that permit; without `permit_id` the provider picks one. Providers that cannot list permits return the single permit of `get_permit()`. When the selected permit is no longer available, calls raise `NotFoundError` with `error_code="permit_not_found"` instead of falling back to another permit.

Anything a provider resolves during login (product, location, permit media type, session tokens) stays internal to the provider. It is not part of the public contract and callers do not need to persist or replay it: reauthentication after an expired session reuses that state automatically.

### Reservation targets

Some providers need a choice before a reservation can start, for example a zone or a
parking machine. `ProviderInfo.reservation_target_selection` says how:

- `None`: there is nothing to choose; `start_reservation()` rejects a
  `reservation_target_id` with `ValidationError`.
- `"list"`: pick one of the targets from `await provider.list_reservation_targets()`.
- `"free_input"`: the list holds suggestions such as the default target, and the
  provider also accepts other ids it can resolve itself, such as a number the user
  reads from a machine. An unknown id raises `ValidationError`.

`list_reservation_targets()` returns the default target first and an empty list when the
active permit has nothing to choose. Pass the chosen id as
`start_reservation(..., reservation_target_id=...)`; `None` uses the default target.
`Permit.paid_hours` holds the windows of the default target, and
`ReservationTarget.paid_hours` those of each listed target. The booked target is
returned as `Reservation.reservation_target_id`; updating a reservation never changes it.
`await provider.get_reservation_target(target_id)` returns one target with its
`paid_hours`, for example to show the paid hours of a typed `free_input` id before
starting; an id the provider cannot resolve raises `ValidationError`.
`fetch_all()` returns `(permit, reservations, favorites, targets)`, so a refresh gets the targets without a second round of requests. `fetch_all(reservation_target_ids=[...])` appends the given ids that are not listed, resolved like `get_reservation_target()`, for example a user's favorite targets; ids the provider cannot resolve are skipped. Only `free_input` providers resolve unlisted ids.
Target ids are opaque strings; provider-native values stay inside the provider.

When `ProviderInfo.reservation_target_paid_hours_only` is `True`, the targets only choose
which paid hours apply, for example a part of the permit's zone with its own paid hours.
`start_reservation()` still checks a given `reservation_target_id` against the list, but
the provider books the reservation the same way for every target, and
`Reservation.reservation_target_id` may be `None`. The first target is the provider's own,
wide paid hours (`Permit.paid_hours`); callers can keep the user's choice and use that
target's `paid_hours` instead.

### Diagnostics

`provider.diagnostics()` returns what the provider recently sent and received, for a diagnostics download, without making a request. Paths lose their query and identifiers; values are replaced by their type, except for fields the provider marks as safe (such as paid-hours schedules). By default (`detail="brief"`) it holds one entry per request, identified by method and path, with how often it was made (`count`) and when first and last (`first_at`, `last_at`): `responses` holds the latest successful response of each request, and `failures` the latest failure with its error type and `error_code`, so routine refreshes never push a failure out. Lists keep one item there, except below the safe fields. `diagnostics(detail="full")` returns the latest 20 individual requests as `responses` instead, with three list items. Each entry carries the response's media type. A `summary` holds what the provider derived from the responses, such as how it found the paid hours, and under `requests` how many requests were made and failed, failures per `error_code` (or error type when there is none) and when a request last succeeded and failed. Each request is also logged at debug level (`diagnostics entry {...}`, as in the full view), so the same information is in the debug log when setup failed and no diagnostics download is offered. Credentials, tokens, license plates and other personal data are never included. The content follows the provider's own API and may change in any release: pass it on unchanged and do not read fields from it.

---

## Common usage

### List providers

```python
import asyncio

from pycityvisitorparking import Client


async def main() -> None:
    async with Client() as client:
        for provider in await client.list_providers():
            print(provider.id, provider.reservation_update_fields)


asyncio.run(main())
```

### Manage a reservation

```python
import asyncio
from datetime import datetime, timedelta, timezone

from pycityvisitorparking import Client


async def main() -> None:
    async with Client(base_url="https://example", api_uri="/api") as client:
        provider = await client.get_provider("dvsportal")
        await provider.login(credentials={"username": "user", "password": "secret"})

        start_time = datetime(2024, 5, 1, 9, 0, tzinfo=timezone.utc)
        end_time = start_time + timedelta(hours=2)

        reservation = await provider.start_reservation(
            "12AB34",
            start_time=start_time,
            end_time=end_time,
            name="Visitor",
        )

        print(reservation.id)


asyncio.run(main())
```

### Manage favorites

```python
import asyncio

from pycityvisitorparking import Client, ErrorCode
from pycityvisitorparking.exceptions import ProviderError


async def main() -> None:
    async with Client(base_url="https://example", api_uri="/api") as client:
        provider = await client.get_provider("dvsportal")
        await provider.login(credentials={"username": "user", "password": "secret"})

        favorite = await provider.add_favorite("12AB34", name="Visitor")

        try:
            updated = await provider.update_favorite(favorite.id, name="Visitor 2")
            print(updated)
        except ProviderError as exc:
            if exc.error_code != ErrorCode.NOT_SUPPORTED:
                raise
            print("Favorite updates are not supported by this provider")


asyncio.run(main())
```

Some providers replace a favorite rather than editing it in place. Use the ID
of the returned favorite for subsequent changes. Amsterdam creates the
replacement before removing the original, so a rejected replacement leaves the
original intact. If removal fails after creation, list the favorites before
retrying; both may be present.

---

## Error handling

Public methods raise library exceptions instead of raw `aiohttp` exceptions:

- `AuthError`
- `NetworkError`
- `ValidationError`
- `ProviderError`
- `RateLimitError`
- `ServiceUnavailableError`
- `NotFoundError`
- `TimeoutError`
- `ConfigError`

Exceptions are technical and integration-facing. Branch on the exception type and/or `error_code`, never on the message text. User-facing and translated messages are the responsibility of the integration (for Home Assistant: translation keys), not of this library.

Each exception carries:

- `error_code`: a stable `ErrorCode` value (a `StrEnum`, so it also compares equal to its string)
- `detail`: a technical, PII-free description for logs and diagnostics

Supported error codes:

| `error_code`          | Exception                 | Meaning                                                                   |
| --------------------- | ------------------------- | ------------------------------------------------------------------------- |
| `auth_error`          | `AuthError`               | Invalid credentials, or the session could not be renewed; reauthenticate |
| `network_error`       | `NetworkError`            | Transport failure talking to the provider; retry later                    |
| `timeout`             | `TimeoutError`            | The request timed out; retry later                                        |
| `validation_error`    | `ValidationError`         | Invalid caller input                                                      |
| `config_error`        | `ConfigError`             | Invalid or missing configuration                                          |
| `provider_error`      | `ProviderError`           | Unexpected provider failure or response                                   |
| `rate_limit`          | `RateLimitError`          | The provider rate limit was hit (HTTP 429); retry later                   |
| `service_unavailable` | `ServiceUnavailableError` | The provider is temporarily unavailable (HTTP 502/503/504, maintenance)   |
| `not_found`           | `NotFoundError`           | The requested provider resource does not exist                           |
| `not_supported`       | `ProviderError`           | The operation is not supported by this provider or permit                |
| `provider_rejected`   | `ProviderError`           | The provider refused the action (for example insufficient balance)       |
| `permit_not_found`    | `NotFoundError`           | The account has no usable permit, or not the one selected with `permit_id` |

`TimeoutError` is a subclass of `NetworkError`; `RateLimitError`, `ServiceUnavailableError` and `NotFoundError` are subclasses of `ProviderError`; `ConfigError` is a subclass of `ValidationError`.

`ProviderError` with `error_code="provider_rejected"` means the provider processed the request and refused it, for example because the balance is used up or the time is outside the planning horizon. The session works, so a re-login does not help; `detail` carries the provider's reason when it gives one (without license plates).

Example:

```python
from pycityvisitorparking import Client, ErrorCode
from pycityvisitorparking.exceptions import (
    AuthError,
    NetworkError,
    ProviderError,
    ServiceUnavailableError,
    ValidationError,
)

async with Client(base_url=base_url, api_uri=api_uri) as client:
    try:
        provider = await client.get_provider("dvsportal")
        await provider.login(credentials={"username": "user", "password": "secret"})
        permit = await provider.get_permit()
    except AuthError:
        start_reauth_flow()
    except ValidationError as exc:
        handle_input_error(exc.error_code)
    except NetworkError, ServiceUnavailableError:
        retry_later()
    except ProviderError as exc:
        handle_provider_issue(exc.error_code)
```

---

## Logging

The library logs to the `pycityvisitorparking` logger using the standard Python `logging` module.

- credentials are not logged
- full license plates are not logged
- request context can be attached for clearer diagnostics
- expected, recoverable paths log at debug level: reauthentication after an expired session, transient network failures and timeouts, rate limits (HTTP 429), and temporary gateway errors (HTTP 502/503/504)
- warnings are reserved for unexpected responses that need attention

---

## Development

This repository uses `uv` for local development tasks.

Common checks:

```bash
uv run --group lint ruff check .
uv run --group lint ruff format --check .
uv run --group typecheck pyright
uv run --group test pytest
uv run --group schema python -m pytest -o addopts=-q tests/test_manifest_schema.py
uv build
uvx twine check dist/*
```

Release notes and publishing are handled through GitHub Actions. See [docs/RELEASING.md](docs/RELEASING.md).

---

## Provider development

Providers live under:

```text
src/pycityvisitorparking/provider/<provider_id>/
```

A provider folder typically contains:

```text
src/pycityvisitorparking/provider/<provider_id>/
  manifest.json
  __init__.py
  api.py
  const.py
  README.md
  CHANGELOG.md
```

Related documentation:

- [Provider framework](src/pycityvisitorparking/provider/README.md)
- [Provider template](docs/provider-template/README.md)
- [Provider development guide](docs/provider-development/README.md)

---

## License

MIT. See [LICENSE](LICENSE).
