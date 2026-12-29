# Changelog

## Unreleased

- `remove_favorite` raises `ValidationError` for a plate that is not a favorite; it was sent to the portal.

## 0.7.1

- Breaking: the balance is reported in `Permit.balances` as one `MINUTE` balance instead of `remaining_balance` and `balance_unit`; the amount is unchanged.
- `diagnostics()` shows the values of `BlockTimes`, `Balance` and `ZoneCode`; all other values only by type.
- `diagnostics()` also records the XSRF bootstrap (`app.env.js` and the portal page): status, media type and whether the XSRF cookie name was found, or the error.

## 0.6.0

- A `start_reservation` start in the past ("start now") is sent as the current minute, like the official web app; a later start is sent unchanged. See README design decision D1.
- `start_reservation` raises `ProviderError` with `error_code="provider_rejected"` as soon as the create response carries `ErrorMessage`, without the base refetch that ended in "Reservation was not returned by the provider.". The message text stays out of the exception; `detail` holds only the `Result` code.
- Breaking: `fetch_all()` now returns `(permit, reservations, favorites, targets)`; `targets` is always empty because DVS Portal has no reservation targets. Unpack four values instead of three.
- A 2xx HTML response (maintenance or WAF page) instead of JSON raises `ServiceUnavailableError` and is logged at debug level.
- Send `X-XSRF-TOKEN` when the portal issues its request-forgery cookie under a name that `app.env.js` does not declare: if no configured or discovered name matches, any applicable cookie whose name contains `xsrf` is used. This fix was prepared as 0.5.31, which was never published.

## 0.5.30

- Fixed write requests failing with HTTP 401 on portals that publish the XSRF token in the `__Host-Xsrf-DVSPortal` cookie and do not serve `app.env.js` (seen on Rijswijk). The provider now sends that cookie's value as `X-XSRF-TOKEN` by default.

## 0.5.29

- Breaking: the provider no longer exposes `resolved_login_params`. The resolved `permit_media_type_id` is cached internally and reused on reauthentication. The optional `permit_media_type_id` login key is unchanged.
- Log reauthentication, 401/403 responses, the HTML 500 session-expiry signal and HTTP 429/502/503/504 at debug level instead of warning.
- HTTP 429 raises `RateLimitError`, HTTP 502/503/504 raise `ServiceUnavailableError`, and HTTP 404 raises `NotFoundError`. Unsupported updates raise `ProviderError` with `error_code="not_supported"`.

## 0.5.28

- Added the refactored `dvsportal_new` provider package with split session, profile,
  transport, and mapping modules.
- Fixed re-authentication on portals that report an expired session as an HTML HTTP 500
  response (seen on Nijmegen and Groningen). The provider now re-logs in once, including
  the XSRF bootstrap, and retries. A persistent HTML 500, or one during login, is raised as
  `ServiceUnavailableError` instead of an auth failure. Other 5xx responses are unchanged.
