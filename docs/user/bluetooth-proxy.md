# Set up a Bluetooth proxy for Dimplex heaters

Home Assistant reaches each heater through an ESP32 running ESPHome as a Bluetooth proxy. This guide installs the proxy firmware with the Dimplex PIN responder, adds it to Home Assistant and explains how to choose a proxy for each heater.

## Install the proxy firmware

The proxy runs stock ESPHome plus a small package that answers the heater's PIN request on Home Assistant's behalf.

1. Copy [`firmware/example-bluetooth-proxy.yaml`](../../firmware/example-bluetooth-proxy.yaml) and [`firmware/dimplex_pin_responder.yaml`](../../firmware/dimplex_pin_responder.yaml) into the same folder of your ESPHome configuration.
2. Add `api_encryption_key`, `wifi_ssid` and `wifi_password` to your ESPHome secrets. The key protects the PIN that Home Assistant sends to the proxy, and the package makes firmware uploads require it too. For a proxy already in Home Assistant, copy its existing key into the YAML: a new key stops Home Assistant from connecting until you enter it there too.
3. Set `proxy_board` at the top of the example to your board. The comment lists the generic ESP32, ESP32-S3, ESP32-C3 and ESP32-C6 files; vendor boards are in [esphome/bluetooth-proxies](https://github.com/esphome/bluetooth-proxies/tree/da95a91b1c1d691736df5e676f1d2a3324f28bc4). For an Ethernet board, delete the `wifi:` block and the Wi-Fi secrets.
4. Install the firmware from the ESPHome dashboard.

Tested with heaters: ESP32-S3 (up to four heaters on one proxy) and ESP32 (one heater). The ESP32-C3 and ESP32-C6 files pass ESPHome's configuration check but are untested with heaters.

The proxy needs ESPHome 2026.11.0 or newer: older versions can lose the heater's pairing, and the package refuses to build with them. Include the package after the stock proxy package, as the example does: the Bluetooth settings it needs then take precedence.

The example also removes two stock proxy features. The fallback Wi-Fi access point has no password, so anyone nearby could join it while your Wi-Fi is down. The **Factory reset** button erases the proxy's Wi-Fi settings with one press in Home Assistant, which takes every heater on it offline. To remove them from a proxy you set up earlier, copy the `button:` block from the example into its YAML. On a Wi-Fi proxy, also copy the `ap: !remove` line; an Ethernet proxy has no `wifi:` block and no access point.

Update the package on proxies that already run an older copy. It adds the `dimplex_force_disconnect` action, which lets Home Assistant drop a connection the proxy lost track of. Without it, a heater whose connection the proxy leaked stays silent until the proxy reboots. Proxies without the action keep working, but Home Assistant can't clear such a connection.

## Add the proxy to Home Assistant

Home Assistant discovers the proxy through the ESPHome integration.

1. Open **Settings** > **Devices & services** and add the discovered ESPHome device, or add the ESPHome integration with the proxy's address.
2. Enter the API encryption key from your secrets.
3. Give the proxy a name that says where it is, such as **Living Room Bluetooth Proxy**. The heater setup dialog lists proxies by this name.

## Choose a proxy for each heater

The setup dialog lists every proxy that hears the heater and runs the PIN responder, and preselects the best one. Each proxy shows at most one tag:

| Tag | Meaning |
| --- | --- |
| **Recommended** | The first in the list. Proxies are ordered by: a free connection, then proxies that don't report their connections, then full ones; then a good signal; then the heater's current proxy; then fewer heaters and open connections; then the strongest signal. |
| **current** | The proxy the heater uses now. Keeping it needs no PIN. |
| **⚠ weak signal** | The proxy hears the heater below −85 dBm, where Bluetooth links tend to drop. Prefer a nearer proxy. |
| **⚠ full** | No free connection right now. Pairing may wait for one, or fail if other Bluetooth devices hold the connections. |

Proxies that hear the heater but can't be used are listed under **Not shown**: they lack the PIN responder or are offline.

A heater stays on the proxy you choose, even if another proxy is closer. To move it, select **Reconfigure** on the heater's entry. Type the PIN if the heater asks for it: a proxy already paired with the heater doesn't need it.

## Plan proxy capacity

Each proxy has 3 Bluetooth connection slots, shared with every other Bluetooth device it connects to. A heater uses a slot only while it updates or runs a command: 5 seconds per update at the median, 15 seconds at the 95th percentile (778 updates, 25 Nov 2026).

In a benchmark, an ESP32-S3 proxy refused a third connection that still had to discover the heater's services ([benchmark](../technical/research/proxy-capacity-benchmark.md#3-simultaneous-links)), so this integration opens at most 2 heater connections per proxy and further heaters wait their turn. There is no fixed number of heaters per proxy:

- **4 heaters on one ESP32-S3 proxy are tested.** They ran for days and through Home Assistant restarts. A rare update misses and the next one succeeds, and an update can wait up to about half a minute for a free connection. In 50 hours the proxy also crashed once and restarted by itself: each of its heaters missed one update ([measurements](../technical/research/proxy-capacity-benchmark.md#measured-4-heaters-on-one-esp32-s3-in-daily-use-79-dec-2026)).
- More than 4 is an estimate. In 4-minute benchmark runs one ESP32-S3 proxy polled 5 heaters with no failure, and about 9 heaters per ESP32-S3 proxy is a planning estimate that keeps a third of its capacity free. Longer use and restarts with more than 4 heaters are untested.
- Every heater must be heard well by its proxy: avoid proxies tagged **⚠ weak signal**.

## Keep other apps off the proxy

Don't let another app or script subscribe to a proxy's Bluetooth advertisements, for example a scanner tool. On the tested setup this stopped Home Assistant hearing the heaters on that proxy, and they showed as not responding until the proxy or Home Assistant restarted. Reading the proxy's logs is safe.

## Keep the PIN private

Home Assistant stores the PIN you type in its configuration storage so it can restore the pairing without you. A heater added on a proxy that was already paired with it stores no PIN; if that pairing is lost, Home Assistant asks for the PIN. The PIN never appears in this integration's logs or diagnostics, and the integration blanks it from the `aioesphomeapi.connection` debug log.

Don't call the `dimplex_pin_arm` proxy action from automations or scripts: Home Assistant records action data, including the PIN.
