# Notes on the Sunrun API

Observed in browser captures of one account in December 2026: a system with solar panels, and no
battery or consumption meter. Everything is on `https://gateway.sunrun.com`.

## Sign-in

1. `POST /portal-auth/request-passwordless` with `{"email", "phone", "prospectId": null}`, where
   either `email` or `phone` is null. Returns a temporary `token`. Only email was captured. The
   phone number format, `+1XXXXXXXXXX`, comes from walljm/homesite-integration-sunrun.
2. `POST /portal-auth/respond-passwordless` with `{"email", "phone", "code"}` and the temporary
   token as `Authorization` header. Returns `data.accessToken`, `data.refreshToken`, their
   expiry as Unix time (`accessTokenExp`, `refreshTokenExp`) and `opportunitiesWithContracts`
   with a `prospect_id` for each system.

Access tokens last 24 hours, refresh tokens 5 years. The access token is sent as `Authorization`
header without `Bearer`.

**Renewal**: the portal calls `GET /pxe-portal/user` with an additional `RefreshToken` header and
stores `data.accessToken` and `data.refreshToken` if the response has them. *Not observed yet:*
within 14 minutes of signing in, the response had no tokens.

## Production

`GET /pxe-portal/unified-telemetry` with `prospectId`, `interval`, `startDate` and `endDate`.

| `interval` | Rows | Captured range |
|---|---|---|
| `n-minutes` | 15 minutes | One day |
| `days` | Day | Up to a month |
| `months` | Month | A calendar year |

- `ENERGY_PRODUCTION` is in kWh, `POWER_PRODUCTION` is the average in kW and only present for
  `n-minutes`. Rows are oldest first. Slots without data, such as future ones, are null.
- Today is included. A slot was available within 2 minutes of its end.
- Fields for batteries, usage and the grid are 0 rather than null without that hardware.
- **Energy timestamps change their meaning.** On provisional days they mark the start of the
  slot. Once a day is final, they mark its end. Power timestamps always mark the start. This
  matters for hourly values, not for daily totals.

The older `GET /performance-api/v1/site-production-{minute,daily,monthly,yearly}/{prospectId}`
has final values only and nothing for today. `pvSolar` is the measured energy, `solar` is 2.56%
higher and is called estimated production elsewhere. Rows are newest first. Timestamps of
`minute` always mark the start of the slot, which makes it a good source for hourly history.
