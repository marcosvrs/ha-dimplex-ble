# Architecture

Dimplex BLE is a Home Assistant custom integration that controls Dimplex panel heaters over Bluetooth Low Energy (BLE). Home Assistant never reaches a heater directly: every operation runs through one ESPHome Bluetooth proxy that holds the heater's bond and answers its personal identification number (PIN) request. Each operation connects, pairs, works and disconnects, so no link stays open between polls.

## Terms used on this page

The page uses a small vocabulary for the parts of the system:

- **Heater**: a Dimplex panel heater that advertises `AL####` or `AM####`, optionally followed by `<Dimplex>`
- **Proxy**: an ESP32 running ESPHome's Bluetooth proxy plus the PIN responder package
- **Responder**: the `ble_client` in [`firmware/dimplex_pin_responder.yaml`](../../firmware/dimplex_pin_responder.yaml) that answers the heater's passkey request
- **Bond**: the long-term key the proxy and the heater share after the first pairing
- **Link**: one Generic Attribute Profile (GATT) connection from Home Assistant, through the proxy, to the heater
- **Operation**: one connect, pair, GATT sequence and disconnect, run under the link's lock

## Config entries

The integration uses one config entry per heater and at most one shared "Dimplex" entry.

### Heater entries

A heater entry describes one heater and the proxy that holds its bond. Its `unique_id` is the heater's formatted media access control (MAC) address. Its data holds three keys:

- **`address`**: the heater's Bluetooth address
- **`proxy_source`**: the scanner source (Bluetooth MAC) of the pinned proxy
- **`passkey`**: the six-digit PIN from the heater display, absent when the proxy already held a bond at setup

Heater entries have no options flow. Reauthentication and reconfiguration run the pairing path again and update `proxy_source` and `passkey`.

### The Dimplex entry

The Dimplex entry holds settings that every heater shares. Its `unique_id` is `dimplex_settings` and its title is "Dimplex". The user adds it from the menu of the user step, which offers "heater" or "settings" while no Dimplex entry exists. It stores these values:

- **`refresh_token`** (data): the Dimplex sign-in token for firmware lookups, or none when the user did not sign in
- **`sync_clock`** (option): set heater clocks to Home Assistant's time, default on
- **`boost_minutes`** (option): length of the Boost preset, 1 to 240 minutes, default 60

The sign-in form takes an email address and a password. The integration keeps only the refresh token and drops the password. Only this entry has an options flow ([`config_flow.py`](../../custom_components/dimplex_ble/config_flow.py), `DimplexOptionsFlow`).

### How heaters read the shared settings

Heaters read the Dimplex entry directly, so the load order of entries does not matter. [`settings.py`](../../custom_components/dimplex_ble/settings.py) looks the entry up by its `unique_id` on each call and returns the defaults when it is missing. Setup of the Dimplex entry registers an update listener. The listener reloads every heater entry when the options change or when the sign-in appears or disappears. A renewed token alone reloads nothing. Adding the entry while Home Assistant runs also reloads every heater.

### Removal

Removing a heater entry deletes its two repair issues, its carried silence record and its schedule store file (`async_remove_entry` in [`__init__.py`](../../custom_components/dimplex_ble/__init__.py)). A device can be removed only while no connectable scanner hears the heater.

## Module map

Each Python module in `custom_components/dimplex_ble` has one job:

- **`__init__.py`**: sets up heater entries (link, coordinator, listeners, timers, device), registers the served thermostat-card JavaScript resource when HTTP is loaded, and cleans up on removal
- **`calendar.py`**: three read-only calendars of the timer programmes (User Timer, Home All Day, Out All Day)
- **`climate.py`**: the climate entity with Heat and Auto modes and the presets, including Boost and Away
- **`cloud.py`**: Dimplex cloud client for sign-in, firmware lookup and download
- **`config_flow.py`**: commissioning, reauthentication, reconfiguration, the proxy survey and the Dimplex options flow
- **`const.py`**: domain, configuration keys, intervals, platforms and the fixed entity `unique_id` suffixes
- **`coordinator.py`**: the per-heater `DataUpdateCoordinator`, slow reads, write paths and failure mapping
- **`schedules.py`**: `TimerProgrammes`, the coordinator's timer programmes: which records a poll reads, the weeks the calendars show, saving with readback, restoring and the flush of waiting changes
- **`datetime.py`**: the Away return time
- **`diagnostics.py`**: the redacted diagnostics export
- **`discovery.py`**: recognizes panel heater advertisement names
- **`entity.py`**: base entity, device info and `unique_id` construction
- **`errors.py`**: the integration's exception types and the mapping to Home Assistant errors
- **`firmware.py`**: the shared Dimplex account session and token renewal
- **`link.py`**: `HeaterLink`, the pinned route, settle wait, security lock, connect, pair, clock check, GATT operations and firmware flashing
- **`number.py`**: Away, Boost and Setback temperatures and the room temperature offset
- **`requested.py`**: values shown while they are written (optimistic UI)
- **`ota.py`**: firmware image checks and the over-the-air (OTA) frame sequence
- **`protocol.py`**: GATT addresses and byte encoding and decoding of every Dimplex parameter (see [protocol.md](protocol.md))
- **`responder.py`**: calls the proxy's PIN responder actions through the ESPHome native application programming interface (API) client and redacts the PIN from logs
- **`schedule_keeper.py`**: the schedule backup and the queue of schedule changes not yet written
- **`select.py`**: the display temperature unit
- **`sensor.py`**: diagnostic sensors, including estimated power and estimated energy
- **`services.py`**: the actions `set_schedule`, `get_schedule`, `restore_schedule` and `get_gatt_services`
- **`settings.py`**: reads the Dimplex entry and reloads heaters when it changes
- **`stall.py`**: the stopped-responding repair
- **`switch.py`**: Sound, Setback, open window detection, pre-emptive heating and Advance
- **`update.py`**: the firmware update entity

The folder also holds `manifest.json` (Bluetooth matchers, dependencies on `bluetooth_adapters` and `esphome`; HTTP is an optional dependency for serving the dashboard card), `services.yaml`, `icons.json`, `translations/en.json` and `brand/`.

## Dashboard thermostat card

The optional `frontend/dimplex-thermostat-card.js` is served at `/dimplex_ble/dimplex-thermostat-card.js` through Home Assistant HTTP's single-file static-path registration with cache headers disabled. Registration runs only when HTTP is already loaded, so importing and setting up the integration in headless environments does not require the HTTP component. The manifest must declare the HTTP dependency so normal component ordering guarantees HTTP is loaded before this integration; that manifest change is outside this change and remains required.

The card is a presentation of the existing climate entity, not a second climate or command path. It reads the read-only `programme_target_temperature` in °C for an Auto display and does not change it. Adjusting a target uses one normal `climate.set_temperature` call, matching the native climate control; in plain Auto, that existing call introduces Manual. Mode and preset selection remain available through entity more-info. Scene restoration remains governed by the climate entity's native scene behavior; no standard target is introduced for Auto, and the card does not alter scene safety.

## Connection model

Every operation opens its own link through the pinned proxy and closes it at the end. The decision to stop holding links followed repeated heater stalls on held links; see the 2026-11-25 entries in the [ledger](research/investigation-2026-11-24/ledger.md).

### Cadence

The coordinator polls every 60 seconds (`UPDATE_INTERVAL` in [`const.py`](../../custom_components/dimplex_ble/const.py)). Each poll is one operation, and slower reads ride on it:

- **Every poll**: the snapshot (room temperature, mode, setpoint, Away, Boost, error code, output and the other mapped fields)
- **Every 5 minutes and after a setting write**: the appliance id, Sound, Setback and the temperature offset (`SLOW_SETTINGS`)
- **Every 6 hours and after a failed schedule save**: the three timer programmes, seven days each
- **Every 12 hours**: the firmware lookup of the update entity, which uses the cloud and not the link

Slow settings stay due until every one of them was read. A failed settings read does not fail the poll, and it never suppresses the schedule read.

### One operation

`HeaterLink._operation` in [`link.py`](../../custom_components/dimplex_ble/link.py) runs every GATT sequence. It takes the link's lock, connects and pairs, asks once per link for fast connection parameters, runs the clock check when due, yields the client and disconnects on every outcome. A GATT error drops the link and raises `HeaterUnavailableError`. Commands such as a setpoint write run as their own operation and do not wait for the next poll.

### A fast poll

Two measures cut the GATT part of a poll from 5.2 s to 2.0 s on hardware ([benchmark](research/proxy-capacity-benchmark.md), section 2):

- **Connection parameters:** the first operation on a new link calls `set_connection_params` with a 7.5-15 ms interval, no slave latency and a 4 s supervision timeout (`CONNECTION_PARAMS`). The heater asks for slave latency 4, which lets it skip 4 connection events before it answers. The call runs after the security lock is released, waits at most 5 s, and a refusal or a client without the call only costs speed. The firmware update runs on its own link and does not ask.
- **Reads sent together:** `_read_snapshot` sends the plain reads and the selector reads at once, and the proxy queues them on the link. A selector read is a write then a read of one characteristic, so the two room temperature records (selectors 1 and 2) stay one after the other. When one operation fails, the others are cancelled and awaited before the link is dropped. Due settings and timer programmes are still read one at a time: they are rare, and the programmes share one selector.

The identity fields (model, product code, firmware versions) are still read on every poll. With the reads sent together they cost almost nothing, and a firmware update changes the versions.

### Settle time

The heater needs 10 seconds of quiet after a link ends before it accepts a new one (`HEATER_SETTLE_S`). A shared registry keeps each heater's last link-down time, so a command right after a poll waits up to 10 seconds. The basis is two hardware reconnects within 23 ms that failed, plus Dimplex's own guidance ([findings](research/esphome-ble-findings.md#heater-settle-time)).

After it submits a [force-disconnect request](#force-disconnect-after-a-leaked-link), the link conservatively starts the settle timer. The proxy does not confirm that an untracked link actually ended.

### Link lease per proxy

A proxy holds at most 2 links at once (`PROXY_LINKS`). An ESP32-S3 controller refuses a third link that has no GATT cache. That happened after Home Assistant restarts, when every heater connected at once (RC-4, [benchmark](research/proxy-capacity-benchmark.md) section 3). Heater counts measured with the lease are in benchmark section 6. `_ProxyLinks` in [`link.py`](../../custom_components/dimplex_ble/link.py) leases the links:

- A heater takes a lease after the settle wait. It resolves the route under the security lock, so a proxy API that reconnected during either wait is used through its new scanner. The disconnect runs to its native end before the lease is handed on. On a failed disconnect, return the lease anyway so the proxy's queue does not stop.
- A timed-out connect may leave an untracked link. Cleanup finishes while the attempt still owns the lease and security lock, even if the caller cancelled.
- Waiters get a lease in arrival order. A cancelled waiter leaves the line.
- The proxy's reported slots cap the limit, and connections of other BLE devices lower it: the lease counts the slot allocations that no lease holds. The limit never goes below 1 link, so a device that keeps its connections cannot lock every heater out.
- A wait longer than 1 second writes a `PROXY_LINK_WAIT` debug line.

The lease lives in `hass.data`, so the config flow's links count too. A link the config flow keeps open for its verification snapshot keeps its lease.

### Never abandon connect or pair

`connect()` and `pair()` run as their own tasks and always run to their native end, even when Home Assistant cancels the caller. Aborting a security procedure makes ESP-IDF, Espressif's development framework for the ESP32, delete the bond (RC-2). Cancelling a forming connect leaves a stale GATT record that refuses every connect until the proxy reboots (RC-3). Both root causes are in [esphome-ble-findings.md](research/esphome-ble-findings.md#verified-root-causes).

### Force-disconnect after a leaked link

A connect given up mid-setup can leave the proxy's controller holding an untracked link. The integration can submit `dimplex_force_disconnect(address)` on the same proxy after a connection timeout, but only when the proxy reports a free slot and does not report a tracked connection to the heater. It does not submit disconnects for missing advertisements, completed connection errors, or a replaced proxy session.

The integration attempts at most one cleanup per heater and route per 60 seconds. On the bench (2026-12-03) the action cleared 4 of 4 leaked links in 0.3 to 0.5 seconds, but the action has no confirmation channel. Proxies without the action cannot run this cleanup.

### Link reuse

Only the config flow reuses a link. `HeaterLink.async_pair` leaves the link open, and the flow's verification snapshot runs over it. `_ensure_link` reuses a client only while it is connected and was built on the current scanner object. At runtime every operation disconnects, so the next operation always connects again.

### Advertisements

Each heater registers a callback for every advertisement of its address, including identical repeats that change-driven callbacks skip. When the last poll failed and the advertisement came from the pinned proxy, the coordinator requests a refresh at once.

After a failed connect or a GATT failure that closes the link, retries wait until the pinned proxy sees a new advertisement. A cached sighting from before the failure cannot start another connect or occupy the proxy while the heater remains silent. A fresh sighting still wakes recovery, and normal polling does not require this extra check. This does not reset a silent heater or switch to a different proxy.

### A poll, step by step

The diagram shows one successful poll on a heater whose bond is intact:

```mermaid
sequenceDiagram
    participant C as Coordinator
    participant L as HeaterLink
    participant P as ESPHome proxy
    participant H as Heater
    C->>L: async_snapshot(due settings, due programmes)
    L->>L: wait out the settle time
    L->>L: take a link lease on the proxy, check the pinned route
    L->>L: take the proxy's security lock
    L->>P: dimplex_pin_arm(address, stored PIN) over the native API
    L->>P: connect with cached services
    P->>H: BLE connect
    L->>P: pair()
    P->>H: re-encrypt with the bond
    L->>P: dimplex_pin_clear
    L->>L: release the security lock
    L->>P: set_connection_params(7.5-15 ms, latency 0, 4 s)
    L->>H: read the clock, write it when more than 60 s off
    L->>H: read the snapshot (all reads together), then due settings and due programmes
    L->>P: disconnect
    L->>L: return the link lease
    L-->>C: snapshot, settings, schedules
```

The responder is armed before the connect and cleared after `pair()` ends, both under the proxy's security lock. With an intact bond `pair()` re-encrypts and the responder is never asked. With a lost bond the heater asks for its passkey, and the armed PIN re-creates the bond without user action. An entry without a stored PIN (set up while the proxy already held the bond) has nothing to arm: the passkey request starts reauthentication instead. All GATT reads happen after the lock is released, so other heaters on the same proxy can pair meanwhile, up to the link lease.

## Pairing and the PIN responder

ESPHome's native API has no passkey message, so a stock ESPHome package on the proxy answers the heater's PIN request. Home Assistant hands the PIN to that package immediately before it pairs.

### The firmware package

[`firmware/dimplex_pin_responder.yaml`](../../firmware/dimplex_pin_responder.yaml) keeps the PIN in memory only, with `1000000` meaning disarmed. A passkey request replaces any earlier wait and fires an event with only the heater address. The responder waits up to 25 seconds, below the 30-second Security Manager Protocol (SMP) response timer, and only replies with a PIN armed in the last three minutes.

Two API actions control the request, and a third drops a leaked link:

- **`dimplex_pin_arm(address, passkey)`**: retargeting or arming with `1000000` cancels the previous wait. A valid PIN for the same heater supplies the current request without cancelling it. Invalid addresses disarm and detach the responder.
- **`dimplex_pin_clear()`**: cancels the pending reply, disarms the PIN, and detaches the client
- **`dimplex_force_disconnect(address)`**: disconnects the heater at the controller, even when ESPHome does not track the link; see [Force-disconnect after a leaked link](#force-disconnect-after-a-leaked-link)

The responder reserves one controller connection slot in addition to `dimplex_other_ble_slots`. Set that substitution to the total slots reserved by all other BLE components, including the proxy. The reference selects three for the listed generic boards and four for the pinned WT32-ETH01 package without changing the proxy's slot count. This build setting does not change the integration's two-link concurrency policy.

The package sets `io_capability: keyboard_only` and requires ESPHome 2026.11.0 or newer. ESP-IDF's default authentication request is already `SC_MITM_BOND`: ESP-IDF 5.5.6 sets it in `bta_dm_co_security_param_init()` (`components/bt/host/bluedroid/bta/dm/bta_dm_co.c`), and ESPHome overrides it only when `auth_req_mode` is set. The package must be merged after the stock proxy package, whose `min_version` would otherwise win. It also extends the stock `ota_esphome` with `encryption: {}`: without it, ESPHome only offers OTA encryption and accepts unauthenticated plaintext uploads, and a replaced firmware could capture every PIN. The encryption inherits the `api` key, which must therefore be in the YAML rather than provisioned by Home Assistant at runtime. Tested on 2026-11-25 on the classic ESP32 test board: an unauthenticated plaintext upload succeeded before and was refused after; an encrypted upload with the key still succeeded. [`firmware/example-bluetooth-proxy.yaml`](../../firmware/example-bluetooth-proxy.yaml) shows a complete proxy. It removes the stock proxy's password-less fallback access point and its **Factory reset** button, which Home Assistant shows as a button entity. The board files listed in the example all define that button as `factory_reset_btn`, and an Ethernet board deletes the `wifi:` block together with the access point. Both variants pass `esphome config` (ESPHome 2026.11.2, S3 and WT32-ETH01, 2026-12-05).

The integration's `CONNECT_TIMEOUT` (25 s) is above the proxy's `connection_timeout` (ESPHome `esp32_ble`, default 20 s). That setting becomes ESP-IDF's `CONFIG_BT_BLE_ESTAB_LINK_CONN_TOUT`, so it bounds only link establishment, not service discovery. The proxy therefore ends a link that never forms before Home Assistant gives the connect up, so an abandoned connect keeps no slot. A connect, including service discovery, may take up to 25 s; a link that forms only at the proxy's 20 s limit leaves 5 s for discovery. The benchmark measured cached connects of up to 18 s and one uncached connect of 24.8 s ([benchmark](research/proxy-capacity-benchmark.md), section 2): all fit, but the uncached one barely, so a slower first connect counts as a failed connect and is retried at the next poll. The old 15 s limit failed all three. The package leaves the proxy setting at its default.

Both actions read the heater address with one parser, the `dimplex_parse_address` global: `AA:BB:CC:DD:EE:FF` in either case, with colons between the octets. Anything else disarms the PIN or skips the disconnect, with a `pin arm: bad address` or `force disconnect: bad address` warning in the proxy log. Checked on the kitchen proxy on 2026-12-06: both cases of a valid address reached `esp_ble_gap_disconnect`; a dash separator, a short address and a non-hex digit were refused by both actions.

Two proxy settings stay at their defaults on purpose:

- **`CONFIG_BT_BLE_SMP_REMOVE_BOND_ON_PAIR_FAIL_AS_CENTRAL`** stays on (ESP-IDF's default). A failed encryption then deletes the proxy's bond ([benchmark](research/proxy-capacity-benchmark.md), section 4), and the next connect pairs again. That needs no user action when the config entry stores the PIN; an entry set up while the proxy already held the bond has none, and Home Assistant then asks for reauthentication. Turned off, a proxy would keep a key the heater no longer has, for example after the heater evicted the bond when its bond table was full (its limit is unknown), and every later encryption would fail with no way back to a fresh pairing. The two causes of failed encryption the integration controls are gone: the security lock keeps encryptions from overlapping, and connect and pair always run to their end.
- **The log level** stays at the stock `DEBUG`. The proxy logs carry no passkey at that level (checked in the captures from 2026-12-04 and 2026-12-05), and they are what diagnoses a silent heater.

The disconnect action can end both tracked and untracked links. Home Assistant only asks for it after a timed-out open on the same proxy session; it does not try to disconnect a heater based on radio silence alone.

### How Home Assistant arms the PIN

[`responder.py`](../../custom_components/dimplex_ble/responder.py) finds the loaded ESPHome config entry whose Bluetooth MAC equals the pinned scanner source. It calls the action on that entry's own `APIClient.execute_service`. It never uses `hass.services`, because a service call would put the PIN on the event bus and into the recorder. The event from the proxy to Home Assistant (`esphome.dimplex_passkey_request`) does travel on the event bus, but it carries no PIN.

### Keeping the PIN out of logs

aioesphomeapi logs every action it sends, with arguments, at DEBUG level. `_RedactPinFilter` on the `aioesphomeapi.connection` logger replaces the arguments of the arm action with `**REDACTED**`. The integration's own log lines say only `pin=set` or `pin=target-only`. Diagnostics redact the PIN with the address and proxy source. Hosts should still keep `aioesphomeapi.connection` at `info`.

### Ordering rules

Three rules govern every pairing, each backed by a hardware finding:

- **Arm before connect**: the heater starts SMP the moment the link is up, so a responder armed later misses the request (RC-5)
- **One security lock per proxy**: the proxy holds one responder state for all its heaters, so only the pairing that holds the lock may arm or clear it
- **Reauthentication only for SMP reason 81**: only reason 81 was observed for a wrong PIN; every other code stays transient

### An entry without a stored PIN

An entry created on a proxy that already held the bond stores no PIN. Such an entry listens for the passkey event from its own proxy. When the event arrives, the bond is gone and nothing can answer, so the entry starts reauthentication.

## Proxy pinning and proxy choice

The bond belongs to one proxy, so each heater stays pinned to the proxy chosen at setup. The config flow helps the user choose a proxy that can carry the heater.

### Pinning

`HeaterLink.route()` returns a route only when the pinned scanner currently sees the heater. The link then builds its client with `scanner.connector.client`, because habluetooth cannot pin a connection to a source. When the route is missing, the operation fails with `HeaterUnavailableError`. A proxy whose API reconnected registers a new scanner object, and the link drops any client built on the old one. Moving a heater to another proxy means a reconfiguration and possibly a new PIN. Heaters keep bonds with several centrals ([H14](research/esphome-ble-findings.md#h14-heater-keeps-bonds-with-several-centrals)).

### The proxy survey

`_survey_proxies` in [`config_flow.py`](../../custom_components/dimplex_ble/config_flow.py) lists every proxy that hears the heater. A proxy is selectable only when a link could go through it (`responder.can_route`, the same test as `HeaterLink.route`): it exposes both responder actions, its API is connected and its scanner has a connector. Other proxies appear in a "Not shown" note. The survey ranks selectable proxies by `_Candidate.sort_key`:

1. **Slots**: a free slot, then slot information unknown, then no free slot
2. **Signal**: good, then weak (below −85 dBm), then no reading (ESPHome reports 0 or −127 dBm)
3. **The current proxy** (reconfiguration), which already holds the bond. It comes after signal, so a weak current proxy is not preselected when another hears the heater well
4. **Fewer connections**: the larger of the live allocations and the number of heater entries pinned to that proxy (the heater's own entry only counts on its current proxy, which ranks earlier anyway)
5. **Stronger signal**, then the name

The number of heaters is no limit: the [link lease](#link-lease-per-proxy) keeps each proxy at two links and queues the rest. The −85 dBm line comes from prior art, which reports that links worse than −85 dBm drop ([hardware research](research/dimplex-ble-hardware-research.md)); this project has not measured it. The first option carries the "Recommended" label. Each option shows at most one tag, by priority: "⚠ full", "⚠ weak signal", "current", "Recommended". When every proxy is full, the form shows a warning but still lets the user choose: if the heaters' own links fill the proxy, pairing waits in the lease's line; if other Bluetooth devices hold the slots, the lease still allows one link and the connect can fail.

### Repairs release the link first

Reauthentication and reconfiguration unload the heater entry before the survey. The flow then waits up to 30 seconds for any responder proxy to hear the heater, and 5 more seconds for the others. A proxy chosen once is not surveyed again before pairing.

## Setup pairing

Commissioning, reauthentication and reconfiguration share one pairing path. The flow asks for the PIN only after the heater shows it.

### The pairing path

The user chooses a heater from Bluetooth discovery or a list, then a proxy. The flow builds a `HeaterLink` without a PIN and starts `async_pair(None)` as a task. That task arms the responder with "target only", connects without the service cache and pairs. The flow shows a progress step and waits for the first of two outcomes:

- **The pairing ends**: success means the proxy already held a bond, so no PIN is needed; failure offers a retry
- **The passkey event arrives**: the heater shows its PIN, and the flow offers the PIN form or "show the PIN again"

A submitted PIN goes to `async_deliver_pin`, which arms it only while this pairing holds the proxy's lock. If the first pairing already ended, for example after the 30 second timeout, the flow pairs again with the PIN armed before connect. SMP reason 81 means a wrong PIN: the flow starts a new pairing and shows the form again with an error. On success the flow reads one snapshot over the same link, closes the link and stores the address, proxy and PIN.

```mermaid
sequenceDiagram
    actor U as User
    participant F as Config flow
    participant L as HeaterLink
    participant P as ESPHome proxy
    participant H as Heater
    U->>F: choose heater and proxy
    F->>L: async_pair(None)
    L->>P: dimplex_pin_arm(address, target only)
    L->>P: connect without cache, then pair()
    P->>H: connect and start pairing
    H->>H: show the six-digit PIN
    H->>P: passkey request
    P-->>F: esphome.dimplex_passkey_request (address only)
    F->>U: PIN form
    U->>F: PIN from the display
    F->>L: async_deliver_pin(PIN)
    L->>P: dimplex_pin_arm(address, PIN)
    P->>H: passkey reply
    L->>P: dimplex_pin_clear
    F->>L: verification snapshot on the same link
    F->>L: async_close()
    F->>F: create or update the entry
```

### Flow removal

A flow the user closes never cancels a running `pair()`. `async_remove` hands the pairing task to a background cleanup that waits for it, closes the link and reloads a paused entry. The cleanup never clears the responder, because another heater's pairing may own it.

## Stopped-responding repair

[`stall.py`](../../custom_components/dimplex_ble/stall.py) raises the warning issue `heater_stalled_<entry_id>` when a heater's polls have failed for 5 minutes (`STALL_AFTER`, five polls) while its pinned proxy's API is connected. The next successful poll deletes it. The issue is not fixable from Home Assistant.

The repair cannot distinguish an old open link from power, radio, or connection problems. It asks the user to check the proxy and heater rather than diagnosing a leak from silence.

- **A fresh advertisement after a miss**: a loaded heater can request an early refresh when its pinned proxy reports a new connectable advertisement. Bursts can start at most one extra refresh per poll interval. Normal polling, the settle delay, and PIN rejection handling stay in effect.
- **Heard by another proxy**: only a recent advertisement (within one poll interval) from a selectable proxy, with no recent pinned sighting, triggers the Reconfigure advice. Cached sightings don't prove the heater is in range now.
- **Polling stops**: unloading the entry (disabled, reloaded, removed) forgets the start, and a poll that ends with the heater asking for a PIN counts as an answer, so time without polls never counts as failing.
- **Proxy offline**: a failed poll while the proxy's API is down forgets the start and deletes a shown repair, whose advice would point at a proxy Home Assistant already shows as unavailable. Home Assistant already shows the proxy as unavailable, and the 5 minutes start again once it is back.
- **Setup retries**: if a heater fails its first poll, HA retries setup on its normal backoff. A fresh connectable advertisement from the pinned proxy can wake that retry early, at most once per minute. Leaving the retry state removes the temporary listener. The start of the failures lives in `hass.data`, so it survives replacing the coordinator.
- **After a restart**: the issue is not persistent, so the registry keeps only an inactive record. A heater still failing gets the repair again.

## Timer programmes and the schedule keeper

`TimerProgrammes` in [`schedules.py`](../../custom_components/dimplex_ble/schedules.py) owns everything about the timer programmes for one heater, as `coordinator.timers`. The coordinator asks it which programme records the next poll reads, hands it what the poll read, and calls it after every successful poll so it can write the changes that waited for the heater. It saves and restores through the coordinator's `async_command`, so a failed save maps to the same Home Assistant errors as any other write.

`ScheduleKeeper` in [`schedule_keeper.py`](../../custom_components/dimplex_ble/schedule_keeper.py) keeps a backup of each timer programme and the changes the heater has not received yet. Both live in one Home Assistant `Store` per entry (`dimplex_ble.<entry_id>.schedules`) and survive restarts.

### Backup

The first complete read seeds the backup. After that, a read fills only days the backup does not know yet. Days saved through Home Assistant replace backup days, and a read never does. A heater reset to its factory schedule therefore never overwrites the backup. `restore_schedule` writes whole weeks from the backup and refuses a partial week.

Each restore request checks every affected day before saving on the same connection. Old queue entries without a recorded intent can be confirmed when the heater already matches them, but are never replayed automatically. Independently queued requests cannot block each other.

### Saving and the pending queue

Before saving, the link checks the heater's live range for every temperature it will write. It saves and reads back one day at a time. A confirmed mismatch is dropped. An unconfirmed attempt replaces any older queued value for that day; it can only be retried if the day still matches what was read before the attempt. Unsent days are queued on a lost link, not on cancellation. Confirmed days stay in the backup in either case. A waiting change raises the `schedule_pending_<entry_id>` repair.

Once unload begins, no further schedule save is sent. The old keeper finishes any in-flight readback and storage write before reload or removal, so no delayed save can recreate a removed backup.

## Clock sync

The heater runs its timer programmes from its own clock, so a drifting clock heats at the wrong times. [RC-6](research/investigation-2026-11-24/final-report.md#3-root-causes) found three heater clocks more than two hours slow.

The integration reads the heater's clock and stores the measured offset for diagnostics. With clock sync enabled, it writes Home Assistant's local time in whole minutes if the offset exceeds 60 seconds or the daylight saving flag differs. It reads the clock again after writing; an acknowledgement alone does not confirm the correction. A failed clock check does not fail other heater operations. Changing the clock-sync option reloads the heaters.

## Showing a change before the heater confirms it

A write takes 5 to 10 seconds, because each one connects and pairs. Every write path except schedule saves (which read each day back first) therefore calls `DimplexCoordinator.async_show` with the snapshot fields or settings the write will change, after validation and after reading anything the write depends on:

```text
async_show(fields, settings)
  show the requested values and notify the entities
  run the write
    a poll that finishes meanwhile records the heater's value and keeps showing the request
  on success: keep showing it until the next poll reads it back
  on failure: show the heater's last reported value, then raise
```

`Requested` in [`requested.py`](../../custom_components/dimplex_ble/requested.py) keeps each request next to the heater's last report, and settles it by the token `request` returned, so two identical requests in flight stay apart. A newer request for the same field outlives the older one: two quick changes never show the first value again, and if the first is written while the second fails, the first becomes the heater's report. A setting the heater never reported is removed again when its write fails. A write the heater acknowledged counts as the heater's value until the next poll reads it back, as it did before optimistic UI: every write uses write-with-response, and the records the heater is known to refuse (Setback, Away) are read back in the same operation.

A mode change also shows the target that mode holds, because the heater keeps one per mode. Frost Protect holds 7 °C (`FROST_PROTECT_TEMPERATURE_C`). Manual and Eco each keep their own setpoint, so the coordinator remembers the setpoint every poll reports in Manual or Eco with Boost's minutes read as 0, and shows it with the new mode. During Boost the setpoint is Boost's: a target set then keeps the memory, and a poll that overlaps ending Boost (the heater restores the mode's setpoint within 1.5 seconds) teaches nothing. It learns only from polls, which report the mode the heater filed the setpoint under: a setpoint write forgets every remembered target before it is sent and again when it ends, and a poll that started before the write ended teaches nothing (`_mode_targets_epoch`), because a Manual setpoint of 19 °C or less makes the heater report Eco, and a failed write may still have arrived. A mode not seen since setup or since that write shows no target until the confirming poll, never the previous mode's. A mode write that keeps the mode, or selects a timer programme, leaves the shown target alone. A target changed on the heater's buttons in the other mode shows the remembered value until that poll corrects it. In Home Assistant history before this, every switch showed the previous mode's target for 15 to 35 seconds (2026-12-03 to 2026-12-08). Timer programmes and Away need nothing extra: their target comes from their own records.

In Auto, the projected schedule target is the read-only `programme_target_temperature` attribute in °C, not the thermostat's `temperature` attribute. This lets a Home Assistant scene restore the programme without issuing a temperature override. Explicit `climate.set_temperature` calls still write to the heater.

A decision that depends on the mode is made under the Away lock, which every mode, Away and Boost write holds. There the shown mode is the one last written or reported, never a request still on its way. `async_set_target` routes the climate target this way (setpoint, Away temperature, or Manual with the setpoint from a timer programme), and `async_set_advance` checks for a timer programme. The diagnostics list the fields and settings still being written under `coordinator.requested`.

`async_show` is a plain context manager that runs in the event loop: the service call still waits for the write, so automations and scripts get its error. A failed or cancelled write may have reached the heater anyway, because connect and pair are never abandoned and a write of several values can stop part way. The next poll shows it. A failed write of one value makes no extra poll, because that poll would usually fail too and use up the one-miss tolerance. A failed write of several values (Boost's minutes and setpoint, Manual and the setpoint, leaving Away with the new mode) can have written the first ones, so `_async_write_values` polls before the error leaves `async_show`: what the heater then holds is recorded as its report and shown. A setpoint change waiting behind a mode, Away or Boost write shows once that write releases the Away lock.

## Write paths for Boost, Away, Advance and Setback

Records whose other fields must survive are read and written in the same Bluetooth operation. The coordinator serializes mode, Away, and Boost writes so they cannot interrupt each other's checks.

### Boost

Starting Boost reads the heater's current limit and remaining time, writes the requested minutes (`0x1027`), and checks that a new countdown has started before writing the temperature (`0x1023`). A countdown that may be left over from an earlier Boost does not confirm a new one. Boost is refused during Away. Ending Boost writes 0, waits 1.5 seconds for the heater to restore its mode, and verifies that the countdown reached zero.

### Away

Starting Away requires a return minute later than the heater's clock. That check runs before ending Boost and again if Boost had to stop. Home Assistant only shows Away as active after it reads back the requested return minute with the active flag set. Starting Away keeps the heater's current Away temperature. Changing the temperature requires Away to still be active, because another Away-record write can start it again. Leaving Away writes the inactive record and the new heating mode in one operation.

### Advance

Advance is a one-byte write to `0x100D` followed by a refresh. The switch refuses Advance outside a timer programme and during Away. A confirmed Advance applies only to the scheduled period or gap in which it was read; the switch and programme temperature stop using it at the next boundary.

### Setback

The Setback record (`0x1016`) holds both the on/off flag and the Setback temperature. Changing either one reads the record and writes it back with the other part kept, in one operation. A change made on the heater's menu since the last poll therefore survives.

## Entities and categories

Each heater gets one device with entities on eight platforms. Only the climate entity has no entity category, so automatic dashboards show only the climate entity. `test_only_the_climate_entity_appears_on_dashboards` in `tests/test_runtime.py` enforces this rule.

### Entities by category

The entities split into three groups:

- **No category**: climate (named after the heater, Heat and Auto, presets including Boost and Away)
- **Configuration**: Away return time, Away temperature, Boost temperature, Setback temperature, temperature offset (disabled by default), display unit, Sound, Setback, open window detection, pre-emptive heating, Advance, the three schedule calendars (Home All Day and Out All Day disabled by default), firmware update
- **Diagnostic**: Boost time remaining, error code, estimated power, estimated energy, operating mode, rated power, display temperature and output power (the last four disabled by default)

### Identity

An entity's `unique_id` is `<mac>_<suffix>`. The suffixes are fixed in `UNIQUE_ID_SUFFIXES` and never derived from translation keys, so a renamed key keeps the entity's identity. The device is registered before the first refresh, so a setup retry still offers the device's name and area. A listener keeps the device's software version in step with the version the heater reports.

### Estimated energy

The heater has no power meter. Estimated power is rated power times the output percentage. Estimated energy integrates that power over time and restores its total after a restart. It stops counting at a missed poll or when the last confirmed sample ages out. Optimistic changes do not renew the sample.

## Diagnostics

[`diagnostics.py`](../../custom_components/dimplex_ble/diagnostics.py) exports the entry, the link state, the schedule shape and the coordinator state. It redacts the address, the PIN, the proxy source and the Away return time. Schedules appear as a period count per day, because exact times describe a household routine. The link section shows whether the route is seen, whether the responder is present, the clock sync setting and the last clock offset.

## Firmware updates

The update entity offers Dimplex's latest display firmware and flashes it over the link. [firmware-update.md](firmware-update.md) describes the flow in detail.

At a high level, the entity needs three things: a Dimplex sign-in in the Dimplex entry, the appliance id read from the heater (`0x2002`) and the stored PIN. It checks the cloud every 12 hours through the shared account in [`firmware.py`](../../custom_components/dimplex_ble/firmware.py). An install downloads and checks the image, then `HeaterLink.async_flash` sends it on a fresh link without the service cache, so the proxy negotiates a larger maximum transmission unit (MTU). Afterwards the entity re-reads the heater for about a minute until it reports the new version. A refused refresh token starts reauthentication of the Dimplex entry.

## Errors and exception mapping

The integration raises its own exception types inside the link and maps them to Home Assistant errors in one place. [`errors.py`](../../custom_components/dimplex_ble/errors.py) holds both.

### Integration exceptions

Each exception type carries a translation key:

- **`HeaterUnavailableError`** (`cannot_connect`): route not seen, connect or GATT failure, pairing that did not complete, proxy API down
- **`ResponderMissingError`** (`responder_missing`): the pinned proxy lacks the responder actions; a subclass of `HeaterUnavailableError`
- **`HeaterAuthError`** (`reauth_required`): the heater rejected the stored PIN
- **`CharacteristicError`** (`characteristic_unavailable`): a characteristic is missing or not writable
- **`DimplexProtocolError`** (`invalid_gatt_request`): a value cannot be encoded, raised by `protocol.py`

### Translation from native errors

Pairing reason 81 means the heater rejected the PIN. Other pairing failures, transport errors, and unknown GATT errors are treated as temporary link failures. When the connection is still open, an optional read that explicitly reports Read Not Permitted, Request Not Supported, or Attribute Not Found leaves that field unknown without discarding the poll. This exception does not apply to a selector write or a disconnected link. A missing schedule day stays due for another poll.

### Mapping to Home Assistant

The coordinator maps failures differently for polls and for commands:

- **Poll, `HeaterAuthError`**: `ConfigEntryAuthFailed`, which starts reauthentication and stops polling
- **Poll, any other `DimplexError`**: the first failure after a good poll keeps the last snapshot and logs `POLL_MISSED`; the next failure in a row raises `UpdateFailed`, so entities become unavailable until the next good poll. An isolated connect timeout (1–2 % of polls, 25 Nov 2026) no longer makes every entity flash unavailable.
- **Command, `HeaterAuthError`**: starts reauthentication, then raises `HomeAssistantError`
- **Command, `CharacteristicError` or `DimplexProtocolError`**: `ServiceValidationError`
- **Command, any other `DimplexError`**: `HomeAssistantError`
- **Invalid input**: `ServiceValidationError` with a specific key, such as `invalid_setpoint` or `boost_not_in_away`
- **Cloud and flashing**: `cloud.AuthError` starts reauthentication of the Dimplex entry; download and flash failures raise `HomeAssistantError` with the reason as a placeholder

## Archive statements the code supersedes

The archive under [research/](research/) records how the design was reached, and some of its statements are out of date. Where they differ, the code is authoritative:

- **Connection mode**: the findings and the design addendum describe a persistent link with an optional per-poll mode; the code is per-poll only, with no option
- **Arm order**: the design addendum arms the responder after the connect; the code arms it before the connect (RC-5)
- **Connect helper**: the final report names bleak-retry-connector's `establish_connection`; the code calls `client.connect()` directly as a task that runs to its end
- **Firmware**: the final report says the integration only shows the installed version; the code now updates firmware through the Dimplex cloud
- **Archive paths**: code comments cite `docs/configr-firmware-analysis.md` and `docs/investigation-2026-11-24/`; those files now live under `docs/technical/research/`
