# Sunrun Solar for Home Assistant

Shows the production of a Sunrun solar system in Home Assistant, using the same data as
[portal.sunrun.com](https://portal.sunrun.com/charts/production).

This is an unofficial project. Sunrun has no public API for homeowners, so a change to its
portal can break this integration at any time. It is not affiliated with Sunrun.

## Sensors

| Sensor | Meaning |
|---|---|
| Current power | Average over the latest 15 minutes that Sunrun has published. Unknown if that is more than an hour old |
| Production today | Energy since midnight |
| Production this month, Production this year | Energy so far, including today |
| Lifetime production | Energy since the system was allowed to start producing |
| Last reading | Until when Sunrun has data |

Data is updated every 15 minutes. Days start at midnight where the solar system is.

Batteries, home usage and grid energy are not supported.

## Installation

Requires Home Assistant 2026.10 or newer.

- **With HACS**: add this repository as a custom repository of type Integration, install
  Sunrun Solar and restart Home Assistant.
- **Manually**: copy `custom_components/sunrun` to the `custom_components` folder of your
  configuration and restart Home Assistant.

Then go to **Settings → Devices & services → Add integration → Sunrun Solar**. Enter the phone
number or email address of your Sunrun account, and the code that Sunrun sends you.

Only one integration can use the name `sunrun`. Remove any other Sunrun integration from HACS
first. If you were using walljm/homesite-integration-sunrun, you can keep its entry: current
power, daily and lifetime production continue with the same entities. Its other entities become
unavailable and can be deleted.

## Energy dashboard

Go to **Settings → Dashboards → Energy → Electricity → Add solar production** and pick **Sunrun
solar production history**. Optionally add **Current power** as the power sensor. Do not add
**Lifetime production** as well, because it counts the same energy.

The history is not a sensor, but statistics that the integration imports:

- After the installation, it imports everything since the system was allowed to start producing.
  That takes several minutes, about 50 requests per year. The history appears once it is complete.
- Energy counts in the hour in which it was produced, also if Home Assistant was off.
- Today's readings are added every 15 minutes. Sunrun replaces them by final values after a day or
  two, so the last week is checked again every six hours.
- If Sunrun has no hourly details for a day, all of its energy counts at noon.

The total shown on Sunrun's portal was 0.2% higher than the sum of its own daily values. This
integration uses the sum.

## Sign-in

Sunrun's access tokens last 24 hours. The integration has them renewed the way the portal does.
If Sunrun refuses, Home Assistant asks you to sign in with a new code.

The tokens are stored unencrypted in the Home Assistant configuration, like those of other
integrations. Treat your backups as confidential.

## Development

```sh
python3.14 -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest
```

The tests use responses with the structure of real ones and invented values. Never commit a
browser capture (HAR file): it contains credentials and personal data. See
[docs/api.md](docs/api.md) for what is known about the API.

## License

[MIT](LICENSE). The sign-in steps and the first version of the config flow come from
[walljm/homesite-integration-sunrun](https://github.com/walljm/homesite-integration-sunrun).
