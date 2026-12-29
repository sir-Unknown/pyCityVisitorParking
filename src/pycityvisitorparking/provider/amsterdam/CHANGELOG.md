# Changelog

## Unreleased

- An unknown `favorite_id` raises `ValidationError` in `update_favorite` (was `NotFoundError`) and in `remove_favorite`, which now checks the favorite list before it sends the request.

## 0.7.4

- Favorite edits create and confirm the replacement before removing the original. A rejected replacement no longer deletes the original.

## 0.7.3

- Support `update_favorite` for `license_plate` and `name`. Previously the integration could only add a favorite with the new plate, which left the old one in the portal. The portal has no edit endpoint, so the old favorite is removed and the new one added; the favorite gets a new id.

## 0.7.2

- Fix: when RDW registers a parking machine in another area from a future date, the current area's paid hours apply until that date, and the new area's from then on.

## 0.7.1

- Initial Amsterdam provider implementation.
- Expose the parking machine as a `free_input` reservation target: the permit's default machine is listed, any other machine number is resolved to its zone through `paid_parking_zone/get_by_machine_number`, and `Reservation.reservation_target_id` carries the session's machine.
- Document that credentials are the portal's meldcode and pincode.
- Accept additional JWT claim shapes when extracting `client_product_id`.
- Resolve `client_product_id` from permit endpoints when it is missing from the token.
- Use `/v1` permit endpoints when discovering `client_product_id`.
- Follow the 0.6.0 provider API: `Permit.paid_hours`, `start_reservation(..., reservation_target_id=None)`, and a start in the past starts the reservation now.
- Send a parking machine only for permits with `config.can_select_zone`, matching the portal; permits without zone selection no longer fail on a missing machine.
- Report every balance in `Permit.balances`: `time_balance` seconds as whole minutes (`MINUTE`) and `money_balance` cents as euros (`EURO`). A permit with both now reports both; before, the money balance was dropped.
- Derive `paid_hours` from the weekly `time_frame_data` of a single cost calculation instead of one call per day; drop the unverified `validity`/`zone_validity` fallback.
- Raise `ServiceUnavailableError` when the portal reports `NPR is unavailable.`.
- Reject reservation updates and ends for sessions with `can_edit: false` or that are no longer ACTIVE/FUTURE before sending them, matching the portal.
- Move a reservation start before the permit's `validity.started_at` to that moment, matching the portal.
- Read the default parking machine only from `ssp.favorite_machine_number`; drop the unverified `permit`/top-level machine and `zone_id` fallbacks.
- List the machines of open sessions as reservation targets after the default machine, and resolve any machine through `get_reservation_target()`, each with its own `paid_hours`.
- Read a started session or added favorite back from the list when the portal's response lacks its license plate; an ended or edited session is returned from the session read before the change. Previously these succeeded upstream but raised `License plate is empty after normalization.`.
- Request parking sessions newest first (`sort=parking_session_id:desc`), like the portal, so open sessions stay on the first page.
- Calculate `paid_hours` for a one-hour period from now instead of today from midnight; the portal never calculates a period in the past. Log why the paid hours could not be fetched at debug level.
- Use `client_product_id` as `Permit.id` instead of the login `username`, which is the meldcode and therefore a credential.
- Accept weekly clock values as integers or ASCII digit strings without leading zeros, matching the portal; retain strict hour/minute validation and reject booleans and floats.
- Report how many sessions carry a schedule and weekly accepted/rejected block counts with field types and rejection reasons at debug level, without logging machine numbers, response values or arbitrary response keys.
- Read `paid_hours` from the `time_frame_data` of the newest session at the parking machine in the session list, where the portal shows it as the session's time window. The cost calculator returns no schedule, so `paid_hours` were always empty. A machine without sessions has no `paid_hours`; `fetch_all()` reads the session list once.
- `diagnostics()` shows the values of `time_frame_data`, `zone_description`, `machine_number`, `favorite_machine_number`, `time_balance`, `money_balance` and session `status`; all other values, including license plates, only by type. `summary.paid_hours` reports per parking machine how many sessions were read, matched and carried a schedule, which session was used and how many paid-hours blocks resulted.
- The paid parking schedule belongs to the zone: a machine without sessions of its own takes the schedule of the newest session in the same zone (`zone_description`), whose zone it learns from the machine lookup. `ReservationTarget.description` is the machine's zone name. `fetch_all(reservation_target_ids=[...])` resolves requested machines from the same session list and looks up each machine's zone once per login.
- The time balance reports `ssp.time_balance_expires_at` as `Balance.expires_at`; diagnostics show that value.
- Paid hours come first from the national parking register as published by RDW (Open Data Parkeren): the parking machine's area and its basic paid parking regulation, with each time frame applied within its validity dates. The session schedule remains the fallback when the open data does not know the machine or cannot be reached. The open data is read without credentials once per day for all machines together, and after a failure not for an hour. `summary.paid_hours` now holds the `source` used, the open data and session results, and `sources_agree`.

