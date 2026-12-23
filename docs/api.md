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

## Final values

`GET /performance-api/v1/site-production-{minute,daily,monthly,yearly}/{prospectId}` with `startDate`
and `endDate`, used by the previous portal, my.sunrun.com.

- It has finished days only and nothing for today. Rows are newest first.
- `pvSolar` is the measured energy in kWh. `solar` is 2.56% higher and is called estimated
  production elsewhere.
- `minute` has 15-minute slots. Timestamps always mark their start, which makes it the better source
  for hourly history. Slots at night can be missing. Captured for up to 8 days per request, and
  for the most recent month only.
- `daily` returned all 3.6 years in one request.
