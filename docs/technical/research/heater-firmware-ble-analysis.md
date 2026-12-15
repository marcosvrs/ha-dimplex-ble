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
  `write ble disconnect request` (a central writing `2/0x700F`, identified
  by the [later table-to-handle join](ep4213-communications.md#group-2--settings-and-link-control)).
  `0/0x1012` is a schedule slot, not the disconnect request. The app code never
  disconnects a link by itself; the Bluetooth stack still can (for example
  on a supervision timeout).

### 2.3 Teardown and restart state machine

A BLE teardown/restart state machine exists in the time/RTC module (function
`0x400E9F80`):

- When a "deinit requested" flag is set and a check returns 0, it calls
  `ble_deinit` and sets a "BLE off" flag.
- While "BLE off" is set and three state bytes allow it, it re-enables BLE
  through `0x400F0BB0`.
- The request flag is set after a factory reset.
- Other `ble_deinit` callers: boot-time settings validation (`0x400E9DBE`) and
  one front-panel menu function, `0x400D8540`, which also re-enables BLE
  (Ghidra, section 2.4; the earlier capstone count of two menu functions was
  its two call sites). None of these runs during normal polling.
- `ble_deinit` and `ble_reinit` take a shared semaphore with a 3 s timeout
  (`Deinit Wait Semaphore failed`, `BLE reinit Wait Semaphore failed`) and only
  log a failure of each Bluedroid/controller step.

### 2.4 Ghidra cross-check (2026-12-04)

Sections 2.1–2.3 came from a capstone disassembly, which misses calls made
through function pointers. The image was re-analysed with Ghidra 12.2
(Xtensa LE, the six segments wrapped in an ELF).

Method: for each function below, Ghidra's references (calls and data
references, which include literal-pool entries used for callbacks), plus a
search of the whole image for the function's address as a little-endian word,
to catch tables Ghidra did not mark. Then the reverse call tree of each
function, six levels deep.

Limit: an address computed at run time (a base plus an offset, or a value
built in a register) would not show up. None was seen near these functions,
but this method cannot rule one out. The **VERIFIED** labels below mean
"verified for direct calls and stored addresses".

- `0x400F66BC` is `esp_ble_gap_start_advertising`: it returns
  `ESP_ERR_INVALID_STATE` (`0x103`) unless Bluedroid is enabled, then posts the
  GAP "start advertising" request. Its only callers are the boot path in the
  GAP handler (`0x400F536E`) and the disconnect case in the GATTS handler
  (`0x400F517D`). No table or pointer holds its address. **VERIFIED**
- The GATTS disconnect case (event `0xF`) logs the reason, calls `0x400F0AE4`
  and restarts advertising, for every reason. **VERIFIED**
- `esp_ble_gap_disconnect` (`0x400F6AEC`) has one caller, the "write ble
  disconnect request" handler. **VERIFIED**
- Bluetooth teardown (`ble_deinit` through the wrapper `0x400F0AB0`) and
  re-enable (`0x400F0BB0`) are reached only from boot (`0x400E9C78`), the
  state machine of section 2.3 (`0x400E9F80`, called from the main loop) and
  one front-panel menu function (`0x400D8540`). **VERIFIED**
- The 10 ms system tick and the other timer callbacks stored by the Bluetooth
  module (`0x400F2920`, `0x400F292C`, `0x400F3354`) reach none of the
  functions above. **VERIFIED**

So, within that limit, nothing in the firmware restarts advertising except a
delivered disconnect event, and that restart is tried once.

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

**Conclusion (VERIFIED on the bench):** a leaked, still-encrypted link can
keep a heater silent. Bonded heaters can re-encrypt it automatically, so a
pairing timeout never fires. Withholding the PIN helps only unbonded heaters.
Dropping the leaked link from the proxy with `esp_ble_gap_disconnect` cleared
these bench cases. This does not identify the cause of every production stall.

The proxy's own log for a leak: `Pending open cancelled`, `Disconnected,
reason=0x100, freeing slot`, `hcif disc complete ... rsn 0x3e`: ESPHome frees
the slot as if the connection had failed, while its Bluetooth stack still holds
the link.

### 3.2 Real heater (AM5832, 2026-12-04)

The same method against a real heater: AM5832 (firmware 5.0, bonded) through a
classic ESP32 proxy next to it that serves no other heater. The test client
armed the responder with the real PIN, as Home Assistant does.

In this installation, a test client that subscribes to a proxy's raw
advertisements stops Home Assistant hearing heaters through that proxy (seen
again on 4 Dec; see also `ble-esphome-load-balancing-roaming-research.md`). Home Assistant then sees
"route not seen" for the heater and sends `dimplex_force_disconnect` every
minute. That can end a leak before the test does, so run 3 paused the
heater's config entry in Home Assistant.

| Run | Cancel timing | Cycles | Result |
|---|---|---|---|
| 1 | 20–800 ms after the request, 50 % of cycles | 80 | No cancel landed after the link formed: the heater takes 0.7–9 s to connect through the proxy. No leak. |
| 2 | 0.5–9 s, 75 % of cycles; Home Assistant still polling | 300 | 3 silences of 49–59 s. Each ended 2–7 s after one of Home Assistant's forced disconnects, while the 18 shorter silences ended at random times. This timing suggests, but does not prove, that the forced disconnects ended them. |
| 3 | as run 2; Home Assistant's entry paused | 393 | 2 leaks, each silent for the full 310 s hold. Leak 1: `dimplex_force_disconnect` restored advertising in 0.51 s. Leak 2: an over-the-air restart of the proxy restored it; Home Assistant connected and paired 9 s after the proxy came back. |

Both leaks in run 3 followed a cancel before the proxy reported the
connection (no PIN sent), as on the bench. After a connection, the heater
advertises again after about 3 s at the median and up to 31 s; silences of
that length ended without help (23 in run 3).

**Conclusion (VERIFIED on a real heater):** a connect cancelled mid-setup can
leave a bonded heater silent; both leaks lasted the full 310 s hold, and the
bench (section 3) held one for 12+ minutes. `dimplex_force_disconnect` ended
one leak and a proxy restart ended the other. That is one observed case each,
not a measured success rate.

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
   power-cycled on 3 Dec. A proxy restart ended a leaked link on the real
   heater once (section 3.2), which suggests they stalled another way, but
   does not prove it. One candidate: the firmware tries its advertising
   restart after a disconnect once and only logs a failure (section 2.4).
   That stays a hypothesis: confirming it needs the heater's own log, which
   is not reachable.

Answered on 2026-12-04: the teardown/restart paths of section 2.3 run only at
boot, after a factory reset and from one front-panel menu (section 2.4).

## 6. Implications

- The integration calls `dimplex_force_disconnect` after an unresolved open
  timeout on the same live proxy, and only if a slot is free and the proxy
  does not report a tracked connection to that heater. A missing advertisement
  or completed GATT error is not sufficient. The API request does not
  confirm Bluetooth link-down or resumed advertising.
- Compare the pinned proxy with other scanners and, if possible, with a phone
  beside the heater before resetting anything. A proxy reboot recovered one
  reproduced leaked link, but interrupts every heater using that proxy.
  A heater-only power cycle recovered other silent heaters. Neither result
  establishes the cause of an unrelated dropout.
- Never subscribe a second client to a production proxy's raw
  advertisements. In this installation it silenced the heaters on that proxy
  for Home Assistant; a proxy restart (4 Dec) or a Home Assistant restart
  (earlier) brought them back.
- An ESPHome upstream report is warranted: a connect cancelled mid-setup frees
  the slot while the controller keeps the link, and the host re-encrypts it.
- The firmware's single, unchecked advertising restart (section 2.1) is a
  Dimplex issue. Nothing in this integration or in ESPHome can change it.
