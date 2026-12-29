# Amsterdam

Amsterdam provider for visitor parking using the reverse engineered
Parkeervergunningen Amsterdam (EGIS Parking Services) API.

## Service name

- Official service name: Parkeervergunningen Amsterdam (EGIS Parking Services).

## Configuration

Home Assistant supplies `base_url` and optional `api_uri`. This provider
expects credentials with the following keys:

- `username` (string, required): the portal's *meldcode*.
- `password` (string, required): the portal's *pincode* (4 digits).

The credentials are the ones used on the portal's "Inloggen met meld- en pincode"
page (`/login-ssp`); the provider logs in through the same `/ssp/login_check`
endpoint. The meldcode and pincode are shown on the permit page after logging in
with DigiD or eHerkenning. DigiD and eHerkenning logins themselves are not
supported.

The provider derives `client_product_id` automatically from the login token or
permit metadata; it should not be supplied manually.

Example credential shape:

```python
{
    "username": "user@example.com",
    "password": "secret",
}
```

Recommended endpoints:

- `base_url`: `https://api.parkeervergunningen.egisparkingservices.nl`
- `api_uri`: `api` (defaults to `/api` when omitted)

## Parking machine (reservation target)

Permits whose configuration has `config.can_select_zone` set start a session
for a parking machine number, which determines the zone and tariff. The
provider exposes the machine as a reservation target with
`reservation_target_selection` `free_input`:

- `list_reservation_targets()` returns the permit's default machine
  (`ssp.favorite_machine_number`) first, then the other machines of open
  sessions; id and name are the machine number. Permits without
  `can_select_zone`, or without a default machine, return `[]`.
- `start_reservation(..., reservation_target_id=None)` uses the default machine.
  Like the portal, permits without `can_select_zone` send no machine at all.
- Any other machine number (read from a parking machine) is accepted as
  `reservation_target_id`. The provider resolves its zone through
  `paid_parking_zone/get_by_machine_number` and sends `machine_number`,
  `zone_id` and `is_new_favorite_machine_number: false`, so the default never
  changes.
- A target that is not a positive number, a machine that does not exist or lies
  outside the permit's zones, or any target for a permit without
  `can_select_zone` raises `ValidationError`; nothing is started.
- `Reservation.reservation_target_id` is the session's `machine_number` when the
  session list reports it.
- Every target carries its own `paid_hours`, found like `Permit.paid_hours`
  below: the open data of the national parking register first, then the
  newest session at that machine, then the newest session in the same zone
  (`zone_description`, which the machine lookup returns). The default target's
  are `Permit.paid_hours`; `fetch_all()` reads the session list once and looks
  up the open data of all machines together. A machine that neither source
  knows has empty `paid_hours`.
- `ReservationTarget.description` is the machine's zone name, taken from its
  sessions or the machine lookup.
- `get_reservation_target(machine_number)` validates any machine of the permit's
  zones through `get_by_machine_number` and returns it with its paid hours.
  `fetch_all(reservation_target_ids=[...])` does the same for requested machines
  from the refresh's session list. Each machine's zone is looked up once per
  login.

## Supported operations

- `login`
- `get_permit`
- `list_reservations`
- `start_reservation` (requires `start_time` and `end_time`)
- `update_reservation` (end time only)
- `end_reservation`
- `list_favorites`
- `add_favorite`
- `update_favorite`
- `remove_favorite`

## Mapping notes

- `Permit.id` is the `client_product_id`. The login `username` (meldcode) is a
  credential and is never used as an id.
- `Permit.balances` holds `ssp.main_account.time_balance` (seconds, reported in
  whole minutes as `MINUTE`, with `ssp.time_balance_expires_at` as
  `expires_at`), then `money_balance` (cents, reported in euros as `EURO`). A
  permit can have both: hours plus money for the reduced parking fee. Each
  balance that is present is reported, `0` included.
- `Permit.paid_hours` are the paid parking hours of the default machine over
  today and the next 14 days, from the first source that knows them:
  1. The national parking register (NPR), as published by RDW (Open Data
     Parkeren, area manager `363`): the machine's area (`VERKOOPPUNT`), its
     paid parking regulation of the basic type (`GEBIED REGELING`, `REGELING`
     type `B`) and that regulation's weekly time frames (`TIJDVAK`) whose fare
     charges more than zero (`TARIEFDEEL`). Day cards, events and free parking
     frames are left out; every frame applies within its own validity dates, so
     a registered change takes effect on its date. These public datasets are
     read without credentials, once per day for all machines together (five
     requests); after a failure, such as a rate limit, they are not asked for an
     hour.
  2. `time_frame_data` in the session list. The portal shows this field as a
     session's time window ("Tijdsvenster"): the weekly paid parking schedule
     (index 0 is Monday, an empty day is free) of the session's zone. The
     newest session at the machine with a schedule is used, else the newest
     one in its zone; for permits without `can_select_zone` (no machine) the
     newest session with one, and the open data does not apply. It follows a
     changed schedule only once a newer session carries it.

  Whether public holidays deviate is unknown to both. If neither source knows
  the machine, `paid_hours` is empty and the reason is logged at debug level.
  The cost calculator returns no schedule.
- Weekly clock values accept integers and ASCII digit strings in `HHmm` form,
  with or without leading zeros (`900`, `"900"`, and `"0900"` all mean 09:00).
  Midnight is `0` or `"0000"`. Booleans, floats, invalid clock times, and
  unsupported formats are rejected; valid blocks in the same schedule are kept.
- Debug logging reports which source gave the paid hours, the open data
  status, whether both sources agree, how many sessions were read, how many are
  at the machine and how many of those carry a schedule. A weekly summary
  reports day shapes, accepted and rejected block counts, and rejected field
  types/reasons, never machine numbers, response values or arbitrary response
  keys. The
  `diagnostics entry` debug lines are the exception: they hold the same
  sanitized responses as `diagnostics()` below. To investigate missing hours,
  enable `pycityvisitorparking` debug logging and refresh the permit; no
  reservation needs to be created. An empty `paid_hours` list can indicate
  missing data, not just free parking; do not use it alone to automatically
  end reservations.
- `diagnostics()` shows the values of `time_frame_data`, `zone_description`,
  `machine_number`, `favorite_machine_number`, `time_balance`,
  `time_balance_expires_at`, `money_balance`, session `status` and the public
  open data fields (areas, regulations, time frames and fares, but not the
  machine's address); every other value, including license plates, zone ids
  and session times, only by type. Its `summary.paid_hours` holds, per parking
  machine (`any` without zone selection), the `source` used (`rdw`,
  `session_machine`, `session_zone` or none), the number of paid-hours blocks,
  `sources_agree` (whether the open data and the session schedule give the same
  paid hours, or `null` when one is missing), the open data result (`status`
  `ok`, `not_found`, `unavailable` with its error, or `not_applicable`; the
  area, regulations and weekly schedule) and the session result (the counts from
  the debug log above, the list position (0 is newest) and status of the session
  used, and its weekly schedule summary).
  A diagnostics download after a permit refresh therefore shows where the paid
  hours came from, or why there are none.
- `start_reservation` sends the parking machine fields described in
  [Parking machine](#parking-machine). Like the portal, a start before the
  permit's `validity.started_at` is moved to that moment.
- `update_reservation` and `end_reservation` first read the session list and
  raise `ProviderError` (`error_code=provider_rejected`) without changing
  anything when the session has `can_edit: false` or is no longer ACTIVE or
  FUTURE, matching the actions the portal offers. A session that is not on the
  first list page is sent to the backend unchecked.
- Reservations map from `parking_session_id`, `vrn`, `started_at`, and `ended_at`.
- Favorites map from `favorite_vrn_id`, `vrn`, and `description`.

Mapping table (based on `amsterdam.json` sample):

- `login` (`/api/ssp/login_check`)
  - `response.token` -> auth header and JWT payload parsing for roles/client_product_id.
- `permit overview` (`/api/v1/permit_overview/product_list`)
  - `response.data[].id` or `response.data[].client_product_id` -> fallback source for `client_product_id`.
- `client_product` (`/api/v1/client_product/{client_product_id}`)
  - `client_product_id` -> `Permit.id`.
  - `ssp.main_account.time_balance`/`money_balance` -> `Permit.balances`;
    `ssp.time_balance_expires_at` -> the time balance's `expires_at`.
  - `config.can_select_zone` -> whether a parking machine is sent.
  - `ssp.favorite_machine_number` -> default `machine_number` for `start_reservation`.
  - `validity.started_at` -> earliest reservation start.
- `parking_session list` (`/api/v1/ssp/parking_session/list`)
  - `parking_session_id` -> `Reservation.id`.
  - `vrn` -> `Reservation.license_plate`.
  - `started_at`/`ended_at` -> `Reservation.start_time`/`Reservation.end_time`.
  - `status` (ACTIVE/FUTURE kept) and `can_edit` -> whether a session is listed and changeable.
  - `permit_name`/`zone_description` -> `Reservation.name` fallback.
  - `machine_number` -> `Reservation.reservation_target_id`.
  - `time_frame_data[weekday][].startTime`/`endTime` (`HHmm`, Europe/Amsterdam) of the newest
    session at a machine -> `Permit.paid_hours` and `ReservationTarget.paid_hours`.
- `favorite_vrn list` (`/api/v1/ssp/favorite_vrn/list`)
  - `id` -> `Favorite.id`.
  - `vrn` -> `Favorite.license_plate`.
  - `description` -> `Favorite.name`.
- `favorite_vrn add` (`/api/v1/ssp/favorite_vrn/add`)
  - `favorite_vrn_id` -> `Favorite.id` (if returned by the API).

## Errors

- A rejected request that carries a provider message (HTTP 400) raises
  `ProviderError` with `error_code=provider_rejected`; `detail` contains the
  upstream message. Known messages when starting a session are
  `Client time balance is insufficient.`, `Client money balance is
  insufficient.` and `Time slot is overbooked.`.
- `NPR is unavailable.` (the national parking register is down) raises
  `ServiceUnavailableError`.
- Rejected credentials raise `AuthError`.
- An unknown `machine_number`, or one outside the permit's zones, raises
  `ValidationError`.
- `update_favorite` and `remove_favorite` first read the favorite list. An
  unknown `favorite_id` raises `ValidationError` without changing anything.
- Reservation updates other than `end_time` raise `ProviderError` with
  `error_code=not_supported`.

## Time handling

Provider timestamps are converted to UTC and returned as ISO 8601 with `Z` and
no microseconds. Reservation inputs must be timezone-aware `datetime` values;
naive inputs are rejected.

Outbound reservation payloads use RFC 1123 (`... GMT`) timestamps for
`start_reservation` and ISO 8601 with `+00:00` offsets for reservation updates,
matching the portal behavior.

If the API returns timestamps without offsets, the provider assumes they are in
Europe/Amsterdam local time and normalizes them to UTC.

## License plate normalization

License plates are normalized to uppercase `A-Z0-9` without spaces or special
characters.

## Limitations

- Sessions for visitor accounts (`ROLE_VISITOR_SSP`, created by a permit holder
  for their visitors) are paid by the visitor through iDEAL. The provider sends
  `brand: IDEAL` for these accounts, but it cannot complete the payment, so the
  session is not guaranteed to become active. This path is untested.

- Reservation updates only support changing `end_time`.
- The portal has no favorite edit endpoint. `update_favorite` creates a
  replacement with a new ID and checks that it exists before removing the old
  favorite. If the portal refuses the replacement (for example, if it does not
  accept two favorites with the same plate during a rename), the old favorite
  stays. If the portal refuses to remove the old favorite, both remain; check
  the list and remove the old one if the replacement is correct.

## Links

No official public documentation is available for this reverse engineered API.
