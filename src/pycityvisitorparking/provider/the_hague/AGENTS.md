# AGENTS.md — The Hague Provider Notes

This file supplements the shared provider guidance in
`src/pycityvisitorparking/provider/AGENTS.md`.

## Time handling

- Public reservation inputs must be timezone-aware `datetime` values.
- Outbound reservation payloads use UTC ISO 8601 `Z` strings.
- Inbound provider timestamps are normalized to UTC before returning models.

## Behavior constraints

- Reservation updates only support changing `end_time`.
- PV error codes from 400 responses are mapped to readable `ProviderError` messages.
- Default `api_uri` is `/api` when omitted.
- Reservation targets only choose paid hours (`reservation_target_paid_hours_only`):
  the whole zone first, then the zone's parts: names from the municipality's
  permit areas, paid hours from RDW, equal paid hours merged into one target; a
  target id is validated but never sent to the API. Never parse the
  municipality's free text hours (`werkingstijden`).
