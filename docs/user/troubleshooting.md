# Troubleshooting

Most problems are in the proxy or the Bluetooth connection, not the heater. Check the layers in order: Home Assistant, the proxy, the connection, then the heater. Re-entering the PIN or reconfiguring rarely helps.

## How pairing works

The heater's Bluetooth is always on; it has no pairing mode. Pairing starts when Home Assistant connects through the proxy, and only then does the heater show its PIN, for about 30 seconds. A paired heater reconnects without a PIN. No PIN on the display means the connection didn't reach the PIN request: check Home Assistant, the proxy and the proxy choice before the heater.

## The setup dialog finds no proxy

The heater must be heard by a proxy running the PIN responder.

1. Install the PIN responder on a proxy near the heater: see [Set up a Bluetooth proxy](bluetooth-proxy.md). Proxies without it are listed under **Not shown**.
2. Check that the proxy is online under **Settings** > **Devices & services** > **ESPHome**.
3. Close ConfigR or the Dimplex app: a connected heater stops advertising.
4. Move the proxy closer, wait a minute and submit again.

## No PIN appears

The connection didn't reach the PIN request. Check, in order:

- **Proxy offline**: the proxy is online under **ESPHome**
- **Proxy full**: choose another proxy, especially one not tagged **⚠ full** or **⚠ weak signal**
- **Another heater pairing**: wait until it finishes
- **PIN gone before you typed it**: choose **Show PIN again**
- **Wrong PIN**: type it again from the display; it's the same every time

## Heater stopped responding

This repair appears when Home Assistant hasn't reached the heater for 5 minutes while its proxy stayed online. It disappears as soon as the heater answers again. If other proxies still hear the heater, the repair says **out of reach of its proxy** instead: move the heater with **Reconfigure**, or the proxy nearer the heater.

When no proxy hears the heater, the heater may be switched off or out of range, or its Bluetooth stopped. On the tested heaters the most common cause was the proxy: it still held an old Bluetooth connection to the heater, and the heater accepts only one connection at a time. The heater then stops advertising, so no phone app finds it either.

1. Check that the heater is switched on.
2. Update the proxy to the latest [responder package](bluetooth-proxy.md#install-the-proxy-firmware): it lets Home Assistant drop such a connection by itself.
3. If the repair stays, restart the proxy: unplug it, wait 5 seconds and plug it in again.
4. If the heater still doesn't answer after 5 minutes, switch it off at its isolator switch, or at the circuit breaker or fuse, for at least 5 seconds, then on again. Home Assistant reconnects without a PIN.

A phone app connected to the heater blocks it the same way: close the app.

## A heater is unavailable

An unavailable heater isn't a PIN problem: Home Assistant keeps retrying. It asks for the PIN only when the heater asks for one that Home Assistant can't answer: the saved PIN was rejected, or the entry has none because the proxy was already paired with the heater.

1. If every heater on the same proxy is unavailable, check the proxy: is it online, and does it still report other Bluetooth devices?
2. If only this heater is unavailable, check its signal: **Reconfigure** lists the proxies that hear it. If its proxy is tagged **⚠ weak signal**, move the heater to a nearer proxy, or the proxy nearer the heater.
3. Close any phone app connected to the heater.
4. Scan near the heater with a phone Bluetooth app: it should list `AMxxxx` while Home Assistant isn't connected.
5. If no scanner hears the heater, restart its proxy, then power-cycle the heater if needed, as described above.

## A firmware update stopped

Home Assistant shows why the update stopped; the **Firmware** entity shows the version the heater reports. Check that the heater is switched on and its proxy is online, then select **Install** again. If Home Assistant says the heater still reports the old version after an update, wait a minute and check the **Firmware** entity before installing again.

## Collect information for a bug report

Include:

- the heater name (`AMxxxx`) and its proxy
- whether the proxy is online and other devices on it work
- whether a phone scan sees the heater
- whether the PIN appeared
- the first error in the log
- whether it recovered without reconfiguring

Enable debug logging for `custom_components.dimplex_ble`: every line names the event and the heater, never the PIN. Don't share PINs, API keys, tokens or ESPHome secrets.
