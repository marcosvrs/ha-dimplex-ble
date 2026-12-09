# Proxy capacity benchmark: how many heaters one proxy serves

Question: how many heaters can one ESPHome Bluetooth proxy serve at the 60 s poll, on an ESP32-S3 and on a classic ESP32, and what raises that number?

Short answer:

- One proxy runs one connect and pairing at a time. That step is the bottleneck, not the 3 connection slots.
- An ESP32-S3 sustained 9.5 polls per minute with today's poll and 13.8 with a faster poll (below). A classic ESP32 sustained 7.7 with today's poll.
- Keeping a third of that free, about 6 heaters per S3 proxy today and about 9 with the faster poll. These are planning estimates from 5 real heaters and short soaks without the startup reads; they are not measured with 6 or 9 heaters (section 6).
- Measured in daily use: one S3 served 4 heaters through restarts and a 50-hour soak with no refusal; 7 of about 10,800 polls missed and kept the last state, 2 of them in one proxy crash that the proxy recovered from ([section 6](#measured-4-heaters-on-one-esp32-s3-in-daily-use-79-dec-2026)).
- The biggest gains are a faster poll (set connection parameters, send independent reads together) and a shorter connect.

Evidence labels: **MEASURED** = run on real heaters on 2026-12-04/05, and in daily use on 2026-12-07/09; **FIRMWARE** = read in the heater firmware with Ghidra (method in [heater-firmware-ble-analysis.md](heater-firmware-ble-analysis.md)); **SOURCE** = read in the installed ESPHome 2026.11.2 or ESP-IDF configuration; **ESTIMATE** = derived, not measured.

## 1. Setup

- Proxies: the living-room ESP32-S3 (14:c1:9f:22:4c:d8) and the kitchen classic ESP32 (b0:a7:32:f3:47:34), both ESPHome 2026.11.2 with the Dimplex PIN responder, `max_connections: 4`, `connection_slots: 3`, Wi-Fi.
- Heaters: AM2086, AM1382, AM8224, AM6532, AM5832, all bonded to the proxy under test.
- Home Assistant's 5 heater entries were disabled during the runs, so its polls did not collide.
- A script on a Mac talked to the proxy's native API with `aioesphomeapi` 46.30.0, like Home Assistant does. One poll copied the integration's poll: connect, pair, 15 plain reads, 4 selector write-and-read pairs, disconnect.
- The proxy answers connection requests only to the API client that subscribes to advertisements. The script therefore took the subscription, and Home Assistant had to restart afterwards to get it back.
- The script holds one lock per proxy across connect and pairing, like the integration's `_security_lock`. Without it the runs failed (section 4).

## 2. Where a poll spends its time (S3, MEASURED)

Sequential cached polls, 20 polls over 5 heaters:

| Step | p50 | Range |
| --- | --- | --- |
| Connect | 2.9 s | 0.4-11.3 s |
| Pair (encrypt with the stored bond) | 0.5 s | 0.4-0.6 s |
| 23 GATT operations | 5.0 s | 4.3-5.6 s |
| Disconnect | 0.08 s | 0.03-0.23 s |
| Whole poll | 8.3 s | 5.3-16.8 s |

### Why GATT is slow

- The heater asks for a 12.5-37.5 ms connection interval, slave latency 4 and a 1 s supervision timeout as soon as a central connects (FIRMWARE, constant at 0x3ffbef5c, sent twice from the GATTS connect handler). With latency 4 it may skip 4 connection events, so one request can wait up to about 190 ms.
- The heater answers reads and writes from RAM inside the GATTS callback (FIRMWARE). There is no UART round trip per read.
- Network delay is small: ping from Home Assistant's host to the proxy averaged 20 ms during a connection (MEASURED).
- Measured per read, one at a time: 100-500 ms. 8 reads sent together: 0.15-0.39 s in total (MEASURED).
- The parameters the link actually ran at were not captured. That the heater's latency-4 request causes the slow reads is LIKELY: setting latency 0 after pairing made single reads a steady ~100 ms (MEASURED), but that does not prove what the baseline link used.

### What a faster poll gains (MEASURED, 12 polls per variant, 4 heaters)

| Variant | GATT p50 |
| --- | --- |
| Today: one operation at a time | 5.2 s |
| Set connection parameters after pairing (7.5-15 ms, latency 0, 4 s timeout) | 3.0 s |
| Send the 15 plain reads together, selector pairs in parallel per characteristic | 2.8 s |
| Both | 2.0 s |

`bleak-esphome` 4.0.0 offers `set_connection_params` on its client and takes no lock around reads or writes (SOURCE), so the integration can do both.

### Connect is the other large cost

The heater advertises every 1.28 s on all three channels (FIRMWARE, adv_int_min = adv_int_max = 0x0800). Cached connects in the soak runs took 0.2-18 s; one uncached connect in a burst took 24.8 s (MEASURED). With a 1.28 s advertising interval, a wait this long is LIKELY on the proxy side (scan scheduling, Wi-Fi coexistence), but this benchmark did not capture scan timing and did not isolate it.

## 3. Simultaneous links

| Links at once | S3 cached | S3 uncached | Classic uncached |
| --- | --- | --- | --- |
| 2 | 6/6 ok | 6/6 ok | not run |
| 3 | 9/9 ok | 3rd poll fails 3/3 (below) | 6/6 ok |
| 4-5 | 4th and 5th refused, no free slot | not run | not run |

- On the S3, 2 of the 3 failed 3rd polls failed at the controller: `LE Create Connection` returned `0x0D Rejected: Resources`, and ESPHome reported status 133 (MEASURED). This matches [esphome/esphome#22859](https://github.com/esphome/esphome/issues/22859) (RC-4). In the third, AM8224 connected and then its pairing timed out; that run had no pairing lock, so it may be the overlap failure of section 4 instead.
- Uncached links run service discovery at ESPHome's fast 7.5 ms interval; cached links use the medium 8.75-11.25 ms interval (SOURCE, `ble_client_state.h`). Two fast links leave the S3 controller no room to schedule a third. This mechanism is LIKELY, not proven.
- The classic ESP32 accepted 3 uncached links.

## 4. Pairing must stay serialized per proxy (MEASURED)

These failures came from early versions of the script, not from the integration:

- **Pairings overlapped.** The heaters start encryption themselves as soon as the link opens (FIRMWARE, in the "secure mode" branch; MEASURED, `BTM_SetEncryption busy, enqueue request` right after every connect). When two heaters connected 0.1 s apart, the second encryption stalled and failed after 30 s with `LE encryption failed (status 0x3d)`. A lock around `pair()` alone does not prevent this; the lock must cover connect and pairing together, as the integration's does.
- **A failed encryption deletes the proxy's bond.** The proxies are built with `CONFIG_BT_BLE_SMP_REMOVE_BOND_ON_PAIR_FAIL_AS_CENTRAL=y` (SOURCE, generated `sdkconfig`). After each failed encryption that heater needed its PIN again; 4 or 5 heaters lost their bond on the S3 twice during the runs. In production, Home Assistant re-pairs with the stored PIN, but only after failed polls.
- **The PIN must be armed before connecting.** AM1382 asks for the passkey the moment the link opens. When the script armed the PIN after the connect, the request went unanswered and pairing timed out with `smp_rsp_timeout state=1` on both proxies. The integration arms before connecting.
- **A proxy reboot does not restore a lost bond.** After the first failed run every pairing on the S3 timed out, also after a USB reset. Pairing again with the PIN fixed it.

## 5. Sustained throughput with a link queue (MEASURED)

5 heaters polled back to back, each heater waiting 10 s after its last link-down (the integration's settle time), with at most L links at once and the connect-and-pair lock.

ESP32-S3, 4 min per run, 147 of 147 polls succeeded:

| L | Poll | Polls/min | Poll p50 / p95 | Connect p50 | GATT p50 | Lock wait p50 |
| --- | --- | --- | --- | --- | --- | --- |
| 2 | today | 9.5 | 11.4 / 18.9 s | 5.8 s | 4.5 s | 2.0 s |
| 2 | fast | 13.8 | 5.9 / 11.0 s | 3.5 s | 2.0 s | 1.9 s |
| 3 | fast | 13.5 | 5.9 / 11.8 s | 3.2 s | 2.0 s | 4.5 s |

Classic ESP32, 3 min per run:

| L | Poll | Polls/min | Poll p50 / p95 | GATT p50 | Failures |
| --- | --- | --- | --- | --- | --- |
| 2 | today | 7.7 | 12.0 / 24.2 s | 6.6 s | 0 of 23 |
| 2 | fast | 6.7 | 6.1 / 10.0 s | 3.0 s | 4 of 20, all AM6532 |
| 3 | fast | 7.0 | 5.7 / 17.9 s | 2.6 s | 4 of 21, all AM6532 |

- On the classic ESP32, AM6532 lost its new bond after one failed pairing (error 102) and then timed out for the rest of the run, holding the lock for 30 s each time. Its fast-poll throughput is therefore not comparable.
- Each heater alone could sustain 60 / (poll + 10 s) polls per minute: 2.8 with today's poll, 3.8 with the fast poll. 5 heaters could therefore reach 14 and 19 per minute. The measured 9.5 and 13.8 are below that, so the proxy, not the heaters, set the limit.
- A third link did not raise throughput: connect and pairing run one at a time per proxy, and the lock wait grew instead.

## 6. Heaters per proxy (ESTIMATE)

At the 60 s poll each heater needs 1 poll per minute. Keeping about a third of the capacity free for commands, retries after a missed poll and other Bluetooth devices is a planning assumption, not a measured margin:

| Proxy | Poll | Sustained polls/min | Heaters with a third free |
| --- | --- | --- | --- |
| ESP32-S3 | today | 9.5 | about 6 |
| ESP32-S3 | fast | 13.8 | about 9 |
| Classic ESP32 | today | 7.7 | about 5 |

Not in this estimate:

- Startup and periodic reads. After a Home Assistant restart the integration also reads the slow settings and 21 schedule days per heater, each with a selector write and read. The benchmark soaks ran only the regular poll; restarts with 4 heaters are measured below, 6 or 9 are not.
- Radio range: every heater must be heard well by its proxy.

### Measured: 4 heaters on one ESP32-S3 in daily use (7–9 Dec 2026)

The living-room ESP32-S3 served AM1382, AM2086, AM6532 and AM8224 with the fast poll, the 2-link lease and the 60 s update interval. Logs: Home Assistant's `dimplex_ble` lines and the proxy's own log, captured on the host.

- **Home Assistant restarts.** 5 restarts with 3 heaters on the proxy, then 5 with 4. Every heater's first poll after each restart succeeded, 8–77 s after the restart.
- **Soak, 50 hours** (7 Dec 08:58 to 9 Dec 11:05 UTC), no restarts:

| Heater | Polls | Kept last state | Connect p50 / p95 / max | Lease waits (longest) |
| --- | --- | --- | --- | --- |
| AM1382 | 2717 | 2 | 2.9 / 8.2 / 17.9 s | 64 (22.4 s) |
| AM2086 | 2725 | 2 | 2.8 / 8.0 / 19.6 s | 50 (33.9 s) |
| AM6532 | 2699 | 2 | 3.2 / 9.5 / 18.1 s | 22 (12.4 s) |
| AM8224 | 2696 | 1 | 3.2 / 9.3 / 19.3 s | 29 (19.6 s) |

Polls counts every finished poll; none failed outright, and "kept last state" counts the polls that missed. 50 hours at 60 s would be about 3,000 polls per heater: Home Assistant's `DataUpdateCoordinator` schedules the next refresh 60 s after the previous one finishes (`_schedule_refresh` in `homeassistant/helpers/update_coordinator.py`), so a heater polls every 60 s plus its poll time, 66.2 s on average here and 65.6 s in the 2-heater baseline below.

- **No refusals.** `Rejected: Resources` (RC-4) appeared 0 times in the restarts and the soak.
- **The 7 missed polls.** 4 connects failed with status 133 after the link never came up (HCI reason 0x3e) or timed out (0x16). 1 read failed after a supervision timeout (0x08). 2 polls (AM1382, AM2086) were lost to one proxy crash. Each missed poll kept the last state, and the next poll succeeded.
- **One proxy crash** (9 Dec, about 00:27:10 UTC, after 50 h uptime). `Fault - LoadProhibited` in `list_node` (`osi/list.c:286`), from `gatt_get_tcb_by_idx` (`gatt_utils.c:1014`), from `esp_ble_gattc_read_char` (`esp_gattc_api.c:619`), from the proxy's GATT read for Home Assistant. In ESP-IDF 5.5.6 (SOURCE) that function walks Bluedroid's connection list from the calling task without a lock, while a disconnect frees entries on the Bluetooth task. 10 ms before the crash the proxy began disconnecting AM6532's link, while AM1382's poll reads went out on its other link (MEASURED, proxy log). A read racing another link's disconnect is therefore the likely cause; it is one occurrence and not reproduced. Two links are open together only when two heaters poll at once, which is more frequent with 4 heaters than with 2. The proxy rebooted by itself; the 2 heaters polling during the outage missed one poll each, the other 2 none. It is the only crash in the proxy logs captured on all three proxies from 4 to 9 Dec.
- **Compared with 2 heaters per proxy** (6 Dec 08:17 to 7 Dec 07:45, same code): connect p50 2.2–2.7 s and p95 about 8 s, no lease waits. Sharing the 2 links among 4 heaters added about 0.5 s at the median, up to 1.5 s at p95, and the lease waits.

4 heaters per ESP32-S3 proxy is therefore measured, with one proxy crash in 50 hours. Beyond 4 the estimate above still applies.

## 7. What raises the number, in order

1. **Keep the connect-and-pair lock and add the link queue** (PR B). Limit 2 links per proxy: it avoids the S3's 3rd-uncached-link refusal, and a 3rd link added no throughput.
2. **Make the poll faster** (PR D): call `set_connection_params` (7.5-15 ms, latency 0) after pairing, send independent reads together, and read the static fields once. Measured: GATT 5.2 s to 2.0 s, throughput 9.5 to 13.8 polls per minute. Done in PR D without the last part: with the reads sent together, the static fields cost almost nothing (architecture.md, "A fast poll").
3. **Keep the bond after a failed encryption** (PR C): set `CONFIG_BT_BLE_SMP_REMOVE_BOND_ON_PAIR_FAIL_AS_CENTRAL: "n"` in the proxy's `sdkconfig_options`, and test it on one proxy first. Today one failed encryption costs a re-pairing with the PIN.
4. **Shorten the connect**. It is now the largest part of the time the lock is held. Not measured here: an Ethernet board, which removes Wi-Fi coexistence, and the proxy's scan parameters.

## 8. Not covered

- More than 5 heaters on one proxy; the numbers above 5 are estimates.
- Firmware variants with more connection slots (`max_connections` 5); not needed once the queue limits links to 2.
- Commands, OTA and commissioning during the controlled soaks. The startup reads ran in the restarts of section 6.
- The negotiated connection parameters and the proxy's scan timing during connects.
- Long runs with more than 4 heaters. The controlled soaks lasted 3-4 minutes; the daily-use soak in section 6 ran 50 hours with 4.
