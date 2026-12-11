# Assist Device control

Use Home Assistant 2026.12 or later and an AI conversation agent with **Assist Device control** enabled. Under **Settings → Voice assistants → Expose**, expose only the entities you want the agent to read or control. Give each heater and timer a distinct name or alias, such as “Single Bedroom User Timer.” Device control does not require the administrator-only **Home Assistant** tool set.

## Exposed entities

The first column lists integration unique-ID suffixes, not the entity IDs Assist uses. Home Assistant assigns entity IDs from names; check the actual ID in the entity's settings. The last column describes whether an entity is enabled by default, not whether it is exposed to Assist.

| Suffix | Entity | Default |
| --- | --- | --- |
| `heater` | Native climate: room temperature, target, mode and preset | Enabled |
| `away_until` | Away return time | Enabled |
| `temperature_unit` | Display temperature unit | Enabled |
| `boost_time_remaining` | Boost time remaining sensor | Enabled |
| `error_code` | Heater error/status sensor | Enabled |
| `operating_mode_raw` | Operating mode status sensor | Disabled |
| `rated_power` | Rated power status sensor | Disabled |
| `lcd_temperature` | Controller temperature status sensor | Disabled |
| `output_power` | Output power status sensor | Disabled |
| `calculated_power_consumption` | Estimated power status sensor | Enabled |
| `estimated_energy` | Estimated energy status sensor | Enabled |
| `sound` | Sound switch | Enabled |
| `open_window_detection` | Open window detection switch | Enabled |
| `preemptive_heating` | Adaptive start switch | Enabled |
| `advance` | Advance switch | Enabled |
| `setback` | Setback switch | Enabled |
| `away_temperature` | Away temperature | Enabled |
| `boost_temperature` | Boost temperature | Enabled |
| `setback_temperature` | Setback temperature | Enabled |
| `temperature_offset` | Temperature offset (installer calibration) | Disabled |
| `schedule_user_timer` | User Timer calendar (query) | Enabled |
| `schedule_home_all_day` | Home All Day calendar (query) | Disabled |
| `schedule_out_all_day` | Out All Day calendar (query) | Disabled |
| `firmware` | Firmware update entity | Enabled |

The native climate entity reports the room temperature and target, and exposed switches support on/off control. Changing the climate target normally switches Auto to Manual/Heat; select Auto again to resume the programme. The heater has no OFF mode. Expose relevant sensors, settings and switches to make their states available as context. Exposed calendars support native event queries as well as weekday reads; querying a calendar does not edit it.

Per-heater **Configure** opt-in for Assist schedule/settings is separate and defaults off. Explicitly enable it only for heaters you want Assist to change. With opt-in, supported settings include Away return time, Away/Boost/Setback temperature, and the display temperature unit. It does not expose temperature-offset calibration, firmware installation, raw Bluetooth, backup restore, pairing/credentials, or shared integration configuration as write tools.

## Tools

The narrow heater-specific tools are:

- `dimplex_ble__get_heater_status`: read an exposed thermostat's active preset or heating action, or read the exposed firmware entity's versions and update status. Does not install updates or initiate a heater poll.
- `dimplex_ble__set_heater_mode`: set the supported climate mode/preset (Auto or Heat and documented presets; there is no OFF).
- `dimplex_ble__set_heater_setting`: set one of the supported settings listed above, with per-heater opt-in and its related entity exposed.
- `dimplex_ble__get_timer_day`: query one day's live/last-confirmed timer periods. Unknown or stale day data must not be treated as current.
- `dimplex_ble__edit_timer_day`: patch one day, preserving untouched periods. The edit is tied to the revision read for that day; it is not queued for a later retry. The saved response is verified before success is reported. If the heater is unreachable or the day/revision is stale or unknown, refresh and resolve before editing. The hardware replaces the entire day when saving, so never construct a replacement from incomplete data.

A timer edit never switches the heater to that programme. If the heater's existing day includes fractional setpoints that cannot be preserved by a whole-degree write, the edit is refused rather than rounding untouched periods.

For example: “Read Monday on the Single Bedroom User Timer. Move the 06:30 period to 06:45 and leave the other periods and the heater's active mode unchanged.” If the agent cannot confirm the write, ask it to read the day again before retrying.

The integration's normal Home Assistant UI, administrative actions and scheduled retries continue to exist; these Assist tools do not replace or broaden them. Avoid granting broad household Assist access to general administrative actions. See [Timer programmes](schedules.md) for normal schedule behavior and [Entities](../../README.md#entities) for entity details.
