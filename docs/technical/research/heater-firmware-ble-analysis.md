# Heater firmware 5.0: Bluetooth behaviour (reverse engineered)

Static analysis of the Dimplex PLXE panel heater firmware 5.0 app image, plus a
bench reproduction of the stall seen in production. Audience: maintainers of
this integration and, later, an upstream ESPHome issue.

Evidence labels: **VERIFIED** = read from the image or observed on the bench or
in logs; **OPEN QUESTION** = not proven. Addresses are ESP32 virtual addresses
in the app image. No key, PIN or token is reproduced here.

## 1. Image

| Item | Value |
|---|---|
| Release | `EP4213_IUI_5_0_PRD_240514.zip` from the Dimplex cloud |
| Contents | `EP4213_IUI_5_0_PRD_240514.bin` (906,848 bytes), `release_config.json` |
| release_config.json | module `UI`, desc `PLXE_EU_ESP32`, version `5.0`, verification `0xB8AB` |
| Image format | ESP32 app image, magic `0xE9`, 6 segments, entry `0x4008119C`, chip ESP32 (classic) |
| App descriptor | project `GD_PLXE_Graphic`, version string `EP4213_IUI_4_0_PRD_240327` (embedded string not updated for 5.0), ESP-IDF `v4.4.4-dirty` |
| Bluetooth host | Bluedroid (~200 Bluedroid strings, 2 NimBLE strings) |
| Controller | compile version `8020d24`, PHY `4670/719f9f6` |

- The image is not encrypted and there is no secure boot (strings are readable).
- Partitions in use: NVS (settings, bonds) and OTA (app rollback present). No
  SPIFFS or custom file-system strings.
- Hardware it initialises: PCF8523 RTC over I2C, LCD, SPI, a UART labelled "RF"
  at 9600 baud (link to the power/RF board), room temperature sensor.

## 2. Bluetooth application structure

The Bluetooth code follows Espressif's `gatt_server_service_table` and
`gatt_security_server` examples.

| Function | Address |
|---|---|
| GATTS event handler | `0x400F4D20` |
| GAP event handler | `0x400F527C` |
| "BLE Disconnect" helper (clears a connected flag, may update UI, logs) | `0x400F0AE4` |
| BLE enable (builds advertised name `AM%d%d%d%d`, calls `ble_init` `0x400F4A68` -> `ble_reinit` `0x400F4814`, then BLE Security `0x400F4BE8`) | `0x400F0BB0` |
| `ble_deinit` | `0x400F4ABC` |
| `esp_ble_gap_disconnect` (only caller: the "write ble disconnect request" handler, call at `0x400F23AB`) | `0x400F6AEC` |

### 2.1 Advertising

Advertising starts in exactly two places:

1. At boot, after both advertising data and scan-response data are set (GAP
   handler flags, as in the Espressif example).
2. In `ESP_GATTS_DISCONNECT_EVT` (`0x400F5168`): logs
   `ESP_GATTS_DISCONNECT_EVT, disconnect reason 0x%x`, calls `0x400F0AE4`, then
   calls `esp_ble_gap_start_advertising(&adv_params @0x3FFBEF98)`. The return
   value is ignored. `adv_params` is never modified.

`ESP_GAP_BLE_ADV_START_COMPLETE_EVT` with a failure status only logs
`advertising start failed, error status = %x` and returns. No retry, no timer
and no watchdog restarts advertising.

Consequence: if no disconnect event is delivered, or the single restart fails,
the heater stays silent until reboot.

### 2.2 Connection and security

- `ESP_GATTS_CONNECT_EVT`: logs, copies the remote BDA, calls
  `esp_ble_gap_update_conn_params`, and, if security is enabled, calls
  `esp_ble_set_encryption(remote_bda, ESP_BLE_SEC_ENCRYPT_MITM)`.
- Security parameters (`0x400F4BE8`, only if the security flag is set): static
  passkey (the PIN), auth req `0x0D` (SC + MITM + bond), IO capability 0
  (display only), max key size 16, only-accept-specified-auth 0, OOB 0, init
  key 3, response key 3.
- `esp_ble_gap_disconnect` is called only from the handler that logs
  `write ble disconnect request` (a central writing the disconnect
  characteristic, known as `0/0x1012`). The app code never disconnects a link
  by itself; the Bluetooth stack still can (for example on a supervision
  timeout).

### 2.3 Teardown and restart state machine

A BLE teardown/restart state machine exists in the time/RTC module (function
`0x400E9F80`):

- When a "deinit requested" flag is set and a check returns 0, it calls
  `ble_deinit` and sets a "BLE off" flag.
- While "BLE off" is set and three state bytes allow it, it re-enables BLE
  through `0x400F0BB0`.
- The request flag is set after a factory reset.
- Other `ble_deinit` callers: boot-time settings validation (`0x400E9DBE`) and
  two front-panel menu functions. None of these runs during normal polling.
- `ble_deinit` and `ble_reinit` take a shared semaphore with a 3 s timeout
  (`Deinit Wait Semaphore failed`, `BLE reinit Wait Semaphore failed`) and only
  log a failure of each Bluedroid/controller step.

## 3. Bench reproduction

The heater app boots on a bare ESP32 (all segments load, no crash or reboot in
20 s) but never advertises, and its console output stops after `cpu_start`.
Most likely it waits for heater hardware the board lacks, and the RF UART
reuses the console pins; both are inferences, not observed.

Substitute: Espressif's `gatt_server_service_table` example built with the same
ESP-IDF v4.4.4 (Apple container, `espressif/idf:v4.4.4`, arm64). Same
controller build `8020d24`; same "restart advertising only on disconnect"
logic. Run on a classic ESP32 with the serial log captured.

macOS CoreBluetooth cannot reproduce the failure: it cannot abort a connection
mid-setup (a cancel still connects in the background and holds the link ~10 s).

Method: the living-room ESPHome Bluetooth proxy, driven from the Mac with
`aioesphomeapi` (the same API Home Assistant uses).

Cycle 1, a connect aborted 35 ms after the request:

- Proxy side: connection state `connected=False, mtu=0, error=256` (cancelled).
- Bench side: `ESP_GATTS_CONNECT_EVT` from the proxy's address
  `14:c1:9f:22:4c:da` and a connection-parameter update (interval 32, latency 0,
  supervision timeout 400 = 4 s). No disconnect for 12+ minutes. The bench did
  not advertise.
- Meanwhile the proxy reported 3 of 3 connection slots free and nothing
  allocated.
- A disconnect request for the bench address timed out after 10 s.
- A new connect timed out after 15 s with `disconnect timed out: True`. This is
  the same error Home Assistant logged before every real heater stall.

Power-cycling the proxy ended it: the bench logged disconnect reason `0x08`
(supervision timeout), restarted advertising (`ESP_OK`) and was heard again.

**Conclusion (VERIFIED on the bench):** a connection cancelled mid-setup
through an ESPHome proxy can leave a live link in the proxy's controller that
ESPHome no longer tracks (a "leaked link"). A peripheral that restarts
advertising only on disconnect stays silent to every proxy for as long as that
link lives.

### 3.1 With the heater's security settings (bench v2–v5)

The bench was rebuilt with the heater's security parameters (section 2.2) and
`esp_ble_set_encryption(MITM)` on every connect. The proxy was driven as Home
Assistant drives it, including the PIN responder.

| Run | Setup | Leaked links | What the bench did |
|---|---|---|---|
| v2 | responder not armed | 1 | Pairing timed out after 30 s (`fail_reason 0x63`); the stack dropped the link (`0x16`) and advertising restarted after 33 s |
| v3 | responder armed with the PIN before every connect (as in production) | 1 | Pairing **succeeded** on the leaked link (`AUTH_CMPL success=1`); no timeout, no disconnect for 4+ minutes; proxy reported 3/3 slots free |
| v4 | target-only before connect, PIN only after our connect | 2 / 120 cycles | Unbonded: pairing timed out, link dropped, re-advertising after 33.3 s both times |
| v4b | as v4, but with real pairing (bonded) | 1 / 13 cycles | The leaked link was **re-encrypted with the bond** 0.4 s after connect, with no passkey; link stayed up |
| v5 | as v4b, plus proxy action `dimplex_force_disconnect` (`esp_ble_gap_disconnect`) after a leak | 4 / 300 cycles | Every leak dropped 0.3–0.5 s after the call (`ESP_OK`); advertising restarted; 148/153 normal pairings succeeded |

A power cycle of the proxy also ends a paired leaked link (`0x08`,
supervision timeout) and the bench advertises again.

**Conclusion (VERIFIED on the bench):** the production stall is a leaked link
that the proxy keeps encrypted. Bonded heaters re-encrypt it automatically, so
the heater's only escape (a pairing timeout) never fires. Withholding the PIN
helps only unbonded heaters. Dropping the link from the proxy with
`esp_ble_gap_disconnect` clears it at once.

The proxy's own log for a leak: `Pending open cancelled`, `Disconnected,
reason=0x100, freeing slot`, `hcif disc complete ... rsn 0x3e`: ESPHome frees
the slot as if the connection had failed, while its Bluetooth stack still holds
the link.

## 4. Production observations (2026-11-28/29, Home Assistant debug log)

- Each stall: a normal poll ending in a clean disconnect; the next poll's
  connect times out after 15 s (`Connecting timed out, waiting for disconnect
  ... disconnect timed out`); from then on no proxy hears the heater.
- About 1 in 400 connection attempts failed; only some ended like this.
- Four heaters, all on firmware 5.0, stalled within 14 hours on 29 Nov.
- On 3 Dec (4 days later) power-cycling the living-room proxy did not bring
  back its two silent heaters (AM1382, AM2086). The bench recovered on the same
  action.

## 5. Open questions

1. Why AM1382 and AM2086 did not recover when the living-room proxy was
   power-cycled on 3 Dec, although a proxy power cycle ends a paired leaked
   link on the bench. Either their leaked links had already ended and the real
   firmware failed its single advertising restart, or they stalled another
   way. Only a real heater can answer this.
2. Whether any of the heater's teardown/restart paths (section 2.3) runs during
   normal operation.

## 6. Implications

- The proxy package gets `dimplex_force_disconnect`; the integration calls it
  after every failed connect and whenever the pinned proxy does not hear the
  heater. A leaked link then costs one missed update, not days.
- Rebooting the heater's proxy is the step to try before power-cycling a
  heater.
- An ESPHome upstream report is warranted: a connect cancelled mid-setup frees
  the slot while the controller keeps the link, and the host re-encrypts it.
- The firmware's single, unchecked advertising restart (section 2.1) is a
  Dimplex issue. Nothing in this integration or in ESPHome can change it.
