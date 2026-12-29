# Changelog

## Unreleased

- An unknown `favorite_id` raises `ValidationError` before anything is sent, also in `remove_favorite` and when `update_favorite` gets both a plate and a name.

## 0.7.5

- A request refused with HTTP 429 still raises `AuthError`, but its message now holds the API's error code and the `Retry-After` header. The debug log also shows the structure of the answer, with values only by type, and which known phrases (such as `rate limit` or `credentials`) it contains. The API answers 429 to wrong credentials and possibly to too many requests; this shows whether the two can be told apart.

## 0.7.3

- The parts of the permit's zone with their own paid hours are reservation targets (`reservation_target_selection: "list"`, `reservation_target_paid_hours_only: true`) ([#173](https://github.com/sir-Unknown/pyCityVisitorParking/issues/173)). The parts and their names come from the municipality's permit areas (Den Haag open data, codes `<zone>` and `<zone><letter>`), their paid hours from RDW Open Data Parkeren (area manager `518`, area `T<code>`); parts with the same paid hours are one target with a combined name. Consumers can format the structured paid hours in their own language. RDW areas that are no permit areas (such as `T10B`, `T10D`) are not listed. The whole zone, with the API's paid hours, is listed first and stays the default; without either open data source it is the only target. `start_reservation()` checks a `reservation_target_id` against the list and does not send it to the API.
- A numeric zone code is matched padded to two digits as well as without a leading zero (zone `1` matches `01`, `01A` and `T01`, `T01A`); the whole-zone target keeps the API's own id.
- `fetch_all()` reads the account once for the permit and the targets.
- `diagnostics()` shows the public open data fields of these lookups (RDW areas, regulations, time frames and fares; municipal `code` and `naam`), and its summary holds `parking_zones` (zone, status of both sources, parts without paid hours, number of targets).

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
