# EP4213 UI 5.0 communication catalog

Static firmware analysis, 2026-12-09. Scope: the Dimplex PLX050E Series C **EP4213 UI** image, its BLE server, and the Home Assistant (HA) integration. The 56 vendor characteristic values and their properties match three archived PLX050E captures exactly. The integration's [EP4213 registry](../../../custom_components/dimplex_ble/ep4213.py) labels the discovered inventory without granting access to any value. Unused addresses include aliases, fields without a write implementation, and installer, factory, security or transport operations. No live heater traffic, flash, or HA configuration change was made for this audit.

## Evidence and scope

- **Firmware:** `EP4213_IUI_5_0_PRD_240514.zip`, downloaded via Dimplex's normal per-heater lookup. ZIP SHA-256 `06389400d4adcadea953b73a0e68c302550fbed29cf2cfaae403b7894efc9e94`, matching the [previously archived release](ota-research.md#live-findings-2026-11-25-latest-plx050e-firmware). The 906,848-byte `.bin` is SHA-256 `fd0b736846568a0e9aafb00da9167dd14cea2d93264c8bc8908985d6b92181f8`; its appended ESP32 digest verifies. Release UI 5.0 and the image descriptor's `EP4213_IUI_4_0_PRD_240327` string are different fields. Six ESP32 image segments were mapped at their original virtual addresses in Ghidra (Xtensa LE, entry `0x4008119c`). Addresses below are virtual addresses, not ATT handles.
- **Wire observations:** the AM2086, AM6532 and AM8224 2026-11-16 captures in local `captures/`, [later authenticated reads](capability-matrix.md#complete-live-am6532-gatt-inventory), and [AM2086's actual upgrade to 5.0](../firmware-update.md#first-update-on-a-real-heater). The older captures were not taken on 5.0. Matching tables demonstrate structural compatibility, not identical firmware behavior across releases or PLXE models.
- **Published versus inferred:** the [Dimplex PLXE Series C manual, Issue 7](https://www.dimplex.co.uk/sites/g/files/emiian551/files/2024-03/PLXE%20-%20Series%20C%20Long%20Manual%20-%20Issue%207.pdf) documents front-panel behavior (§Modes, §Settings, §Advanced Settings) and Bluetooth software updates, not a GATT wire specification. [ConfigR 3.12.2](configr-entity-gap.md) defines a multi-family client vocabulary; a class or enum there is not EP4213 support. **Static** findings below require hardware confirmation before exposing additional writes. Known encodings and live evidence for supported operations are in [Bluetooth GATT protocol](../protocol.md).

### How the table was recovered

`ESP_GATTS_REG_EVT` at `0x400f4d20` registers five attribute tables through `0x400f6bc8`. The capture-matched table addresses are `0x3f40730c`, `0x3f4071a4`, `0x3f40700c`, `0x3f406c34`, `0x3f406bd4` (groups 0–3 and OTA). They have 41, 15, 17, 41 and 4 entries including declarations and the OTA CCCD. The registration callback appends assigned handles in `0x400f4788`. Read and write events compare those handles in `0x400f0c24` and `0x400f1dc0`. The table layouts, events and access flags use [ESP-IDF v4.4.4 GATT definitions](https://github.com/espressif/esp-idf/blob/v4.4.4/components/bt/host/bluedroid/api/include/api/esp_gatt_defs.h) and its [server API](https://github.com/espressif/esp-idf/blob/v4.4.4/components/bt/host/bluedroid/api/include/api/esp_gatts_api.h).

All 56 vendor values have application read branches. Of 40 values with any advertised write property, 36 have write-dispatch branches, including one that only logs (`0/0x1006`). Four have **no** write branch. Another 12 write branches in shared code target values that are **read-only in the capture-matched profile**. An ATT write response is not proof of a state change. The firmware also has a 31-value alternate table set using a subset of the same services and UUIDs with different access properties. It does not add characteristic identities, and is not the profile matched by the captures. The catalog does not treat its provisioning, factory or security paths as HA capabilities.

## Characteristic catalog

`R` = advertised read; `W` = write with response; `Wn` = write without response; `N` = notify; `I` = indicate. These are characteristic properties, not pairing permissions or evidence of accepted input. **Select** means HA writes a selector and reads the selected record, not that it exposes a setting. Sizes refer to application read values; static fields are labeled where the layout or behavior goes beyond the archived captures. `—` in HA means no characteristic value access by integration code; GATT discovery still lists it. HA coverage cross-check: [wire constants and parsers](../../../custom_components/dimplex_ble/protocol.py), [link I/O](../../../custom_components/dimplex_ble/link.py), [coordinator](../../../custom_components/dimplex_ble/coordinator.py) and [OTA](../../../custom_components/dimplex_ble/ota.py).

### Group 0 — clock, heat, timer

| Address | GATT | Read / write behavior | HA |
|---|---|---|---|
| `0/0x0006` | R/W | RTC, 7 bytes; clock read/write. | Read; conditional sync write |
| `0/0x1001` | R/W | Heating mode, 6 bytes. Setter `0x400eda10` clears bytes 2–5 and dispatches the supported main modes and timer programmes. Boost mode `05`, Standby `06` and Holiday timer `04` do not dispatch those operations in this setter. | Read/write supported modes; dedicated Boost/Away paths |
| `0/0x1002` | R/W | Whole schedule day, 31 bytes. Selector or save; three programmes × seven days × four slots. `0x400f3f38` maps wire day to `(day + 1) % 7` internally, consistent with verified wire Monday `0`. It returns a fractional temperature byte per slot, not necessarily padding. | Select all days and preserve tenths on read; writes require whole degrees |
| `0/0x1003` | R/W | Legacy setpoint alias. Both aliases read through `0x400f40a4` and write through `0x400ed948`. Also verified on AM2086 before the update. | —; `0x1023` is sufficient |
| `0/0x1005` | R/W | Display units, 1 byte; does not change GATT temperatures to Fahrenheit. | Read/write |
| `0/0x1006` | R/W | Setpoint range, 4 bytes, min whole/tenths then max whole/tenths (`0x400f4104`). Write branch logs but does not update bounds. | Read whole-degree bounds |
| `0/0x1007` | R/W | Open Window Detection: 9-byte read (enabled byte plus zeros, `0x400f4138`). The write handler (`0x400edb10`) has a separate maintenance branch beyond the enabled byte; not part of the ordinary switch. | Read and write enabled byte only |
| `0/0x1008` | R/W | Adaptive Start, 1 byte; setting read/write. | Read/write |
| `0/0x100D` | R/W | Advance and Boost status, 1 byte. `0x400edb8c` accepts Advance off/on in eligible modes; `0x4016a1cc` can report a Boost band in this byte. ConfigR's larger write enum is not implemented here. | 0/1 only; Boost state tracked on `0x1027` |
| `0/0x1011` | R/W | Error status, 1 byte (`0x400f415c`); **no write branch**. | Read |
| `0/0x1012` | R/W | Schedule event slot 1, 10 bytes; per-slot select/save (`0x400edbfc` and `0x400f4174`). **Not** the disconnect command. | —; use whole-day record |
| `0/0x1013` | R/W | Schedule event slot 2, 10 bytes; same setter, reader `0x400f41b8`. | —; use whole-day record |
| `0/0x1014` | R/W | Schedule event slot 3, 10 bytes; same setter, reader `0x400f41fc`. | —; use whole-day record |
| `0/0x1015` | R/W | Schedule event slot 4, 10 bytes; same setter, reader `0x400f4240`. | —; use whole-day record |
| `0/0x1016` | R/W | Setback enabled + temperature, 2 bytes; getter `0x400f4284`, bounded setter `0x400ee620`. | Read, modify one field, write and verify |
| `0/0x1017` | R/W | **Max Boost Duration**, 2 bytes. `0x4016a200` emits a fixed leading `01`; second-byte codes `67/6a/70/76/7c` map to 30/60/120/180/240 min. `0x400ee678` changes the persisted ceiling; the same state is checked by `0x400ee6d4`. Not a start/stop flag. | Read recognized codes and reject over-limit requests; do not write the ceiling |
| `0/0x1023` | R/W | Current target, 2 bytes: whole °C and tenths (`0x400f40a4`, `0x400ed948`). Both zero can mean no active target. | Decode tenths; writes remain whole degrees |
| `0/0x1027` | R/W | Boost countdown, 2 bytes; the setter interprets LE16 minutes and compares the requested band with the `0x1017` ceiling. Zero ends a running Boost. | Read, start/stop; reject requests over the known heater ceiling |
| `0/0x1028` | R/W | Stored Boost target, 2 bytes; setter `0x400ee790` uses the whole-degree byte and clamps it. | Read/write tested whole degrees |
| `0/0x102A` | R/W | Away, 7 bytes. Read `0x400f4310`; write `0x400ee7f4` has a state-dependent cancellation branch and a future-date check. Do not generalize older captures that entered Away with an inactive flag to all states on 5.0. | Read/modify/write; mode transition ends Away |

Earlier tests saw link drops during reads of `0x1012` and `0x1014`. The [earlier firmware report](heater-firmware-ble-analysis.md#22-connection-and-security) correctly identified the presence of a disconnect handler but assigned it the wrong characteristic. The table-to-handle join puts that handler on `2/0x700F`, not any schedule slot. The observed read failures remain unexplained by that handler.

### Group 1 — LCD, sensor and service operations

| Address | GATT | Read / write behavior | HA |
|---|---|---|---|
| `1/0x0001` | R/W | LCD/backlight working record, 4 bytes; `0x4016a268` copies it, `0x40169e7c` updates it only in a gated path. Not a readable selector transaction established by capture. RGB-like bytes match `3/0x1029` in old captures, but the firmware sources are different. | —; do not expose as a light |
| `1/0x0002` | R/W | TRIAC selector, 3 bytes. Selector 1/2 reads two active bits with a **shared** output percentage (`0x4016a290`); writes in normal operation select/read status (`0x400ee900`). Separate factory actuation kept out. | Select 1; do not count selector 2 as independent metered power |
| `1/0x0007` | R/W | Last keypress, 1 byte, firmware bitfield mapped to code 0–6 (`0x4016a2d4`); **no write branch or notify**. Prior isolated Enter/Back samples returned 3/6. | —; transient polled value, not a reliable HA event |
| `1/0x0008` | R/W | Temperature selector, 3 bytes (`0x400eea90`, `0x400f438c`). Room and LCD/controller are selectors 1 and 2. Other selectors do not yield a third valid temperature. | Select 1 and 2 |
| `1/0x300E` | R/W | One-byte OTA mode trigger (`0x400eeaec`). The setter acts on enable; a zero write does not clear the state in this function. | Writes during OTA only; does not read |
| `1/0x1010` | R/W | End-of-line test, 1 byte; factory read/write handlers (`0x4016a364`, `0x400eeb08`). | —; factory only |
| `1/0x1020` | R/W | Test mode, 1 byte; factory read/write handlers (`0x4016a37c`, `0x400eeb84`). | —; factory only |

### Group 2 — settings and link control

| Address | GATT | Read / write behavior | HA |
|---|---|---|---|
| `2/0x0005` | R/W | Key sound, 3 bytes. The setter `0x400eed58` persists only byte 0 (0/1) and zeros bytes 1–2. ConfigR's tone/volume fields are not gaps on this image. | Read/write on/off |
| `2/0x100A` | R/W | **Backlight timeout**, 1 byte. Setter `0x400eed7c` persists the value and scales it by 60,000 for the display timer. AM2086 returned `01`, consistent with the observed one-minute timeout. Zero skips the timer-driven off transition. | —; other values not live verified |
| `2/0x100B` | R/W | **LCD timeout**, 1 byte getter (`0x4016a3ac`); **no write branch**. Separate countdown from `0x100A`, also scaled in minutes in the display state machine. | —; optional read-only diagnostic |
| `2/0x100C` | R/W | RF communications flag, 1 byte. `0x400eeda4` persists 0/1; no proof it controls BLE or Wi-Fi. | —; diagnostic candidate, no write |
| `2/0x100F` | R/W | **Language**, 1 byte getter (`0x4016a3d4`); **no write branch**. Locale dictionary not established. | —; no language select over this UUID |
| `2/0x1018` | R/W | **Occupancy** configuration flag, 1 byte; `0x400eedc0` accepts and persists 0/1. This is not occupancy telemetry or proof of a sensor on a PLX050E. | —; confirm hardware applicability before exposing |
| `2/0x1019` | R/W | Room temperature offset / SpConfig, 1 byte (`0x400f43e8`, `0x400eeddc`). | Read/write bounded offset |
| `2/0x700F` | R/Wn | Disconnect request, 1-byte read buffer. Write dispatch `0x400f238e` calls GAP disconnect (`0x400f6aec`). | —; HA disconnects via the normal client/proxy lifecycle |

### Group 3 — identity, version and installer data

| Address | GATT | Read / write behavior | HA |
|---|---|---|---|
| `3/0x000A` | R/W | PowerLoading, 8-byte reply despite a 1-byte declaration size. Gated installer setter `0x400eee0c`; `0x400f4404` reads the block. First LE16 is rated watts on tested units. | Read first word; never write ratings |
| `3/0x1022` | R/W | **Backlight config**, 4-byte getter (`0x4016a3f8`); gated setter `0x400eee8c` consumes one of three values. Mode names and front-panel effects not established. | —; keep gated writes out |
| `3/0x1050` | R | **Function control**, 3 bytes (`0x4016a408`); not the ConfigR `0x1037` field. Shared code has a setter, but this profile does not advertise or permit write. Flag dictionary not established. | —; read-only diagnostic candidate, not an installer control |
| `3/0x2001` | R/W | Software version selector, 3 bytes. UI selector 1; selector 2 reads separately stored version bytes (`0x40169ea8`, `0x4016a42c`); selector 0 has no useful version. Older captures returned `02 ff ff`, not a usable RF version. | Select 1 |
| `3/0x2002` | R | Appliance ID, 6 bytes as stored, byte-reversed for cloud lookup. Shared provisioning branch is not an allowed write in this profile. | Read only for firmware lookup |
| `3/0x2003` | R/W | **Hardware version**, `[selector, major, minor]`-shaped 3-byte reply (`0x4016a474`). Getter indexes 0–2; `0x400eef80` is a selector in the ordinary path and a gated setter elsewhere. Version-component meanings are not established. | —; plain read first; do not expose raw write |
| `3/0x2004` | R | Brand, 20 bytes (padded ASCII, `<Dimplex>` on captured units). Shared provisioning branch not allowed in this profile. | —; manufacturer already known |
| `3/0x2005` | R | Model / heater type, 32 bytes (padded ASCII). Shared provisioning branch not allowed in this profile. | Read model |
| `3/0x000B` | R | **Offset table 7–19**, 13 bytes from `0x400f4474`. Firmware log and contiguous config storage identify the range; scale and physical calibration meaning not established. Shared installer setter not allowed in this profile. | —; calibration boundary |
| `3/0x000C` | R | **Offset table 20–32**, 13 bytes from `0x400f4490`; setter log disambiguates a misleading read log. Shared installer setter not allowed in this profile. | —; calibration boundary |
| `3/0x2006` | R | BLE passkey material. Shared provisioning branch not allowed in this profile. | —; security, no probe |
| `3/0x2007` | R | Encryption key material. Shared provisioning branch not allowed in this profile. | —; security, no probe |
| `3/0x2008` | R | Authentication key material. Shared provisioning branch not allowed in this profile. | —; security, no probe |
| `3/0x2009` | R | 1 byte; firmware calls it the **master EMS** field (`0x4016a4c4` plus write log). Live value historically `05`; correspondence to the actual RF revision is not proved by that label. Shared provisioning branch not allowed in this profile. | Read and display as EMS, not RF firmware |
| `3/0x200A` | R | EP product ID, 6 ASCII bytes, `EP4213`. | Read; firmware eligibility check |
| `3/0x200B` | R | **Software checksum**, 2-byte LE16 read (`0x4016a4d8`); algorithm/source not established by that read. | —; optional build diagnostic |
| `3/0x200C` | R | **Build date**, 6-byte constant read despite a 5-byte declaration size (`0x4016a4f4`: `14 18 03 01 0b 0a`). Consistent with a 2024-03-01 11:10 build field, not evidence of release date or timezone. | —; optional build diagnostic |
| `3/0x200D` | R | **Software modification**, 8 ASCII bytes, `PGLHS600` (`0x4016a51c`). Not a per-unit serial number. | —; optional build diagnostic |
| `3/0x1029` | R | **Backlight level**, 3 stored bytes (`0x4016a54c`). Shared setter not allowed in this profile. Not a modern light-control endpoint. | —; optional read-only diagnostic |
| `3/0x200F` | R | Master PIN code / lock material. Shared provisioning branch not allowed in this profile. | —; security, no probe |

### OTA, standard GATT, and advertising

| Address | GATT | Read / write behavior | HA |
|---|---|---|---|
| `OTA/C51D` (`00060001-f8ce-11e4-abf4-0002a5d5c51d`) | R/W/Wn/N/I | 506-byte idle buffer read; command writes and application status notifications/indications. The CCCD `0x2902` selects the reply delivery mode (`0x400f4d20` → `0x400f32c8` → `0x400f328c`). | Write with response and subscribe during update only |
| `1800/2A00` | R | GAP device name. | Discovered by the BLE stack; no direct read in integration |
| `1800/2A01` | R | GAP appearance (`0000` observed). | Stack only |
| `1800/2AA6` | R | GAP Central Address Resolution flag (`01` observed). | Stack only |
| `1801/2A05` | I | GATT Service Changed indication; has its own CCCD. | Stack only; not a heater status event |

The five vendor tables have no other notification or indication characteristic. The only application call site of `esp_ble_gatts_send_indicate` (`0x400f6c74`) is the OTA reply wrapper (`0x400f328c`). ConfigR-style status fields therefore need polling, not subscriptions. Advertising, BLE pairing, connection updates and service discovery are link operations, not extra application characteristics. The primary evidence for them is [the earlier GAP/GATTS trace](heater-firmware-ble-analysis.md#2-bluetooth-application-structure); the heater requests BLE security after the central connects. Dimplex account sign-in, offer lookup and ZIP download are client-to-cloud operations, not network interfaces on the heater.

Device OTA command dispatch is `0x400f33c0`. `0x38` opens a transfer and returns status; `0x39` writes a row and returns status; `0x35` checks the accumulated CRC and returns status; `0x3B` aborts/cleans up an active transfer and has no application reply. The `0x37` staging branch is present and acknowledges staged data, but does not write flash or update the CRC by itself; not a substitute for the PLXE row command. ATT write acknowledgements are separate from these application replies. On a matching CRC, the device sends success **before** finalization/restart; `0x400f38a4` calls the ESP-IDF boot-partition selection API and then ends the OTA session. The client's post-boot version read remains essential. [Firmware update](../firmware-update.md) describes the HA sequence.

## Read values and write payloads

Read examples marked **capture** are from the [archived PLX050E reads](capability-matrix.md#complete-live-am6532-gatt-inventory), the local AM2086 schedule capture, or the linked OTA capture. They are samples, not defaults or a list of all values. **Firmware** describes code reached through the capture-matched 5.0 profile. **Live write** means prior hardware write and readback or a documented successful transaction, not merely an ATT acknowledgement. No new hardware trial was run for this appendix.

All literal octets are hexadecimal and in wire order. Bracketed field names describe variable bytes. `LE16` is a two-byte little-endian integer. **Not established** is not a suggested test value. Unit identifiers and security material are withheld. Factory, provisioning, and safety-related maintenance payloads are not included.

The 5.0 dispatcher can report ATT success independently of the setter's state checks. The fixed lengths passed onward by the dispatcher are not proof that every matching-length input takes effect, or that shorter input is supported.

| Payload address | Read bytes or format | Write bytes and evidence |
|---|---|---|
| `0/0x0006` | Capture: `14 1a 0b 14 09 03 01`. Firmware `0x400f3eec`: `[century, year within century, month, day, hour, minute, DST]`. | Same layout. `0x400ed874` checks year 2000–2200, calendar date (including leap day), hour 0–23, minute 0–59 and DST `00`/`01`. [Live clock sync](../protocol.md#clock). |
| `0/0x1001` | Capture: `03 00 00 00 00 00` (Eco). Firmware `0x4016a164`: `[mode, programme, internal status, Boost band, 00, 00]`. | `[mode, programme, 00, 00, 00, 00]`: `02 00` Manual, `03 00` Eco, `04 00` Frost, `01 01` Out All Day, `01 02` Home All Day, `01 03` User Timer (prefixes of the six-byte payloads). [Live mode writes](../protocol.md#heating-mode-and-presets); `0x400eda10` does not use this as a Boost or Standby command. |
| `0/0x1002` | Capture, User Timer Monday: `00 03 00 06 1e 09 1e 15 00 0b 00 0d 00 15 00 0f 00 11 00 15 00 12 00 16 00 15 00 00 00 00 00`. | Select `[00, programme 01–03, day 00–06]`; save `[01, programme, day]` + four `[start hour, start minute, end hour, end minute, whole °C, tenths]` slots + four zero pad bytes in the verified client layout. [Live whole-degree save](../protocol.md#timer-programmes); fractional save not hardware-verified. |
| `0/0x1003` | Capture: `10 00`. Firmware uses the same getter as `0/0x1023`. | Same setter and payload as `0/0x1023` (`0x400ed948`); alias write/readback observed before UI 5.0. |
| `0/0x1005` | Capture: `00`. | `00` Celsius or `01` Fahrenheit. Setter `0x400ed9f8` applies only those two values; live display change verified. |
| `0/0x1006` | Capture: `07 00 1e 00`. Firmware: `[min whole °C, min tenths, max whole °C, max tenths]`. | No effective write: the 5.0 branch only logs. Earlier writes were acknowledged without changing bounds. |
| `0/0x1007` | Capture: `01 00 00 00 00 00 00 00 00`. Firmware read is enabled flag plus eight zeros. | Ordinary flag `00` off, `01` on (`0x400edb10`). HA sends one byte; [live switch writes](../protocol.md#characteristic-reference). Other maintenance behavior is out of scope. |
| `0/0x1008` | Capture: `01`. | `00` off, `01` on. Firmware `0x400edb70` persists only those values; live switch writes verified. |
| `0/0x100D` | Capture: `00`. Firmware can also return `01` for Advance and `02`–`05` for a Boost band. | `00` off or `01` on, subject to timer and state checks in `0x400edb8c`; live tested. The other status codes are not write equivalents. |
| `0/0x1011` | Capture: `00`. Read is one fault-code byte. | No write branch despite the property bit. |
| `0/0x1012` | Firmware: 10-byte slot 1 record; no successful raw example established. | Split-slot format below; not hardware-verified. |
| `0/0x1013` | Firmware: 10-byte slot 2 record; no successful raw example established. | Same format, slot 2; not hardware-verified. |
| `0/0x1014` | Firmware: 10-byte slot 3 record; no successful raw example established. | Same format, slot 3; not hardware-verified. |
| `0/0x1015` | Firmware: 10-byte slot 4 record; no successful raw example established. | Same format, slot 4; not hardware-verified. |
| `0/0x1016` | Capture: `00 08` (off, 8 °C). | `[00 or 01, whole °C]`. `0x400ee620` clamps to its current bounds. Live tested range 8–19 °C for the units in [Setback](../protocol.md#setback). |
| `0/0x1017` | Capture: `01 7c` (240-minute ceiling in the firmware mapping). | `01 67`, `01 6a`, `01 70`, `01 76`, `01 7c` set the bands for 30, 60, 120, 180, 240 minutes respectively in `0x400ee678`; leading byte must be `01`. Static only; not a Boost start command. |
| `0/0x1023` | Capture: `10 00`. Firmware: `[whole °C, tenths]`; `00 00` can mean no active target. | `0x400ed948` decodes whole plus tenths with state-dependent application; `[whole °C, 00]` live verified, fractional writes not hardware-verified. |
| `0/0x1027` | Capture: `00 00`. Active read is remaining minutes as LE16. | LE16 minutes, for example `1e 00` for 30 minutes or `00 00` to end. For the tested 1–240-minute interval, `0x400ee6d4` checks the resulting band against `0/0x1017` and applies a state guard. [Live Boost sequence](../protocol.md#boost). |
| `0/0x1028` | Capture: `15 00` (21 °C). | `[whole °C, 00]`; `0x400ee790` uses the first byte and clamps the stored setting. Live example `17 00` (23 °C). |
| `0/0x102A` | Capture: `00 1a 0b 11 30 06 07`. | `[01, year minus 2000, month, day, minute, hour, whole °C]` for activation. `0x400ee7f4` checks calendar fields and future date and clamps temperature; `00` is state-dependent, not a universal cancel. [Live Away operation](../protocol.md#away). |
| `1/0x0001` | Capture: `02 9e ff 96`. Firmware getter copies four stored bytes; field meanings not established. | Gated helper `0x40169e7c` copies four bytes; no verified ordinary write contract or general colour mapping. |
| `1/0x0002` | Capture: `01 00 00` and `02 00 00`. Firmware: `[selector, active bit, shared output percentage]` for selectors 1 and 2. | Normal selector writes `01 00 00` and `02 00 00` read back; not output commands. Factory override payloads omitted. |
| `1/0x0007` | Capture: `01`; isolated Enter and Back samples were `03` and `06`. Firmware returns codes 0–6. | No write branch despite the property bit. |
| `1/0x0008` | Capture: `01 11 06` (room 17.6 °C), `02 17 03` (LCD 23.3 °C), `03 00 00` (not a third temperature). | `01 00 00` and `02 00 00` select room and LCD respectively; live selector transactions verified. |
| `1/0x300E` | Capture: `00` at rest. | `01` triggers OTA in `0x400eeaec`; `00` is sent by HA for cleanup but has no clearing effect in that function. |
| `1/0x1010` | Capture: `47`; factory EOL-test data, value meaning not established. | Factory handler only; payload omitted. |
| `1/0x1020` | Capture: `00`; test-mode byte. | Factory handler only; payload omitted. |
| `2/0x0005` | Capture: `00 00 00`. | `00 00 00` off or `01 00 00` on; live tested. `0x400eed58` applies the first byte and clears the last two. |
| `2/0x100A` | Capture: `01`. Firmware getter returns the saved byte. | `[value]` unsigned byte, stored by `0x400eed7c` and multiplied by 60,000 for the display timer. **Do not use zero for darkness:** `0x400d8304` skips a countdown that is already zero; the transition to zero from a positive value calls the backlight-off routine `0x400d780c`. Usable range is not live verified. |
| `2/0x100B` | Capture: `05`. Getter `0x4016a3ac` reads state byte `+0x33d`; `0x400d8174` uses that byte × 60,000 to load the separate LCD countdown. Its progress is state-dependent; the capture does not establish wall-clock time to blank. | No write branch despite the property bit. |
| `2/0x100C` | Capture: `01` (RF communications flag). | `00` or `01` are stored by `0x400eeda4`. Static only here; changing this may affect a hub link, and HA does not write it. |
| `2/0x100F` | Capture: `00`; language code mapping not established. | No write branch despite the property bit. |
| `2/0x1018` | Capture: `00` (occupancy configuration). | `00` or `01` are stored by `0x400eedc0`; static only. No occupancy sensor or behavioral change was established. |
| `2/0x1019` | Capture: `00`. Firmware reads the signed offset in tenths of °C. | `0x400eeddc` accepts signed bytes −30 through +30 inclusive (−3.0 to +3.0 °C; endpoint payloads `e2` and `1e`). [Live offset writes](../protocol.md#characteristic-reference). |
| `2/0x700F` | Capture: `00`, one-byte read buffer. | `01` in the capture-matched write-without-response handler requests a disconnect (`0x400f238e`); static only, not needed by HA. |
| `3/0x000A` | Capture: `f4 01 98 08 00 00 00 00`; first LE16 word is rated watts on the tested unit. | Gated installer handler; rating changes are not HA writes. |
| `3/0x1022` | Capture: `00 00 00 00` (backlight config). | Gated `0x400eee8c` accepts a leading byte `00`–`02`. Meanings not established; no ordinary runtime write contract. |
| `3/0x1050` | Capture: `f3 10 00`; function-control bit meanings not established. | Read-only in this profile. |
| `3/0x2001` | Capture: `00 00 00`, `01 01 07`, `02 ff ff`. Live post-upgrade UI read: `01 05 00`. | `01 00 00` selects UI; `02 00 00` selects the separately stored version (placeholder in the capture); `00 00 00` yields no useful version. Not revision writes. |
| `3/0x2002` | Six bytes; per-unit appliance identifier withheld. | Read-only in this profile. |
| `3/0x2003` | Capture: `00 03 2d`. Firmware reads `[selector, version byte, version byte]`. | `0x400eef80` ordinary branch uses the first byte to select stored pairs 0/1; no verified live selector write or ordinary hardware-version edit. Shared provisioning payload omitted. |
| `3/0x2004` | Capture: ASCII `<Dimplex>` padded with zeros to 20 bytes. | Read-only in this profile. |
| `3/0x2005` | Capture: ASCII `PLX050E;C;` padded with zeros to 32 bytes. | Read-only in this profile. |
| `3/0x000B` | Capture: `fa fa fa f8 f7 f8 f7 f7 f3 f7 f8 fa f7`; calibration scale not established. | Read-only in this profile. |
| `3/0x000C` | Capture: `f8 f7 f6 ee f7 f6 f4 f6 f5 f4 f6 f4 f5`; calibration scale not established. | Read-only in this profile. |
| `3/0x2006` | Five bytes; security material withheld. | Read-only in this profile. |
| `3/0x2007` | Sixteen bytes; security material withheld. | Read-only in this profile. |
| `3/0x2008` | Sixteen bytes; security material withheld. | Read-only in this profile. |
| `3/0x2009` | Capture: `05`; master EMS byte, not proven to be an RF firmware version. | Read-only in this profile. |
| `3/0x200A` | Capture: `45 50 34 32 31 33` (`EP4213`). | Read-only in this profile. |
| `3/0x200B` | Capture: `7f 9d`; checksum encoded as LE16. | Read-only in this profile. |
| `3/0x200C` | Capture: `14 16 05 0d 0e 00`; 5.0 firmware getter returns constant `14 18 03 01 0b 0a`. | Read-only in this profile. |
| `3/0x200D` | Capture and 5.0 getter: `50 47 4c 48 53 36 30 30` (`PGLHS600`). | Read-only in this profile. |
| `3/0x1029` | Capture: `9e ff 96`; three stored backlight bytes. | Read-only in this profile. |
| `3/0x200F` | Five-byte lock-related record; raw value withheld. | Read-only in this profile. |
| `OTA/C51D` | Capture: 506 zero bytes at idle; EnterOTA status notification `01 00 e8 17`. | Normal commands: `38` with the 13-byte Enter payload below, `39` with image bytes (HA uses at most 236 per row), `35` with the image CRC as LE16, and `3b` with no payload. `37` stages data and is not a replacement for `39`. |
| `OTA/C51D/2902` | Two-byte CCCD; no raw read example established. | `01 00` selects notifications and `02 00` indications in the 5.0 application callback. These are configuration values, not OTA command frames. |
| `1800/2A00` | Capture: device name as ASCII `AM6532<Dimplex>`; per-unit. | No advertised write. |
| `1800/2A01` | Capture: `00 00` (appearance). | No advertised write. |
| `1800/2AA6` | Capture: `01` (Central Address Resolution flag). | No advertised write. |
| `1801/2A05` | Indicate-only in the capture; no indication payload captured. | No advertised write to the characteristic value. |
| `1801/2A05/2902` | Standard Service Changed CCCD; no raw read example established. | Stack-owned; standard `02 00` enables indications. Not a traced EP4213 application write. |

**Split schedule records (`0/0x1012`–`0/0x1015`).** Firmware layout: `[select/save, programme, day, start hour, start minute, end hour, end minute, whole °C, tenths, unused]`. The header uses the same codes as the whole-day record. Byte 9 is not consumed by `0x400edbfc` or populated by the slot getter. The characteristic, not the payload, selects the slot. For a save, hours must be 0–23, minutes 0–59, and start must not follow end. The setter checks against **all** earlier and later slots for overlap, including unused slots, and clamps temperature to the configured per-unit range. Static slot-1 example: `01 03 00 07 00 08 1e 15 00 00` requires all later slots to start at or after 08:30. This is not a captured transaction; split short-selector support and fractional writes are not established on hardware.

**Whole-day schedule example.** The archived Monday write changed the first slot from 21 to 22 °C and was read back and restored. Using the verified save flag, the corresponding write is `01 03 00 06 1e 09 1e 16 00 0b 00 0d 00 15 00 0f 00 11 00 15 00 12 00 16 00 15 00 00 00 00 00`; choose the record for the intended day before writing, and verify by selecting and reading it again.

**OTA frame bytes.** The command envelope is `[01, command, payload length LE16, payload, checksum, 17]`; the checksum makes the sum of the frame bytes zero modulo 256. The normal Enter payload for EP4213 is `34 32 31 33 00 00 ff 00 00` followed by the image size as LE32. For the archived 906,848-byte image the full Enter frame was `01 38 0d 00 34 32 31 33 00 00 ff 00 00 60 d6 0d 00 97 17`. A reply is `[01, status, checksum, 17]`. The normal row, image CRC, and Exit payloads and transfer state are described in [Firmware update](../firmware-update.md#frame-format).

## Other communications in the UI image

| Path | Static evidence | HA coverage decision |
|---|---|---|
| Internal RF UART | Init `0x400f2ac4`; version exchange `0x400e7930`. RX `0x400e7774` assembles an idle-gap-delimited frame; `0x400e877c` parses a normal binary path of LE16 identifier, length byte, and payload records plus a modulo-256 checksum. Zero-length records request data; nonzero ones deliver data to the UI. Reply `0x400e77bc` reaches the UART TX driver. | Internal module link, not a second HA API. The peer's firmware and external RF framing are not in this image. |
| RTC I²C | `0x400f099c`, `0x400f09c0`, `0x400f2d90`: PCF8523 clock initialization and reads. | Clock already mapped via GATT |
| Front-panel I²C | `0x400f3960`, `0x400f39e4`, `0x400f3a00`, `0x400f3aa8`: configure and read touch/input controller. | Local to the heater |
| Display SPI / sensor ADC | `0x400f2fa0`, `0x400f305c`: display transfers; `0x400f2efc`: room-sensor ADC setup. | Local to the heater |
| BLE client or Wi-Fi/IP | GATTS/GAP registration is reached from `0x400f4814`; linked Bluedroid GATT client code and SDK Wi-Fi error names do not establish application use. The inspected initialization and callbacks do not establish a heater-initiated BLE client workflow or a Wi-Fi/IP interface. | No second HA-facing control API evidenced in this image |

In the normal UART binary receive parser at `0x400e877c`, a zero-length record requests a reply from the UI; a nonempty record supplies state or a change to the UI. Call sites below are evidence for internal tags, not instructions to transmit them. A shared GATT handler establishes shared state, not the same wire format.

| UART record IDs | Direction / evidence |
|---|---|
| `0x00DB`, `0x00F4` | Both directions; request reply builder `0x400f0598` and incoming call `0x400e8f62` share the current target used by both GATT setpoint aliases (`0x400ed948`). |
| `0x00E4–0x00E7`, `0x010F–0x0116` | Both directions; schedule reply builder `0x400f01f8` and incoming calls `0x400e91ca`, `0x400e92ed` use the schedule state also accessed by `0/0x1002` (`0x400ee3b8`). |
| `0x00EC` | Both directions; reply builder `0x400efd50`, incoming call `0x400e9446` reaches the same display-unit setter as `0/0x1005` (`0x400ed9f8`). |
| `0x011B` | Both directions; reply builder `0x400f0438` uses the UI offset state also set by `2/0x1019` (`0x400eeddc`, UI context `+0x3c`). |
| `0x00CC`, `0x00CE`, `0x00E8`, `0x00EB`, `0x00FF`, `0x0100–0x0102`, `0x0105`, `0x010E`, `0x0117` | Read-reply and nonempty receive branches in `0x400e877c` and `0x400e8e54`. Other GATT equivalence not established. `0x00CC` and `0x00E8` share the `0x00E8` reply builder (`0x400efcb8`). |
| `0x00F6`, `0x00F8`, `0x00FB`, `0x00FC`, `0x0106`, `0x0107`, `0x0109`, `0x0119`, `0x011C` | Read-request paths observed in `0x400e877c`; corresponding nonempty dispatch not established. `0x00F6` is temperature-derived (`0x400efd9c`), not proven identical to the GATT room reading. |

This is the ordinary tag dispatch, not a companion protocol specification. The alternate receive branch `0x400e8de8` interprets a fixed layout rather than these IDs; board-control, service and credential records are not HA capabilities.

## Integration priorities

AM2086's on-demand HA capture returned target `12 00` (18.0 °C), bounds `07 00 1e 00` (7.0–30.0 °C), Max Boost `01 7c` (240 min, matching the front panel), backlight config `00 00 00 00`, and read-only backlight level `9d ff 96`. The 31-byte Thursday User Timer response started with `00 03 03` and contained four active whole-degree slots.

1. **Fractional targets and timer temperatures.** HA decodes `15 05` as 21.5 °C and preserves tenths in new backups. The deployed integration rejected 18.5 °C for AM2086 before a BLE setpoint write; readback remained `12 00`. This does not test fractional acceptance on the heater. The [PLXE Series C manual, Issue 7](https://www.dimplex.co.uk/sites/g/files/emiian551/files/2024-03/PLXE%20-%20Series%20C%20Long%20Manual%20-%20Issue%207.pdf) documents front-panel target adjustment and timer editing (pp. 13–16), but not the increment. Keep writes whole-degree until bounded save, readback and restored-original tests pass.
2. **Max Boost Duration.** The same manual documents **Settings → Boost Settings → Max. Boost Duration**, with 30, 60, 120, 180 and 240 minutes (pp. 22–23). AM2086 started the configured 60-minute Boost at its stored 21 °C Boost target. Cancelling by selecting Eco restored 18 °C; follow-up capture still reported `01 7c` for Max Boost. All five reachable heaters reported 240 minutes, which is also the integration's upper bound. That verifies normal start/cancel below the stored limit, not hardware behavior above it. Use a heater with a lower existing ceiling to test rejection without changing the saved limit.
3. **Backlight timeout.** The manual documents display sleep (p. 13), but not a user-adjustable timeout. Live AM2086 returned `01` on `2/0x100A`, consistent with the observed 60-second backlight timeout, and `05` on the separate `2/0x100B` LCD countdown. Actual time to LCD blank remains unmeasured.
4. **Occupancy and diagnostics.** The manual lists fault 54, “Occupancy sensor not detected” (p. 26). This is not a sensor specification for PLX050E. Do not write `2/0x1018` or add an occupancy entity without independent evidence of applicable hardware. Build date, code and checksum are read-only metadata; correlate them with a known UI build before using them diagnostically.
5. **Leave equivalent or internal endpoints alone.** No second setpoint entity, per-press event, alternate OTA row command, generic raw write, or access to lock, credential, factory, actuator override, rating or calibration operations. ConfigR parameters absent from both firmware profiles (e.g. `0/0x0106`, `2/0x1030`, `2/0x1033`, `3/0x1037`, `3/0x2012`) remain other-product evidence. The front-panel manual documents features such as Product Lock and Factory Reset, but that does not make them GATT controls on the audited profile.

On AM2086, a BLE write of the existing 18 °C target lit the display green for about 30 seconds, then white for about 30 seconds. The BLE dispatcher (`0x400f1dc0`) runs the display update (`0x400d8174`) after processing the command, independently of whether the stored target changed. In mode `0`, `0x400d7978` renders 17–19 °C as green and loads the 30,000-count palette timer.

The timer tick routine `0x400d8304` handles three independent countdowns. The palette branch at state offset `+0x38` decrements a nonzero value and calls the fixed-color renderer `0x400d7740` when it reaches zero. The brightness branch at `+0x3c` only decrements while heater context byte `+0x3ed` is zero, and calls `0x400d780c` when a positive value reaches zero. The LCD branch at `+0x40` only decrements when that same context byte is zero, context byte `+0x41c` is `01`, and display state `+0x58` is not `0x26`. It calls `0x400d7954` when a positive value reaches zero. A failed gate leaves its countdown unchanged on that tick.

The display renderer's ordinary RGB paths (`0x400d7740`, `0x400d7978`) force all three channels to zero when the backlight mode is `2`. Its `3/0x1022` setter (`0x400eee8c`) is gated. Static evidence of dark rendering does not establish a supported write path or that all circumstances stay dark. Leave the mode unchanged until it can be verified through a supported control.

Remaining proof boundary: a UI application image cannot certify every firmware release, product variant, companion-module protocol, or hardware state. Validate candidate user features with the [repository's evidence rules](../development.md#evidence-rule-for-new-heater-features) before adding them to the integration.
