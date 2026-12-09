# Changelog

## Unreleased

- The parts of the permit's zone with their own paid hours are reservation targets (`reservation_target_selection: "list"`, `reservation_target_paid_hours_only: true`), read from RDW Open Data Parkeren (area manager `518`, areas `T<zone>` and `T<zone><letter>`) ([#173](https://github.com/sir-Unknown/pyCityVisitorParking/issues/173)). The whole zone, with the API's paid hours, is listed first and stays the default; without the open data it is the only target. `start_reservation()` checks a `reservation_target_id` against the list and does not send it to the API.
- A numeric zone code is matched to the RDW areas padded to two digits (zone `1` matches `T01`, `T01A`, ...); the whole-zone target keeps the API's own id.
- `fetch_all()` reads the account once for the permit and the targets.
- `diagnostics()` shows the public RDW open data fields of the paid parking lookup, and its summary holds `parking_zones` (zone, lookup status, number of areas).

## 0.7.1

- Breaking: the balance (`debit_minutes`) is reported in `Permit.balances` as one `MINUTE` balance instead of `remaining_balance` and `balance_unit`; the amount is unchanged.
- `diagnostics()` shows the values of `zone_validity`, `zone` and `debit_minutes`; all other values only by type.

## 0.6.0

- A `start_reservation` start in the past ("start now") is sent as the current time; a later start is sent unchanged. A refused start (`pv74`) raises `ProviderError` with `error_code="provider_rejected"`. See README design decision D1.
- Breaking: `fetch_all()` now returns `(permit, reservations, favorites, targets)`; `targets` is always empty because The Hague has no reservation targets. Unpack four values instead of three.
- Log one debug line (raw type/count, fallback start and end) when the paid hours come from the `zone` fallback.

## 0.5.29

- Breaking: the provider no longer exposes `resolved_login_params`. A `permit_media_type_id` passed to `login()` is cached internally and reused on reauthentication.
- Provider error responses (HTTP 400 with a known error code) raise `ProviderError` with `error_code="provider_rejected"`; unsupported reservation updates use `error_code="not_supported"`.

## 0.5.28

- A 2xx HTML response (maintenance or WAF page) instead of JSON raises `ServiceUnavailableError` and is logged at debug level.
- Map permit zone validity from `zone` when `zone_validity` is missing.

## 0.5.3

- Move manifest update flags into `capabilities` with field lists.

## 0.5.2

- Add `reservation_update_possible` to the provider manifest.

## 0.5.1

- Map PV error codes to readable `ProviderError` messages.
- Drop legacy `permitMediaTypeId` credential alias (use `permit_media_type_id`).
- Remove `zone` fallback when `zone_validity` is empty.
- Require timezone-aware `datetime` values for reservation inputs.

## 0.4.1

- Default `api_uri` to `/api` when omitted.

## 0.4.0

- Require `username` for login (no legacy identifier alias).
- Use `zone.start_time`/`zone.end_time` when `zone_validity` is empty.

## 0.2.0

- Initial The Hague provider implementation.
