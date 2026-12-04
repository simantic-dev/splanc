"""HITL_BACKEND=pyrite: a `Reservation` whose "rig" is one simulated ESP32-C6 in pyrite (`sim run --scenario`).

The on-hardware tests run unchanged: they still call res.scp_to / res.ssh("hitl-flash ...") / provision_dut /
res.forward / res.wifi, and this class answers those calls from the simulator instead of a Raspberry Pi.
See pi/hitl/sim/README.md for what is served and what raises NotImplementedError.

Env: PYRITE_SIM (sim binary), PYRITE_SF (sim-fixtures checkout: ROM + peers), PYRITE_WS2812 (override the decoder peer path), HITL_PYRITE_ESPTOOL (esptool command),
HITL_PYRITE_IMAGE (boot this merged flash image at acquire, for --skip-flash runs).
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from string import Template

import hitl_client
from hitl_client import Reservation, ReserveError, _free_local_port

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.join(_HERE, "..", "sim")

SSID, PSK = "splanclab", "splanc-pass-123"  # the in-engine AP and the scripted phone share these
_FLASH_SIZE = 4 << 20
_MAX_WALL_S = float(os.environ.get("HITL_PYRITE_MAX_WALL", "3600"))
# The sim runs slower than real time on a loaded host, so "seconds of serial" cannot be wall seconds: a
# monitor returns once its marker shows, or after this many times the requested window.
_PATIENCE = 8.0

_USJ_LINE = re.compile(r"^\[[\d.]+s\] \(usj\) ?(.*)$")
_FRAME = re.compile(r"^\[(strip1?)\] WS2812 frame (\d+): (\d+) px grb=(.*?) bad=(\d+)")


def _dilate_timeouts() -> None:
    """The sim runs HITL_PYRITE_TIME_SCALE times slower than silicon (a loaded host: 5-10x), so the fixed wall timeouts
    a test gives plain urlopen / socket.create_connection (the cert-page GET's 15 s, the manifest probe) and websockets.connect's open_timeout stretch by it."""
    import socket
    import urllib.request

    scale = float(os.environ.get("HITL_PYRITE_TIME_SCALE", "1"))
    if scale == 1 or getattr(socket.create_connection, "dilated", False):
        return
    orig_open, orig_conn = urllib.request.urlopen, socket.create_connection

    def stretch(t):
        return t * scale if isinstance(t, (int, float)) else t

    def urlopen(url, data=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, **kw):
        return orig_open(url, data, stretch(timeout), **kw)

    def create_connection(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, *a, **kw):
        return orig_conn(address, stretch(timeout), *a, **kw)

    create_connection.dilated = True
    urllib.request.urlopen, socket.create_connection = urlopen, create_connection
    try:
        import websockets

        orig_ws = websockets.connect

        def connect(*a, **kw):  # the tests' own open_timeout (8-25 s) is a silicon number
            kw["open_timeout"] = stretch(kw.get("open_timeout", 10))
            return orig_ws(*a, **kw)

        websockets.connect = connect
    except ImportError:
        pass


class PyriteReservation(Reservation):
    """Same API as Reservation; one sim process per reservation, started by hitl-flash."""

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self._dir: str | None = None
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Condition()
        self._serial: list[str] = []  # USB-Serial-JTAG text of the current boot
        self._peer: list[str] = []  # stderr: [phone] / [strip] lines of the current boot
        self._t0 = 0.0
        self._ports: dict[int, int] = {}
        self._image: str | None = None

    # --- lifecycle -----------------------------------------------------
    def acquire(self) -> None:
        _dilate_timeouts()
        self._dir = tempfile.mkdtemp(prefix="hitl-pyrite-")
        self.id, self.host, self._unit = "pyrite", "127.0.0.1", "pyrite-c6"
        self.server = self._serve_status()
        self._ports = {p: _free_local_port() for p in (443, 80, 81)}
        atexit.register(self._stop)
        print(f"reserved: pyrite sim in {self._dir}", flush=True)
        if os.environ.get("HITL_PYRITE_IMAGE"):
            self._image = os.environ["HITL_PYRITE_IMAGE"]
            self._start()

    def _serve_status(self) -> str:
        """The rig daemon's HTTP face the LED test reads directly: /status (a logic analyzer is present) and the
        analyzer broker's `capture` op, answered by the WS2812 decoder peer. Other broker ops are 501."""
        import http.server

        me = self

        class H(http.server.BaseHTTPRequestHandler):
            def _send(self, code: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._send(200, {"host": "pyrite-sim", "provisioning": {"ssid": SSID, "psk": PSK},
                                 "shared": [{"kind": "logic-analyzer", "present": True}],
                                 "units": [{"name": me._unit, "active": {"id": me.id, "unit": me._unit}}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                if body.get("op") != "capture":
                    return self._send(501, {"error": f"pyrite backend serves analyzer op 'capture' only, not {body.get('op')!r}"})
                try:
                    self._send(200, json.loads(me._hitl_capture([])))
                except Exception as e:  # noqa: BLE001
                    self._send(500, {"error": str(e)})

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self._http = srv
        return f"http://127.0.0.1:{srv.server_port}"

    def release(self, outcome: str | None = None) -> None:
        failing = hitl_client._exc_is_failure(sys.exc_info()[1])
        self._stop()
        if getattr(self, "_http", None):
            self._http.shutdown()
        text = "".join(f"{ln}\n" for ln in self._serial)
        if text:
            self.serial_logs["usj"] = text
            hitl_client._SERIAL_LOGS.append(["pyrite-c6 usj (sim)", text, False])
        if failing:
            hitl_client._dump_serial_logs()
        self.id = None
        if self._dir:
            shutil.rmtree(self._dir, ignore_errors=True)
            self._dir = None

    # --- the sim -------------------------------------------------------
    def _render(self, name: str, **kw) -> str:
        with open(os.path.join(_SIM_DIR, name + ".tmpl")) as f:
            body = Template(f.read()).substitute(**kw)
        path = os.path.join(self._dir, name)
        with open(path, "w") as f:
            f.write(body)
        return path

    def _start(self) -> None:
        self._stop()
        sf = os.environ.get("PYRITE_SF") or ""
        central = os.path.join(sf, "peers/ble/improv_central.py")
        ws2812 = os.environ.get("PYRITE_WS2812") or os.path.join(sf, "peers/led/ws2812.py")
        rom = os.path.join(sf, "third-party/esp-rom/esp32c6_rom.elf")
        for p in (central, ws2812, rom):
            if not os.path.isfile(p):
                raise ReserveError(f"PYRITE_SF={sf!r} is not a sim-fixtures checkout with {p}")
        phone = self._render("phone.py", ssid=SSID, psk=PSK, central=central)
        board = self._render("dev.board", phone=phone, ws2812=ws2812)
        scenario = self._render(
            "scenario.yaml", flash=self._image, rom=rom, board=board, ssid=SSID, psk=PSK,
            p443=self._ports[443], p80=self._ports[80], p81=self._ports[81], timeout=int(_MAX_WALL_S * 2),
        )
        sim = os.environ.get("PYRITE_SIM", "sim")
        with self._lock:
            self._serial, self._peer = [], []
        self._t0 = time.monotonic()
        self._proc = subprocess.Popen(
            [sim, "run", "--scenario", scenario, "--real-time", "--ascii", "splanc.usj"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True,
        )
        for stream, sink in ((self._proc.stdout, self._serial), (self._proc.stderr, self._peer)):
            threading.Thread(target=self._pump, args=(stream, sink), daemon=True).start()
        self._wall = threading.Timer(_MAX_WALL_S, self._stop)  # bound every sim run
        self._wall.daemon = True
        self._wall.start()

    def _pump(self, stream, sink: list) -> None:
        for line in stream:
            line = line.rstrip("\n")
            if sink is self._serial:
                m = _USJ_LINE.match(line)
                if not m:
                    continue  # uart0 hex dump etc.
                line = m.group(1)
            with self._lock:
                sink.append(line)
                self._lock.notify_all()

    def _stop(self) -> None:
        p, self._proc = self._proc, None
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, 15)
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                os.killpg(p.pid, 9)

    def _wait(self, sink: list, pred, timeout: float):
        """Block until pred(text of sink) is truthy, the sim dies, or `timeout` s; return pred's last value."""
        end = time.monotonic() + timeout
        with self._lock:
            while True:
                v = pred("\n".join(sink))
                if v or time.monotonic() >= end or (self._proc and self._proc.poll() is not None):
                    return v
                self._lock.wait(timeout=1.0)

    def _log(self) -> str:
        with self._lock:
            return "\n".join(self._serial) + "\n"

    # --- Reservation API -----------------------------------------------
    def _serial_start(self) -> None:  # no tty to tap: the serial IS the sim's stdout
        pass

    def scp_to(self, locals_: list[str], remote_dir: str) -> None:
        for p in locals_:
            shutil.copy(p, self._dir)

    def ssh(self, remote_cmd, capture: bool = False, timeout: float | None = None, _raw: bool = False):
        argv = shlex.split(remote_cmd) if isinstance(remote_cmd, str) else list(remote_cmd)
        while argv and re.fullmatch(r"\w+=\S*", argv[0]):
            argv.pop(0)  # leading VAR=value (PYTHONPATH=/tmp ...)
        if not argv:
            raise NotImplementedError("empty command")
        tool = os.path.basename(argv[0])
        if tool == "hitl-flash":
            out = self._hitl_flash(argv[1:])
        elif tool == "hitl-monitor":
            out = self._hitl_monitor(argv[1:])
        elif tool == "hitl-capture":
            out = self._hitl_capture(argv[1:])
        elif tool == "python3" and argv[1:2] and os.path.basename(argv[1]) == "hitl_improv.py":
            return self._improv(argv[2:])
        else:
            raise NotImplementedError(
                f"pyrite backend cannot run {' '.join(argv)[:80]!r} on the rig: only hitl-flash, hitl-monitor, "
                "hitl-capture and the Improv provisioner are served by the simulator"
            )
        return subprocess.CompletedProcess(argv, 0, out, "")

    def ssh_serialized(self, remote_cmd, capture=False, timeout=None, lock_dir=None):
        return self.ssh(remote_cmd, capture=capture, timeout=timeout)

    @contextmanager
    def ap_lock(self, reason: str = "", heartbeat: float = 10.0, lock_dir: str | None = None):
        yield  # one DUT on its own simulated AP: no airtime to share

    def wifi(self):
        return (SSID, PSK)

    def wifi_stations(self, dut_ip: str | None = None) -> dict:
        raise NotImplementedError("per-station AP link stats (bitrate, retries, signal): the in-engine AP does not report them")

    def assert_reachable(self, host, ports=(80, 81, 443), tries=3, connect_timeout=2) -> None:
        pass  # forward() reaches the DUT through the sim gateway; the connect itself proves it

    @contextmanager
    def forward(self, remote_host: str, remote_port: int):
        if remote_port not in self._ports:
            raise NotImplementedError(f"pyrite gateway forwards device ports 443/80/81 only, not {remote_port}")
        port = self._ports[remote_port]
        print(f"tunnel: localhost:{port} -> (sim gateway) -> {remote_host}:{remote_port}", flush=True)
        yield port

    # --- rig commands ----------------------------------------------------
    def _hitl_flash(self, args: list[str]) -> str:
        bundle = os.path.join(self._dir, os.path.basename(args[0]))
        secs = float(args[args.index("--monitor-seconds") + 1]) if "--monitor-seconds" in args else 0.0
        self._image = self._merge(bundle)
        self._start()  # every start is an erased-fs cold boot (the sim's flash is the file), as --erase-fs asks
        if "--monitor" not in args:
            return "flashed (sim restarted with the new image)\n"
        self._wait(self._serial, lambda t: "[ble] advertising" in t, secs * _PATIENCE)
        return self._log()

    def _hitl_monitor(self, args: list[str]) -> str:
        secs = float(args[args.index("--seconds") + 1]) if "--seconds" in args else 5.0
        if "--reset" in args:
            if not self._image:
                raise ReserveError("hitl-monitor --reset before any flash: no firmware image")
            self._start()
        self._wait(self._serial, lambda t: "[ble] advertising" in t, secs * _PATIENCE)
        return self._log()

    def _merge(self, bundle: str) -> str:
        """flash bundle .tar (flash.json + bins) -> one 4 MB image, as the rig's hitl-flash would write it."""
        d = bundle + ".d"
        shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
        subprocess.run(["tar", "-xf", bundle, "-C", d], check=True)
        with open(os.path.join(d, "flash.json")) as f:
            spec = json.load(f)
        if spec.get("chip") != "esp32c6":
            raise NotImplementedError(f"pyrite backend simulates the ESP32-C6 only, not {spec.get('chip')}")
        out = os.path.join(self._dir, "merged.bin")
        esptool = shlex.split(
            os.environ.get("HITL_PYRITE_ESPTOOL")
            or os.path.expanduser("~/.espressif/python_env/idf6.1_py3.15_env/bin/python") + " -m esptool"
        )
        cmd = esptool + ["--chip", "esp32c6", "merge_bin", "--pad-to-size", "4MB", "-o", out]
        for im in spec["images"]:
            cmd += [im["offset"], os.path.join(d, im["file"])]
        subprocess.run(cmd, check=True, capture_output=True)
        return out

    def _improv(self, args: list[str]) -> subprocess.CompletedProcess:
        """hitl_improv.py provision: the scripted central started with the sim; report what it saw as hitl_improv's JSON."""
        opt = {a: args[i + 1] for i, a in enumerate(args) if a.startswith("--") and i + 1 < len(args)}
        if args[:1] != ["provision"]:
            raise NotImplementedError(f"pyrite backend serves `hitl_improv.py provision` only, not {args[:1]}")
        if (opt.get("--ssid"), opt.get("--pass", "")) != (SSID, PSK):
            raise NotImplementedError(
                "Improv with credentials other than the sim AP's (wifi()): the scripted central is fixed at scenario start"
            )
        if not self._proc:
            raise ReserveError("no sim running: flash first")
        timeout = float(opt.get("--timeout", 60)) * _PATIENCE
        done = lambda _t: any("improv: result" in x or "improv: ERROR" in x for x in self._peer)  # noqa: E731
        self._wait(self._peer, done, timeout)
        with self._lock:
            peer = list(self._peer)
        join_s = round(time.monotonic() - self._t0, 1)
        dev = next((m.group(1) for x in peer if (m := re.search(r"improv: found (\S+),", x))), None)
        err = next((x.split("improv: ", 1)[1] for x in peer if "improv: ERROR" in x), None)
        res = next((x for x in peer if "improv: result" in x), None)
        if res:
            urls = re.findall(r"'([^']*)'", res)
            out = {"ok": True, "urls": urls, "state": 4, "device": dev, "join_s": join_s}
        else:
            out = {"ok": False, "error": err or "timeout waiting for the Improv result", "device": dev, "join_s": join_s}
        return subprocess.CompletedProcess(args, 0 if out["ok"] else 1, json.dumps(out) + "\n", "")

    def _hitl_capture(self, args: list[str]) -> str:
        """The WS2812 decoder peer on GPIO20 (channel 0): the first frame decoded after the call, as {pixels:[{r,g,b}]}."""
        with self._lock:
            seen = sum(1 for x in self._peer if x.startswith("[strip] WS2812 frame"))
        frame = lambda _t: next(  # noqa: E731
            (m for x in self._peer[::-1] if (m := _FRAME.match(x)) and m.group(1) == "strip" and int(m.group(2)) > seen), None
        )
        m = self._wait(self._peer, frame, 60 * _PATIENCE)
        if not m:
            raise ReserveError("no WS2812 frame on GPIO20 after the capture started")
        pix = [bytes.fromhex(p) for p in m.group(4).split()]
        # the wire is GRB; the rig's decoder reports r,g,b
        return json.dumps({"pixels": [{"r": p[1], "g": p[0], "b": p[2]} for p in pix]}) + "\n"

