# CHANGELOG

## Unreleased

- An unknown `favorite_id` raises `ValidationError` for every provider, before anything is changed. Amsterdam's `update_favorite` raised `NotFoundError`, which callers could not tell apart from an HTTP 404. Amsterdam, The Hague and DVS Portal sent the id of `remove_favorite` to the portal unchecked, and The Hague also that of an `update_favorite` with both a plate and a name.
- Demo: an unknown `reservation_id` or `favorite_id` raises `ValidationError` instead of `ProviderError`, and `remove_favorite` no longer accepts an unknown id.

## 0.7.5

- The Hague: the error for a request refused with HTTP 429 names the API's error code and the `Retry-After` header, and the debug log shows the structure of the answer and the known phrases in it, never its text. This shows whether wrong credentials can be told apart from too many requests; both still raise `AuthError`.

## 0.7.4

- Amsterdam: a rejected favorite edit no longer deletes the original. The replacement is created and confirmed first.

## 0.7.3

- Amsterdam: `update_favorite` is supported (`favorite_update_fields` is now `license_plate` and `name`). The old favorite is replaced by a new one, with a new id.
- Add the manifest capability `reservation_target_paid_hours_only` (boolean, default `false`), exposed as `ProviderInfo.reservation_target_paid_hours_only` and `BaseProvider.reservation_target_paid_hours_only`. When `true`, the reservation targets only choose which paid hours apply: `start_reservation()` validates a `reservation_target_id` against the list but does not send it, and `Reservation.reservation_target_id` may be `None`. It requires `reservation_target_selection`; the loader and the manifest schema reject it otherwise.
- The Hague lists the parts of the permit's zone that have their own paid hours as reservation targets ([#173](https://github.com/sir-Unknown/pyCityVisitorParking/issues/173)): the parts and their names from the municipality's permit areas (Den Haag open data), their paid hours from RDW Open Data Parkeren, and parts with the same paid hours as one target. The first target is the whole zone with the API's paid hours, which stays the default and `Permit.paid_hours`.
- The shared `provider.rdw` helper also looks up the paid parking schedules of areas whose id matches a pattern (`RdwPaidParking.paid_areas()`), cached per day with the same backoff as the parking machine lookup, and expands a schedule into local paid windows (`PaidArea.local_windows()`).

## 0.7.2

- `BaseProvider.diagnostics()` is shorter and more concrete ([#172](https://github.com/sir-Unknown/pyCityVisitorParking/issues/172)). It takes `detail`: the default `"brief"` returns one entry per request (method and redacted path) with `count`, `first_at` and `last_at`. `responses` now holds the latest successful response of each request instead of individual requests, and the new `failures` holds the latest failure of each request, kept separately so routine refreshes never push a failure out. Each keeps the 20 most recently seen requests, and lists outside the provider's safe fields keep one item. `detail="full"` returns the previous content: the latest 20 individual requests with three list items. Any other `detail` raises `ValidationError`. In both views `summary.requests` reports how many requests were made and failed, failures per `error_code` (or error type when there is none) and when a request last succeeded and failed; providers must not use the `requests` key in their own summary. The `diagnostics entry` debug log line is unchanged.
- Fix: request payloads in the log no longer show license plates, favorite names or other values. They were masked by a fixed list of field names, which missed provider-native names such as Amsterdam's `vrn` and `description`, The Hague's `license_plate` and `name`, and DVS Portal's `name`, in the debug log and in the warning logged for an unexpected failure. Payloads are now logged like diagnostics: their structure, with values only below the provider's safe fields.
- Fix: the RDW open data lookup (`provider.rdw`) applies a parking machine's registration in an area, and an area's link to a regulation, only within their validity. A registration that starts in the future replaced the current area right away, so its paid hours were used too early. Time frames are now limited to those dates.

## 0.7.1

- Add Amsterdam provider (meldcode and pincode login), based on the reverse engineered Parkeervergunningen Amsterdam API ([#1](https://github.com/sir-Unknown/pyCityVisitorParking/issues/1)). The parking machine is a `free_input` reservation target: the permit's default machine is listed and any other machine number can be passed as `reservation_target_id` ([#64](https://github.com/sir-Unknown/pyCityVisitorParking/issues/64)).
- Restore `scripts/provider_live_check.py` and `scripts/sanitize.py` for provider live checks, as referenced by `docs/provider-development/README.md`. The live check takes `--reservation-target` and prints the provider's reservation targets; `--check-paid-windows` prints the permit's `paid_hours`.
- `scripts/sanitize.py` now sanitizes browser HAR recordings, so a session recorded in the provider's web portal can be shared safely. The provider development guide describes how to record one.
- Add `get_reservation_target(reservation_target_id)` to providers: it returns one target with its `paid_hours`. The base implementation looks the id up in `list_reservation_targets()`; `free_input` providers also resolve other ids, so callers can show the paid hours of a typed id before starting.
- Breaking: a permit can report several balances (for example a time balance and a money balance). `Permit.remaining_balance` and `Permit.balance_unit` are replaced by `Permit.balances`, a list of the new `Balance` model (`amount`, `unit`) with at most one balance per unit, the primary balance first, and an empty list when the provider reports none. Every provider returns its single balance as a one-item list with unchanged amount and unit (2park keeps `unit=None` when the backend sends no currency code). There is no alias for the old fields.
- Providers build `Permit.balances` through the new `BaseProvider._balances()`, which raises `ProviderError` for a unit the provider's manifest does not declare in `balance_units` or for two balances with one unit, so a wrong unit (for example `EUR` for `EURO`) fails instead of being dropped by a caller. 2park leaves a balance with a currency code it does not declare out of the permit and logs it at debug level.
- Demo: the Amsterdam demo permit has a `MINUTE` and a `EURO` balance, so the two-balance case can be tried without a real account.
- Add `BaseProvider.diagnostics()`: the latest 20 provider requests and responses for a diagnostics download, sanitized when they are recorded. Paths lose their query and identifiers, and values are replaced by their type except below the fields a provider lists in `_DIAGNOSTICS_SAFE_KEYS`, so credentials, tokens and personal data stay out. Each entry carries the response's media type, and a failed request its error type and `error_code`; a `summary` holds what the provider derived from the responses. Each entry is also logged at debug level, so an entry that failed to set up, which Home Assistant offers no diagnostics download for, shows them in its debug log. The content follows the provider's API and may change in any release; pass it on unchanged. Providers declare their safe fields; without them only the structure is shown.
- Fix: `BaseProvider.info` now reports the manifest's `balance_units`; it was always empty. `Client.list_providers()` already reported them.
- `fetch_all(reservation_target_ids=[...])` also returns the given reservation targets that are not listed, resolved like `get_reservation_target()`, so a caller can keep a user's favorite targets with their paid hours in every refresh. Ids the provider cannot resolve are skipped; only `free_input` providers resolve unlisted ids.
- `Balance.expires_at`: the UTC ISO 8601 time at which a balance lapses, or `None` when the provider reports none.
- Amsterdam reads paid hours first from the national parking register as published by RDW Open Data Parkeren (`opendata.rdw.nl`, public data, no credentials sent), with the session schedule as fallback. Providers can use the shared `provider.rdw` helper for the same.

## 0.6.1

- Add `BaseProvider.list_permits()`, the optional `Permit.name`, and `ErrorCode.PERMIT_NOT_FOUND` so callers can choose one of several permits of an account and pass it as `login(permit_id=...)`. The default `list_permits()` returns the single permit of `get_permit()`.
- Rotterdam: `login(permit_id=...)` now selects the permit every operation acts on, and `list_permits()` returns every usable permit with its description as `Permit.name`. Before, an account with several permits always used the first one by description, so adding a permit could switch the permit in use ([ha_City-Visitor-Parking#261](https://github.com/sir-Unknown/ha_City-Visitor-Parking/issues/261)). The selection is logged at debug level without ids. Verified with a real account holding two permits.
- 2park: the login debug log no longer contains the product id and parking location.
- Demo: the Rotterdam demo account has a second permit, so permit selection can be tried without a real account.

## 0.6.0

- "Start now" is a provider-owned rule: a `start_reservation` `start_time` at or before the current time means "start now", and the reservation starts now, without a lead, through the shared `BaseProvider._start_not_before_now(start, *, whole_minute)` helper (clock in the overridable `BaseProvider._now()`). DVS Portal, 2park and Rotterdam send the current minute (the official DVS and 2park web apps do the same), The Hague and the demo provider send the current time. A later start is sent unchanged. A backend that rejects the start raises `ProviderError` with `error_code="provider_rejected"`; DVS Portal now does so as soon as the create response carries `ErrorMessage`, instead of ending with "Reservation was not returned by the provider.", and keeps the message text (which can contain the license plate) out of the exception. Integrations pass the requested start unchanged ([ha_City-Visitor-Parking#195](https://github.com/sir-Unknown/ha_City-Visitor-Parking/issues/195)).
- Fix: a manifest `reservation_target_selection` that is not a string (list, object, or explicit `null`) now raises `ProviderError` instead of a raw `TypeError` or being accepted.
- Rotterdam: the lookup of a created reservation that the portal did not echo no longer interpolates the license plate into the XPath; the plate is matched locally.
- Demo: the Rotterdam demo zones keep the still-running overnight paid window of the previous day (for example Saturday 00:30).
- Document the `fetch_all()` four-value return and the HTML-response handling in the 2park, DVS Portal, The Hague and Rotterdam provider changelogs.
- Breaking: rename the chargeable windows of a permit to paid hours: `Permit.zone_validity` -> `Permit.paid_hours`, `ReservationTarget.zone_validity` -> `ReservationTarget.paid_hours`, and `ZoneValidityBlock` -> `PaidHoursBlock` (same `start_time`/`end_time` fields). The helpers follow (`util.filter_chargeable_zone_validity` -> `filter_paid_hours`, `BaseProvider._filter_chargeable_zone_validity` -> `_filter_paid_hours`). Provider payload keys such as The Hague's `zone_validity` are unchanged. There is no alias for the old names.
- Add the read-only `BaseProvider.request_context_name` property, returning the context name set via `set_request_context()` (`None` when unset), so integrations no longer read the private attribute.
- The Hague: when the paid hours come from the `zone` fallback (no `zone_validity` entries), emit one debug log line with the raw type/count and the fallback start and end timestamps. The integration no longer needs to wrap `_map_zone_validity` to log this.
- Breaking: `BaseProvider.fetch_all()` now returns `(permit, reservations, favorites, targets)`; `targets` is the result of `list_reservation_targets()` (empty for providers without targets). Rotterdam fetches the zones once for both the permit windows and the targets instead of twice per refresh. Unpack four values instead of three.
- Add the Rotterdam provider (Mendix based visitor parking portal), with per-reservation zone selection through the generic reservation target contract. Verified with a real permit against the live portal ([ha_City-Visitor-Parking#195](https://github.com/sir-Unknown/ha_City-Visitor-Parking/issues/195)); see its README.
- Add the generic reservation target concept for providers that need a user choice before a reservation can start ([#64](https://github.com/sir-Unknown/pyCityVisitorParking/issues/64)). New `ReservationTarget` model (`id`, `name`, `description`, `paid_hours`), `BaseProvider.list_reservation_targets()`, `start_reservation(..., reservation_target_id=None)`, `Reservation.reservation_target_id`, `ProviderInfo.reservation_target_selection` and the manifest capability `reservation_target_selection` (`list` or `free_input`). Providers without the capability reject any `reservation_target_id` with `ValidationError`; existing providers are otherwise unchanged.
- DVS Portal: send `X-XSRF-TOKEN` when the portal issues its request-forgery cookie under a name that is neither configured nor declared in `app.env.js`. If no known name matches, any applicable cookie whose name contains `xsrf` is used. This fix was prepared as 0.5.31, which was never published.

## 0.5.30

- DVS Portal: fix write requests (reservations, favorites) failing with HTTP 401 on portals that publish the XSRF token in the `__Host-Xsrf-DVSPortal` cookie and do not serve `app.env.js` (Rijswijk). The cookie value is now sent as `X-XSRF-TOKEN` by default ([#128](https://github.com/sir-Unknown/pyCityVisitorParking/issues/128)).

## 0.5.29

- Breaking: remove the provider-specific `RESOLVED_LOCATION` and `RESOLVED_PERMIT_MEDIA_TYPE_ID` exports (and the `pycityvisitorparking.const` module) and `BaseProvider.resolved_login_params`. Provider-resolved login state stays internal and is reused on reauthentication; callers no longer persist or replay it. 2park's `login()` no longer accepts `location` ([#63](https://github.com/sir-Unknown/pyCityVisitorParking/issues/63), [#64](https://github.com/sir-Unknown/pyCityVisitorParking/issues/64)).
- Breaking: remove `user_message` from library exceptions. Exceptions are technical; user-facing and translated messages belong to the integration ([#65](https://github.com/sir-Unknown/pyCityVisitorParking/issues/65)).
- Add the `ErrorCode` `StrEnum` with the supported, stable `error_code` values and document the code-based error contract in the README. Common failure paths now carry a specific code: HTTP 404 raises `NotFoundError`, HTTP 429 raises `RateLimitError`, HTTP 502/503/504 raise `ServiceUnavailableError` (was `NetworkError`), request timeouts raise `TimeoutError`, unsupported operations use `not_supported`, and provider rejections use `provider_rejected` ([#66](https://github.com/sir-Unknown/pyCityVisitorParking/issues/66)).
- Log expected, recoverable paths at debug instead of warning level: reauthentication, 401/403 responses that trigger it, transient network failures and timeouts, HTTP 429/502/503/504, and DVS Portal's HTML session-expiry response ([#67](https://github.com/sir-Unknown/pyCityVisitorParking/issues/67), [#68](https://github.com/sir-Unknown/pyCityVisitorParking/issues/68)).

## 0.5.28

- Security: update locked dependencies to fix open advisories: aiohttp 3.14.5, virtualenv 21.15.6, filelock 4.2.10, idna 3.20, and multidict 7.2.1 ([#107](https://github.com/sir-Unknown/pyCityVisitorParking/pull/107), [#108](https://github.com/sir-Unknown/pyCityVisitorParking/pull/108), [#115](https://github.com/sir-Unknown/pyCityVisitorParking/pull/115)).
- Refresh `uv.lock` so it matches `pyproject.toml` again (`uv lock --check` passes) and bump dev tooling: pylint 4.0.9, pytest 9.1.0, pytest-asyncio 1.4.0, ruff 0.15.18, pyright 1.1.410, pre-commit 4.6.0, and zizmor 1.25.2 ([#115](https://github.com/sir-Unknown/pyCityVisitorParking/pull/115)).
- Update pre-commit hooks (ruff-pre-commit 0.17.3, zizmor-pre-commit 1.32.0, codespell 2.4.3) and the GitHub Actions dependency group (11 updates) ([#113](https://github.com/sir-Unknown/pyCityVisitorParking/pull/113), [#109](https://github.com/sir-Unknown/pyCityVisitorParking/pull/109), [#95](https://github.com/sir-Unknown/pyCityVisitorParking/pull/95), [#97](https://github.com/sir-Unknown/pyCityVisitorParking/pull/97)).
- A 2xx response with an HTML body on a JSON endpoint (maintenance, WAF or error page) now raises `ServiceUnavailableError` instead of a generic `ProviderError` and is logged at debug level instead of warning, so callers can treat it as temporary. Applies to the shared base request, DVS Portal, 2park and The Hague.
- DVS Portal: an expired session that the portal reports as an HTML HTTP 500 response (Nijmegen, Groningen) now triggers one transparent re-login and retry. A persistent HTML 500 raises `ServiceUnavailableError` instead of an auth failure. Thanks [@WouterJN](https://github.com/WouterJN) for the original fix ([#76](https://github.com/sir-Unknown/pyCityVisitorParking/issues/76), [#93](https://github.com/sir-Unknown/pyCityVisitorParking/pull/93), [#119](https://github.com/sir-Unknown/pyCityVisitorParking/pull/119)).
- 2park: recover from an expired session. The provider answers it with HTTP 200 and status `SESSION_TIMEOUT`, which was mapped to a zero balance and no favorites until the integration was reloaded.
- Log the internal "reauth triggered" step at debug instead of warning level; an expired session that is renewed transparently is an expected path.

## 0.5.16

- Fix empty PyPI wheel: remove conflicting `sources` and `include` from hatch wheel build config. The 0.5.15 wheel contained only dist-info metadata due to `sources = ["src"]` conflicting with `packages`-based discovery when building via `uv build` (PEP 517). PyPI does not allow re-uploading the same version, so this fix ships as 0.5.16 ([#20](https://github.com/sir-Unknown/pyCityVisitorParking/issues/20), [#27](https://github.com/sir-Unknown/pyCityVisitorParking/pull/27)).
- Pin `gh-action-pypi-publish` to a commit hash and update to v1.13.0 to avoid supply chain risk from floating action tags.

## 0.5.15

- Add 2park provider: `get_permit`, `list_reservations`, `start_reservation`, `update_reservation` (end_time only), `end_reservation`, `list_favorites`, `add_favorite`, and `remove_favorite`. Thanks [@syphernl](https://github.com/syphernl) for the initial implementation ([#5](https://github.com/sir-Unknown/pyCityVisitorParking/pull/5)).
- DVS Portal / The Hague: align `_request_json`, `_request_text`, and `_request` signatures with `BaseProvider` (`**kwargs`).

## 0.5.14

- Publish releases directly on tag pushes to ensure PyPI publishing runs.

## 0.5.13

- Fix release workflow tag resolution to enable CI PyPI publishing.

## 0.5.12

- Publish GitHub releases automatically after successful tagged CI runs.

## 0.5.11

- Refactor provider request retry handling into the shared base provider.
- Consolidate provider ID helpers and align request tests with shared behavior.
## 0.5.10

- Add structured exception metadata (`error_code`, `detail`, optional `user_message`) for safer client handling.
- Add specialized exception types for rate limits, timeouts, config, not found, and service availability.

## 0.5.9

- Fix release workflow version guard regex to correctly parse `__version__`.

## 0.5.8

- Add Release Drafter configuration and workflow for automated release notes.

## 0.5.7

- Fix DVS Portal reservation update/end and favorite add control flow to ensure consistent returns.
- Add coverage-focused provider tests and negative input validation scenarios.
- Add coverage defaults for pytest, update schema validation to ignore coverage addopts, and add ignore entries for coverage artifacts.

## 0.5.6

- DVS Portal: serialize provider operations with a re-entrant async lock to avoid race conditions.

## 0.5.5

- Add PII-safe logging across client/provider flows with extra diagnostics for retries, reauth, and fallbacks.

## 0.5.4

- DVS Portal: rely on the stored favorite name in remove payloads and reject duplicate plates when adding favorites.
- README/test updates describe the favorite name handling and the live check helper now derives a distinct favorite name.
- The Hague: fallback to `zone.start_time`/`zone.end_time` when `zone_validity` is missing and document the behavior; tests now cover the fallback.

## 0.5.3

- Breaking: replace manifest capability flags with a `capabilities` object and
  expose `favorite_update_fields` / `reservation_update_fields` in `ProviderInfo`.
- DVS Portal: support reservation updates via `reservation/update` with minute-delta conversion.

## 0.5.2

- Add `reservation_update_possible` to provider manifests and `ProviderInfo`.

## 0.5.1

- Breaking: `update_favorite()` now raises `ProviderError` when updates are unsupported.
- Breaking: drop legacy `permitMediaTypeID`/`permitMediaTypeId` credential aliases.
- Breaking: remove The Hague `zone` fallback when `zone_validity` is empty.
- Breaking: remove DVS reservation selection fallback.
- Breaking: reservation start/end inputs now require timezone-aware `datetime` values; string inputs are rejected.
- DVS Portal: fix favorite upsert/remove payloads and accept `Permits[0]` when `Permit` is omitted.
- DVS Portal reservation creation payloads now use Europe/Amsterdam local time with offsets and milliseconds to match API expectations.
- The Hague: map PV error codes to readable `ProviderError` messages.
- Remove the `mask_license_plate` helper from core utilities; the live check script now masks plates locally.
- Dev tooling: pin pip/Hatch/ruff/pytest/twine versions in Hatch envs, CI, and devcontainer.

## 0.4.1

- Default The Hague `api_uri` to `/api` when omitted.

## 0.4.0

- Add async loader helpers for non-blocking manifest access.
- Add a TTL to the manifest cache with refresh controls.
- Document manifest cache behavior and async loader helpers.
- Require `username`/`password` credentials across providers.
- Default DVS Portal `api_uri` to `/DVSWebAPI/api` when omitted.
- Use `zone.start_time`/`zone.end_time` for The Hague when `zone_validity` is empty.

## 0.3.1

- Run provider discovery/import in background threads to avoid blocking the event loop.
- Cache provider manifests to avoid repeated filesystem scans.
- Add UTC normalization assertions for provider timestamp mappings.
- Publish `py.typed` for improved type checking in integrations.
- Document async-safe provider discovery behavior.

## 0.3.0

- Rename `Permit.remaining_time` to `Permit.remaining_balance`.

## 0.2.1

- Add a dedicated PyPI publishing environment to the release workflow.

## 0.2.0

- Add async client facade, provider interface, and provider discovery without imports.
- Add strict public models, normalization utilities, and validation helpers.
- Add manifest schema, loader utilities, and schema validation test.
- Add fallback behavior for favorite updates and zero-provider tests.
- Add documentation updates and pre-commit config for Ruff.
- Add base_url and api_uri support for provider requests using relative paths.
- Add The Hague provider implementation.
- Document DVS Portal municipality endpoints.
