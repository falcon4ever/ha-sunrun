"""Constants for the Sunrun integration."""

from datetime import timedelta

DOMAIN = "sunrun"
DEFAULT_TITLE = "Sunrun Solar"

# The only host this integration talks to. Redirects are not followed.
API_BASE_URL = "https://gateway.sunrun.com"

# Config entry keys. An entry has either a phone number or an email address.
CONF_EMAIL = "email"
CONF_PHONE = "phone"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_TOKEN_EXPIRES_AT = "token_expires_at"
CONF_PROSPECT_ID = "prospect_id"
CONF_PTO_DATE = "pto_date"

# Sunrun publishes a new reading every 15 minutes.
SCAN_INTERVAL = timedelta(minutes=15)
# Without a newer reading for this long, the last one is no longer "current" power.
MAX_POWER_AGE = timedelta(hours=1)
