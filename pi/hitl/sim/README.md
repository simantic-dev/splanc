# HITL on a simulated ESP32-C6 (pyrite)

`HITL_BACKEND=pyrite` swaps the Raspberry Pi rig for [pyrite](https://github.com/simantic-dev/pyrite)'s `sim` running one
ESP32-C6. The on-hardware tests are not edited: `hitl_client.Reservation` becomes `harness/pyrite_backend.PyriteReservation`
(a four-line hook at the bottom of `hitl_client.py`) and answers the same calls.

| Rig call | Served by |
| --- | --- |
| `acquire()` | temp dir + free localhost ports; the sim starts at the first flash (or at once if `HITL_PYRITE_IMAGE` is set) |
| `scp_to` | copy into the temp dir |
| `hitl-flash <bundle> [--monitor ...]` | `esptool merge_bin` of the bundle's `flash.json` into a 4 MB image, then a **sim restart** with it |
| `hitl-monitor [--reset] --seconds N` | `--reset` restarts the sim (cold boot); returns the USB-Serial-JTAG text since boot |
| Improv (`hitl_improv.py provision`) | pyrite's scripted BLE central (sim-fixtures `peers/ble/improv_central.py`) runs inside the scenario with the AP's SSID/PSK; its result is reported as `hitl_improv.py`'s JSON (`{ok, urls, state, device, join_s}`) |
| `forward(ip, port)` | the in-engine WPA2 AP's gateway forwards device 443/80/81 to localhost |
| `wifi()` | the AP's `splanclab` / `splanc-pass-123` |
| `hitl-capture --json` | WS2812 decoder peer (`peers/led/ws2812.py`) on GPIO20 (a second one listens on GPIO14); first frame decoded after the call, as `{pixels:[{r,g,b}]}` |
| `ap_lock`, `assert_reachable`, serial capture | trivial no-ops (one DUT, own AP; the forward's connect is the reachability proof) |
| anything else | `NotImplementedError` naming the missing capability |

## Setup

1. A pyrite `sim` with the C6 Wi-Fi/BLE join, the AP, and the USB-Serial-JTAG work. At the time of writing these are on open pyrite PRs
   (#5997, #6026, #6049 BLE + Improv + Wi-Fi join; #6074 AP; #6084 channels; #6006 USJ); build a local merge and point `PYRITE_SIM` at it.
2. sim-fixtures checkout (ROM + peers): `PYRITE_SF=<path>` (needs `peers/ble/improv_central.py`, `peers/led/ws2812.py`,
   `third-party/esp-rom/esp32c6_rom.elf`; `PYRITE_WS2812` overrides the decoder path).
3. esptool (`HITL_PYRITE_ESPTOOL`, default `~/.espressif/python_env/idf6.1_py3.15_env/bin/python -m esptool`).
4. Python deps: `pip install protobuf grpcio-tools websockets fastapi pydantic numpy scipy`, generate `ledmapper_pb2`
   (`python -m grpc_tools.protoc -Ishared/protocol/proto --python_out=<gen> shared/protocol/proto/ledmapper.proto`),
   and clone `Studio-Fug/rules_requirements` (JUnit writer).
5. Firmware: `pi/hitl/sim/fetch_bundle.sh <pr-number|main>` (uses `gh run download` / the release asset; never commit the tar).

## Run one test (without bazel)

```sh
R=$PWD
export HITL_BACKEND=pyrite PYRITE_SIM=... PYRITE_SF=...
export PYTHONPATH=$R/pi/hitl/harness:$R/pi/server:$GEN:$RULES_REQUIREMENTS/python:$R/pi/hitl/sim/shims:$R/shared/protocol/python:$R/firmware/pattern/python:$R/pi/reconstruction
# the sim is slower than real time on a loaded host; loosen the harness's own knobs
export HITL_PYRITE_TIME_SCALE=10 HITL_WS_OPEN_TIMEOUT=240 HITL_WS_RPC_TIMEOUT=240 HITL_WS_CONNECT_SETTLE=900
cd pi/hitl/harness
python hitl_improv_e2e.py --sku esp32c6 --bundle $BUNDLE.tar     # improv_e2e
python hitl_e2e.py --sku esp32c6 --bundle $BUNDLE.tar            # e2e_netstack
python hitl_tls_churn.py --skip-nvs-reboot --bundle $BUNDLE.tar  # tls_churn_netstack
python hitl_led_capture.py --ws-scheme wss --bundle $BUNDLE.tar  # led_capture_netstack
```

`shims/python/runfiles` stands in for rules_python's runfiles (so `--bundle` is always explicit).

## Differences from the rig, on purpose

* **hitl-flash restarts the sim** with the merged image instead of running esptool over RFC 2217: `--uart-tcp usj:<port>,rfc2217`
  (pyrite #6006) is single-machine only, and this scenario needs media (BLE, Wi-Fi AP). Every flash or `--reset` is a cold boot with
  an erased filesystem.
* The Improv central starts with the boot, so the DUT is usually provisioned before the test asks; `provision` then reports the
  recorded result. Credentials other than the AP's raise `NotImplementedError` (no wrong-password test).
* **Time dilation**: the sim is 5-10x slower than silicon on a loaded host, so `HITL_PYRITE_TIME_SCALE=N` stretches the wall
  timeouts the tests pass to `urlopen`, `socket.create_connection` and `websockets.connect` (the tests are not edited).
* Serial "seconds" are not wall seconds: a monitor returns when its marker (`[ble] advertising`) appears, or after 8x the window.

## Status

See the results table in the PR description.

## Not served yet (raise NotImplementedError)

Host-driven BLE GATT (rename, player, capture, identify-blink tests) and mDNS lookups: pyrite has them on PR #6097
(`peers/ble/host_central.py`, gateway `mdns:`) but they are not mapped here yet; only one BLE central fits a scenario.
Also: AP station stats (`wifi_stations`), analyzer channel maps / second-channel capture (`--two-channel`), wrong-password Improv.
