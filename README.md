# Dimplex BLE

Control Dimplex PLXE panel heaters from Home Assistant over Bluetooth, without the Dimplex cloud.

Each heater connects through an ESPHome Bluetooth proxy. From Home Assistant you set the temperature, the mode and the timer programmes, and you start Away or Boost. The heater's settings show up as entities. Control stays local. The integration contacts Dimplex only if you sign in, to check for and download firmware updates. This integration is unofficial.

> [!WARNING]
> A heater can stop answering over Bluetooth. Every heater we tested did this at least once, most often because its proxy still held an old connection to it; restarting the proxy, and otherwise switching the heater off and on, brought it back. While it doesn't answer, Home Assistant can't read or change the heater. Put your heating times into the heater's own timer programmes: the heater keeps running them without Bluetooth.

- [Supported heaters](#supported-heaters)
- [What you need](#what-you-need)
- [Install](#install)
- [Shared settings](#shared-settings)
- [Entities](#entities)
- [Actions](#actions)
- [How often it updates](#how-often-it-updates)
- [Examples](#examples)
- [Known limitations](#known-limitations)
- [Assist Device control](docs/user/assist.md)
- [Troubleshooting](#troubleshooting)
- [Remove the integration](#remove-the-integration)

## Supported heaters

Supported: Dimplex PLXE Series C panel heaters ([manual](https://www.dimplex.co.uk/sites/g/files/emiian551/files/2024-03/PLXE%20-%20Series%20C%20Long%20Manual%20-%20Issue%207.pdf)). They show up in Bluetooth as `AMxxxx` or `ALxxxx`.

| Model | Tested |
| --- | --- |
| PLX050E Series C | 3 heaters |
| PLX075E Series C | 1 heater |
| PLX100E to PLXC300E Series C | Untested. They share the manual and controls. |

Not supported: products that use the Dimplex Control hub, Q-Rad radiators, storage heaters, fan heaters (`FXnnnn`) and fireplaces.

## What you need

- **Home Assistant** 2026.12 or newer, with the ESPHome integration.
- **An ESP32 Bluetooth proxy** with ESPHome 2026.11.0 or newer and the Dimplex PIN responder package, within good Bluetooth range of the heater. [Set up a Bluetooth proxy](docs/user/bluetooth-proxy.md) explains how.
- **The heater's PIN.** The heater shows a 6-digit PIN on its display while Home Assistant pairs with it. You type it once.
- **No phone app connected.** A heater accepts one Bluetooth connection at a time. Close ConfigR or the Dimplex app first.

## Install

1. In HACS, add this repository as a custom repository of type **Integration**. Install **Dimplex BLE** and restart Home Assistant.
   Without HACS, copy `custom_components/dimplex_ble` into `config/custom_components` and restart.
2. Go to **Settings** > **Devices & services** and accept the discovered heater. You can also start setup yourself: [![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=dimplex_ble). If a menu appears, choose **Add a heater**, then choose the heater from the list.
3. Choose the Bluetooth proxy. The recommended one is already selected.
4. Select **Submit**. The heater shows its PIN for about 30 seconds.
5. Choose **Enter PIN** and type it. If the PIN is gone, choose **Show PIN again**.

The heater appears as **Dimplex Heater AMxxxx**. It stays on the proxy you chose.

If the proxy is already paired with the heater, setup finishes without asking for the PIN, and Home Assistant doesn't store one. That works until the heater asks for its PIN again, for example after it lost the pairing: Home Assistant then asks you to pair it again. Firmware updates also need the stored PIN.

A proxy in the list may carry one tag:

| Tag | Meaning |
| --- | --- |
| **Recommended** | The best proxy for this heater |
| **current** | The proxy the heater uses now (when you reconfigure) |
| **⚠ weak signal** | The proxy hears the heater only weakly (below −85 dBm), where Bluetooth links tend to drop. Prefer a nearer proxy |
| **⚠ full** | The proxy has no free connection right now. Pairing may wait, or fail if other Bluetooth devices hold the connections |

To move a heater to another proxy, select **Reconfigure** on its entry. Type the PIN if the heater asks for it; a proxy already paired with the heater doesn't need it. The pairing belongs to the proxy, not to Home Assistant.

## Shared settings

Settings for all heaters live in one optional **Dimplex** entry. Without it, heaters use the defaults below.

To add it, go to **Settings** > **Devices & services** > **Dimplex BLE**, select **Add device** and choose **Dimplex settings for all heaters**. To change it later, select **Configure** on the **Dimplex** entry.

| Option | Default | What it does |
| --- | --- | --- |
| **Sync the heater clock** | On | Sets the heater clock to Home Assistant's time when it is more than a minute off. The timer programmes run on the heater clock. |
| **Boost length** | 60 min | How long Home Assistant requests Boost to run, 1 to 240 minutes. |
| **Dimplex email**, **Dimplex password** | Empty | Your Dimplex (ConfigR) account, needed only for firmware updates. Home Assistant keeps a sign-in token, not the password. |

To override the shared Boost length, select **Configure** on the individual heater and enter its **Boost length**. Leave it blank to use the shared value. This does not change the heater's saved maximum; Home Assistant rejects a request above the maximum it reads from the heater.

If Dimplex stops accepting the sign-in, Home Assistant asks you to sign in again.

## Entities

### Assist Device control

Home Assistant 2026.12 Assist Device control can expose selected entities and a narrow set of heater tools. Exposure and schedule/settings opt-in are configured per heater; schedule/settings opt-in is separate and defaults off. See the [Assist guide](docs/user/assist.md) for all 24 entity suffixes, supported controls, and safeguards for one-day timer edits. The normal Home Assistant UI, administrative actions and scheduled retries remain available.

Each heater becomes one device. Only the thermostat shows on dashboards by default. The other entities are on the device page.

### Thermostat

The thermostat shows the room temperature to 0.1 °C and whether the heater is heating. It has two modes:

- **Heat** holds the temperature you set, in whole degrees. Presets: **Manual**, **Eco**, **Frost Protect**, **Boost**, **Away**.
- **Auto** follows the heater's timer programme. The target shows what the programme holds now: the period's temperature, or between periods the Setback temperature. With Setback off the heater doesn't heat between periods, and the target is empty. **Advance** swaps this until the next period starts: during a period the target is then the Setback temperature (or empty), and between periods it is the heater's setpoint. While the programme runs, changing the target switches to **Heat** and **Manual**: select **Auto** to go back to the programme. Presets: **User Timer**, **Home All Day**, **Out All Day**, **Boost**, **Away**.

#### Compact thermostat card

The integration serves an optional compact card at `/dimplex_ble/dimplex-thermostat-card.js`. Add it as a dashboard resource:

1. Go to **Settings** > **Dashboards** and open the menu in the top-right.
2. Select **Resources** > **Add resource**.
3. Enter `/dimplex_ble/dimplex-thermostat-card.js` and choose **JavaScript module**.
4. In a dashboard, add a **Manual** card with this configuration:

   ```yaml
   type: custom:dimplex-thermostat-card
   entity: climate.your_heater
   ```

Use the heater's climate entity ID for `entity`. The card shows the current mode and target and provides explicit minus/plus controls. It changes only the target: the climate entity's maintained mode and preset remain in effect. To choose another mode or preset, use the entity's more-info dialog. The card is an alternative presentation of the existing climate entity, not another climate entity or control path.

In Auto, the card displays the read-only `programme_target_temperature` value in °C when one is available; it does not display a standard thermostat target as the programme target or treat the programme temperature as writable. Changing the card target in Auto has the same effect as changing the native climate entity target: the integration's existing single `climate.set_temperature` call introduces Manual. It does not leave the heater in Auto or preserve the timer programme. Select Auto again through more-info to resume the programme. This is different from scene restoration: scenes preserve the scene's native target, and changing scene behavior to match the card is not intended.

**Boost** heats to the Boost temperature for the Boost length, then returns to the previous mode. **Away** holds the Away temperature until the Away return time, then returns to the previous mode. During Boost, changing the target changes the temperature of the running Boost, in either mode. During Away the target is the Away temperature, changing it changes the Away temperature, and Boost isn't offered. The heaters have no off mode. The lowest setting is **Frost Protect** (7 °C).

The read-only **Boost time remaining** sensor shows the heater’s countdown in minutes from its regular polls. It shows zero after the heater reports that Boost has ended, and `unknown` when the latest poll did not get a countdown.

### Settings

| Entity | What it does |
| --- | --- |
| **Advance** | Swaps the current timer period between heating and not heating until the next period starts. Timer presets only. |
| **Setback** | In **Auto**, holds the Setback temperature between heating periods. |
| **Setback temperature** | The temperature Setback holds, 8 to 19 °C. |
| **Boost temperature** | The temperature the next Boost heats to, within the heater's range. To change a Boost already running, change the thermostat target. |
| **Away return time** | When Away ends. Setting it starts Away. |
| **Away temperature** | The temperature Away holds, 7 to 18 °C. You can change it only while Away is on. |
| **Adaptive start** | Starts heating early, so the room is warm when a timer period begins. Use the same setting for all heaters in a room. |
| **Open window detection** | Stops heating when the room temperature drops suddenly. |
| **Sound** | Button sounds on the heater. |
| **Display temperature unit** | The unit on the heater's display. Home Assistant is not affected. |
| **User Timer schedule** | The User Timer programme as calendar events, such as **20 °C until 07:30**. The **Home All Day** and **Out All Day** calendars are disabled by default. |
| **Firmware** | The installed and the latest heater firmware. **Install** updates the heater over Bluetooth in about 15 minutes. Needs the Dimplex sign-in. |
| **Temperature offset** | Corrects the room reading, −3.0 to +3.0 °C. Disabled by default: Dimplex meant it for service staff. |

### Diagnostics

| Entity | What it shows |
| --- | --- |
| **Error** | **No error**, a fault from the Dimplex manual such as **Open window detected (50)**, or **Code N** for a code the manual doesn't list. |
| **Estimated power** | Rated power scaled by the output percentage, in W. The heater has no power meter. |
| **Estimated energy** | Estimated power over time, in kWh, for the Energy dashboard. Time while the heater is unreachable is not counted. |
| **Operating mode**, **Rated power**, **Controller temperature**, **Output power** | Disabled by default. |

Home Assistant also tells you when something needs attention: a repair when a heater stops responding or a schedule change is waiting for an unreachable heater, and a request to pair again when pairing with the saved PIN fails. [Troubleshooting](docs/user/troubleshooting.md) lists what to check.

## Actions

Every action targets one heater by `device_id`.

| Action | What it does | Fields |
| --- | --- | --- |
| `dimplex_ble.set_schedule` | Replaces the heating periods of one programme on the days you choose. | `programme`: `user_timer`, `home_all_day` or `out_all_day`. `days`: any of `mon` to `sun`. `periods`: up to 4 per day, each with `start` and `end` (`HH:MM`) and `temperature` (°C). `[]` removes all periods. |
| `dimplex_ble.get_schedule` | Returns the programmes as last read from the heater (`heater`), changes still waiting for the heater (`pending`), the backup copy (`backup`) and the time of the last read (`read_at`). | Optional `programme`. Default: all three. |
| `dimplex_ble.restore_schedule` | Restores complete weeks only after checking the current heater schedule and its setpoint range. An unreadable day or a fractional temperature prevents the restore. | Optional `programme`. Default: every programme with a backup. |
| `dimplex_ble.get_gatt_services` | Returns the heater's Bluetooth services and characteristics, for bug reports. | Only `device_id`. |

`set_schedule` writes the same periods to every day you list. For days with different periods, call it once per group of days.

It writes the days one at a time, reads each one back, and fails if the heater didn't keep it. If the connection drops part way, the days already written stay written. If the heater can't be reached, the action still succeeds: Home Assistant keeps the unwritten days, even across restarts, shows a repair, and writes them as soon as the heater answers. A day the heater refuses is dropped from that queue.

The backup copy starts with the first complete read of all 7 days. After that it changes only when you save through Home Assistant. A heater reset to its factory programmes therefore never overwrites it. [Timer programmes](docs/user/schedules.md) describes the format.

## How often it updates

Home Assistant connects to each heater once a minute, reads it and disconnects. Commands connect when you send them. A command can wait first: up to 10 seconds after the heater's last connection ended, and for a free connection while 2 other heaters on the same proxy are connected.

| What | How often |
| --- | --- |
| Temperature, mode, target, Away, Boost, error and output | Every minute |
| Sound, Setback, Setback temperature, temperature offset and the heater's ID | Every 5 minutes, and after you change one |
| Timer programmes | Every 6 hours, and after a save |
| Latest firmware from Dimplex | Every 12 hours |

A change made on the heater's buttons shows in Home Assistant within a minute, or within 5 minutes for the settings in the second row.

A change to an entity shows at once, while it is still being written to the heater. Writing takes 5 to 10 seconds. A preset change also shows its target temperature at once: 7 °C for Frost Protect, and for Manual and Eco the temperature the heater last reported in that mode (none until it has, after a restart). If it fails, Home Assistant shows the error and the entity goes back to the last value read from the heater until the next update confirms what the heater holds. Schedule changes show in the calendars only after the heater has saved them and Home Assistant has read them back; changes waiting for an unreachable heater show only in `get_schedule`.

One missed update keeps the last values. A new connectable advertisement from the pinned proxy can trigger an earlier retry, at most once per minute, including if setup is waiting to retry after an outage. After two missed updates in a row, the heater shows as unavailable.

## Examples

The heater runs its timer programmes by itself. Set them once from Home Assistant and leave the heater in **Auto**. Use automations only for changes you can afford to miss.

Set a weekday programme:

```yaml
action: dimplex_ble.set_schedule
data:
  device_id: your_heater_device_id
  programme: user_timer
  days: [mon, tue, wed, thu, fri]
  periods:
    - start: "06:30"
      end: "08:00"
      temperature: 21
    - start: "17:00"
      end: "22:00"
      temperature: 21
```

Start Away when everyone leaves, until 07:00 the next day:

```yaml
automation:
  - alias: Heaters to Away when the house is empty
    triggers:
      - trigger: state
        entity_id: zone.home
        to: "0"
    actions:
      - action: datetime.set_value
        target:
          entity_id: datetime.your_heater_away_return_time
        data:
          datetime: "{{ (today_at('07:00') + timedelta(days=1)).isoformat() }}"
```

Setting the return time starts Away. At that time the heater goes back to its previous mode by itself, even if its Bluetooth has stopped.

## Known limitations

- **A heater can stop answering.** Home Assistant then shows the repair **Heater stopped responding**. Follow [Troubleshooting](docs/user/troubleshooting.md#heater-stopped-responding): check the proxy first, power-cycle the heater last.
- **At most 2 heater connections per proxy at once.** In a benchmark, an ESP32-S3 proxy refused a third connection that still had to discover the heater's services ([benchmark](docs/technical/research/proxy-capacity-benchmark.md#3-simultaneous-links)), so further heaters on the same proxy wait their turn. 4 heaters on one ESP32-S3 proxy are tested in daily use, including Home Assistant restarts; a rare update misses and the next one succeeds, and in 50 hours the proxy crashed once and restarted by itself ([measurements](docs/technical/research/proxy-capacity-benchmark.md#measured-4-heaters-on-one-esp32-s3-in-daily-use-79-dec-2026)). More than 4 is untested beyond short benchmark runs. [Plan proxy capacity](docs/user/bluetooth-proxy.md#plan-proxy-capacity) has the numbers.
- **One connection at a time.** While a phone app is connected, Home Assistant can't reach the heater.
- **The pairing belongs to the proxy.** Moving a heater to a proxy it isn't paired with needs the PIN again.
- **No off mode and no locks.** The heaters accept no Standby command over Bluetooth. The child lock and the heater lock work only on the keypad.
- **Manual at 19 °C or lower shows Eco.** The heater switches itself to Eco. Use 20 °C or higher to stay in Manual.
- **Schedules aren't edited as calendar events.** Use `dimplex_ble.set_schedule`.
- **No control during a firmware update.** Keep the heater switched on until it finishes.

## Troubleshooting

Most problems are in the proxy or the Bluetooth connection, not the heater. Check them in this order: Home Assistant, the proxy, the connection, then the heater. Entering the PIN again rarely helps.

| Problem | What to check, in order |
| --- | --- |
| No proxy offered | Install the PIN responder on a proxy near the heater, check that the proxy is online, and close any phone app. |
| No PIN appears | The connection didn't reach the PIN request. Check that the proxy is online, then try another proxy. |
| Heater stopped responding | Check that the heater is switched on. Update the proxy's PIN responder package. If the repair stays, restart the proxy; if it still stays, switch the heater off at its isolator, circuit breaker or fuse for at least 5 seconds. |
| Heater out of reach of its proxy | Other proxies hear the heater: move it with **Reconfigure**, or move its proxy nearer. |
| Unavailable after a restart | If every heater on a proxy is unavailable, check that proxy. If only one is, open **Reconfigure**: if its proxy is tagged **⚠ weak signal**, move the heater to a proxy that hears it well. |

The [troubleshooting guide](docs/user/troubleshooting.md) has the details.

## Remove the integration

1. Go to **Settings** > **Devices & services** > **Dimplex BLE**.
2. Delete each heater's entry, and the **Dimplex** entry if you added one. Deleting a heater's entry also deletes its schedule backup: save the output of `dimplex_ble.get_schedule` first if you want to keep it.

The heaters and the proxy firmware stay as they are. To remove the PIN responder from a proxy, delete the `dimplex_pin_responder` package from its ESPHome configuration and install the firmware again.

## Legal notice

This is an unofficial, independently developed integration for Dimplex products you own or control. It is not affiliated with, endorsed by or supported by Dimplex. The repository contains no Dimplex software, firmware or credentials. The integration contacts Dimplex only to sign in with your own account and to check for and download firmware. Pairing uses the PIN your heater displays. There is no warranty that the integration is safe for unattended or safety-critical heating control. The MIT license covers only this project's code.

## For developers

How the integration works, the Bluetooth protocol and the development workflow are in the [technical documentation](docs/technical/README.md).
