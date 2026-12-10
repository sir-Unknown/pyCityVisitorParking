"""Constants for The Hague provider."""

DEFAULT_API_URI = "/api"

SESSION_ENDPOINT = "/session/0"
ACCOUNT_ENDPOINT = "/account/0"
RESERVATION_ENDPOINT = "/reservation"
FAVORITE_ENDPOINT = "/favorite"

REQUESTED_WITH_HEADER = "x-requested-with"
PERMIT_MEDIA_TYPE_HEADER = "x-permit-media-type-id"

DEFAULT_REQUESTED_WITH = "angular"

DEFAULT_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "pycityvisitorparking-the-hague",
    REQUESTED_WITH_HEADER: DEFAULT_REQUESTED_WITH,
}

# The Hague in RDW Open Data Parkeren, and the prefix of its paid parking area ids.
RDW_AREA_MANAGER_ID = "518"
RDW_AREA_PREFIX = "T"
# The municipality's permit areas (code, name), public open data.
MUNICIPAL_ZONES_URL = (
    "https://den-haag-opendata.opendatasoft.com/api/explore/v2.1/catalog/datasets/"
    "parkeervergunninggebieden/exports/json"
)
# Paid hours of a zone part cover today and this many following days.
PAID_HOURS_DAYS = 14
