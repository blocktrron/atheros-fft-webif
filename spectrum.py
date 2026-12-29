#!/usr/bin/env python3
"""Live spectrum and waterfall viewer for ath9k and ath10k radios on a remote OpenWrt AP."""
import argparse
import asyncio
import json
import random
import re
import shlex
import struct
import time
from pathlib import Path

import numpy as np
from websockets.asyncio.server import broadcast, serve
from websockets.datastructures import Headers
from websockets.http11 import Response

HERE = Path(__file__).resolve().parent
DF = {"ath9k": 0.3125, "ath10k": 0.34375}  # MHz per FFT bin
MISSING = -32768

# drivers/net/wireless/ath/spectral_common.h (packed, big endian), without the 3 byte TLV header
HT20 = np.dtype([("max_exp", "u1"), ("freq", ">u2"), ("rssi", "i1"), ("noise", "i1"),
                 ("max_mag", ">u2"), ("max_idx", "u1"), ("weight", "u1"), ("tsf", ">u8"),
                 ("data", "u1", 56)])
HT40 = np.dtype([("chan_type", "u1"), ("freq", ">u2"), ("rssi", "i1", 2), ("tsf", ">u8"),
                 ("noise", "i1", 2), ("max_mag", ">u2", 2), ("max_idx", "u1", 2),
                 ("weight", "u1", 2), ("max_exp", "u1"), ("data", "u1", 128)])
ATH10K = np.dtype([("width", "u1"), ("freq", ">u2"), ("freq2", ">u2"), ("noise", ">i2"),
                   ("max_mag", ">u2"), ("gain", ">u2"), ("base_pwr", ">u2"), ("tsf", ">u8"),
                   ("max_idx", "i1"), ("rssi", "i1"), ("relpwr", "u1"), ("avgpwr", "u1"),
                   ("max_exp", "u1")])  # followed by 64, 128 or 256 bins
SIZES = {1: {HT20.itemsize}, 2: {HT40.itemsize},
         3: {ATH10K.itemsize + n for n in (64, 128, 256)}}
BLOCKS80 = (5180, 5260, 5500, 5580, 5660, 5745)  # lowest channel of each 80 MHz block
MSG = 0xF0


class Parser:
    """Splits the agent's byte stream into TLVs, resynchronising on garbage."""

    def __init__(self):
        self.buf = bytearray()
        self.skipped = 0

    def feed(self, data):
        self.buf += data
        buf, pos, out = self.buf, 0, []
        while len(buf) - pos >= 3:
            typ, length = struct.unpack_from(">BH", buf, pos)
            if not (length in SIZES[typ] if typ in SIZES else typ == MSG and length < 16384):
                pos += 1
                self.skipped += 1
                continue
            if len(buf) - pos < 3 + length:
                break
            out.append((typ, bytes(buf[pos + 3:pos + 3 + length])))
            pos += 3 + length
        del buf[:pos]
        return out


def to_mw(data, exp, rssi, noise):
    """Per-bin power in mW: the RSSI is spread over the bins by their squared magnitude."""
    mag = np.maximum(data.astype(np.float64) * (1 << (exp.astype(int) & 15))[:, None], 1)
    sq = mag * mag
    noise = np.where((noise < -50) & (noise > -130), noise, -95).astype(float)  # 0 until the noise floor is calibrated
    return sq / sq.sum(axis=1, keepdims=True) * 10 ** ((noise + rssi) / 10)[:, None]


def decode(typ, payloads):
    """Yields (frequency of bin 0 in MHz, power array [samples, bins])."""
    if typ == 3:
        yield from decode_ath10k(payloads)
        return
    df = DF["ath9k"]
    a = np.frombuffer(b"".join(payloads), HT20 if typ == 1 else HT40)
    if typ == 1:
        start = a["freq"] - 28 * df
        mw = to_mw(a["data"], a["max_exp"], a["rssi"], a["noise"])
    else:
        # freq is the primary channel; 3 = HT40PLUS, 2 = HT40MINUS
        start = a["freq"] + np.where(a["chan_type"] == 3, 10, -10) - 64 * df
        mw = np.hstack([to_mw(a["data"][:, h * 64:(h + 1) * 64], a["max_exp"],
                              a["rssi"][:, h], a["noise"][:, h]) for h in (0, 1)])
    for s in np.unique(start):
        yield float(s), mw[start == s]


def decode_ath10k(payloads):
    # the width (22, 44 or 88 MHz) and the bin count may vary between samples
    groups = {}
    for p in payloads:
        groups.setdefault((p[:3], len(p)), []).append(p)
    for (_, size), group in groups.items():
        bins = size - ATH10K.itemsize
        a = np.frombuffer(b"".join(group), np.dtype([("h", ATH10K), ("data", "u1", bins)]))
        h = a["h"]
        width = int(h["width"][0])
        mw = to_mw(a["data"], h["max_exp"], h["rssi"], h["noise"])
        want = round(width / DF["ath10k"])
        if bins < want and want % bins == 0:
            mw = np.repeat(mw, want // bins, axis=1) * bins / want
        elif bins > want and want and bins % want == 0:
            mw = mw.reshape(len(mw), want, -1).sum(axis=2)
        elif bins != want:
            continue
        yield float(h["freq"][0]) - width / 2, mw


def block80(freq):
    return next((b for b in BLOCKS80 if b <= freq <= b + 60 and (freq - b) % 20 == 0), None)


def span(freq, width, driver="ath9k"):
    """(frequency of bin 0, number of bins) of the samples for a tuning"""
    if width == "80MHz":
        centre = block80(freq) + 30
    else:
        centre = freq + {"HT20": 0, "HT40+": 10, "HT40-": -10}[width]
    if driver == "ath9k":
        n = 56 if width == "HT20" else 128
    else:
        n = {"HT20": 64, "80MHz": 256}.get(width, 128)
    return centre - n / 2 * DF[driver], n


class Grid:
    """Accumulates samples on one frequency axis covering all sweep steps."""

    def __init__(self, steps, driver="ath9k"):
        self.df = DF[driver]
        spans = [span(*s, driver) for s in steps]
        self.f0 = min(s[0] for s in spans)
        self.n = round((max(s[0] + s[1] * self.df for s in spans) - self.f0) / self.df)
        self.clear()

    def clear(self):
        self.sum, self.cnt, self.peak = np.zeros(self.n), np.zeros(self.n), np.zeros(self.n)
        self.samples = 0

    def add(self, start, mw):
        i, n = round((start - self.f0) / self.df), mw.shape[1]
        if i < 0 or i + n > self.n:
            return  # left over from the previous tuning
        self.sum[i:i + n] += mw.sum(axis=0)
        self.cnt[i:i + n] += len(mw)
        self.peak[i:i + n] = np.maximum(self.peak[i:i + n], mw.max(axis=0))
        self.samples += len(mw)

    def frame(self, commit):
        ok = self.cnt > 0
        rows = []
        for mw in (self.sum / np.maximum(self.cnt, 1), self.peak):
            row = np.full(self.n, MISSING, "<i2")
            row[ok] = np.round(100 * np.log10(mw[ok]))  # 0.1 dBm
            rows.append(row.tobytes())
        return struct.pack("<IId", commit, self.samples, time.time() * 1000) + b"".join(rows)


def steps_for(tune, radio):
    """Translates the UI's tuning choice to [[freq, width], ...] the radio supports."""
    have = set(radio["freqs"])
    vht = radio["driver"] == "ath10k" and radio["vht"]
    whole80 = [b for b in BLOCKS80 if vht and {b, b + 20, b + 40, b + 60} <= have]
    if tune in ("sweep2", "sweep5"):
        if tune == "sweep2":
            hi = max((f for f in have if f <= 2472), default=0)
            steps = [[2412, "HT40+"], [hi, "HT40-"]]
        else:
            steps = [[b, "80MHz"] for b in whole80]
            covered = {b + x for b in whole80 for x in (0, 20, 40, 60)}
            pairs = [f for f in (*range(5180, 5320, 40), *range(5500, 5700, 40), 5745, 5785)
                     if {f, f + 20} <= have - covered]
            steps += [[f, "HT40+"] for f in pairs]
            covered |= {x for f in pairs for x in (f, f + 20)}
            # channels without a partner
            steps += [[f, "HT20"] for f in sorted(have) if f > 5000 and f not in covered]
        steps = [s for s in steps if s[0] in have]
        if not steps:
            raise ValueError("this radio does not support that band")
        return sorted(steps)
    m = re.fullmatch(r"(\d{4}):(HT20|HT40\+|HT40-|80MHz)", str(tune))
    if not m or int(m[1]) not in have or m[2] == "80MHz" and block80(int(m[1])) not in whole80:
        raise ValueError(f"channel not available: {tune}")
    return [[int(m[1]), m[2]]]


class Hub:
    def __init__(self, args):
        self.args = args
        self.clients = set()
        self.cfg = {"phy": None, "tune": "5180:HT20", "period": 20, "dwell": 60,
                    "takeover": False}
        self.status = {"connected": False, "error": None, "phys": [], "model": "", "busy": {}, "demo": args.demo}
        self.grid = None
        self.steps = []
        self.last_start = None
        self.wake = asyncio.Event()
        self.pending = None  # id of the command the agent has not acknowledged yet
        self.cmd_id = 0

    # --- browser side ---
    def state(self):
        g = self.grid
        return json.dumps({"type": "state", **self.status, "cfg": self.cfg,
                           "grid": g and {"f0": g.f0, "df": g.df, "n": g.n, "steps": self.steps}})

    def publish(self):
        broadcast(self.clients, self.state())

    async def client(self, ws):
        self.clients.add(ws)
        if len(self.clients) == 1:
            self.wake.set()
        try:
            await ws.send(self.state())
            async for raw in ws:
                try:
                    new = json.loads(raw)
                    cfg = dict(self.cfg)
                    if "phy" in new:
                        cfg["phy"] = str(new["phy"])
                    if "tune" in new:
                        cfg["tune"] = str(new["tune"])
                    if "period" in new:
                        cfg["period"] = min(255, max(0, int(new["period"])))
                    if "dwell" in new:
                        cfg["dwell"] = min(1000, max(40, int(new["dwell"])))
                    if cfg["phy"] != self.cfg["phy"]:
                        cfg["takeover"] = False
                    if "takeover" in new:
                        cfg["takeover"] = bool(new["takeover"])
                    steps_for(cfg["tune"], self.radio(cfg["phy"]))
                    self.cfg = cfg
                    self.status["error"] = None
                    self.wake.set()
                except (ValueError, TypeError, KeyError) as e:
                    self.status["error"] = str(e)
                    self.publish()
        finally:
            self.clients.discard(ws)
            if not self.clients:
                self.wake.set()

    def radio(self, name):
        for p in self.status["phys"]:
            if p["name"] == name:
                return p
        raise ValueError(f"no such radio: {name}")

    def plan(self):
        """(steps, follow): follow means watching the channel an active interface pins."""
        busy = self.status["busy"].get(self.cfg["phy"])
        if busy and not self.cfg["takeover"]:
            width = "HT20" if busy["width"] <= 20 else \
                "80MHz" if busy["width"] >= 80 and block80(busy["freq"]) else \
                "HT40+" if busy["center"] > busy["freq"] else "HT40-"
            return [[busy["freq"], width]], True
        return steps_for(self.cfg["tune"], self.radio(self.cfg["phy"])), False

    # --- AP side ---
    async def controller(self, send):
        """Sends the newest configuration, one command at a time."""
        while True:
            await self.wake.wait()
            self.wake.clear()
            while self.pending is not None:
                await asyncio.sleep(0.02)
            self.cmd_id += 1
            if self.clients:
                self.steps, follow = self.plan()
                self.driver = self.radio(self.cfg["phy"])["driver"]
                self.grid, self.last_start = Grid(self.steps, self.driver), None
                cmd = {"id": self.cmd_id, "phy": self.cfg["phy"], "steps": self.steps,
                       "follow": follow, "takeover": self.cfg["takeover"],
                       "dwell": self.cfg["dwell"], "period": self.cfg["period"],
                       "fft_period": 15, "short_repeat": 1}
            else:
                cmd = {"id": self.cmd_id, "stop": True}
            self.pending = self.cmd_id
            await send(cmd)
            self.publish()

    async def framer(self):
        """Fixed tuning: 25 rows/s. Sweeps commit a row per sweep, see on_samples."""
        while True:
            await asyncio.sleep(0.04 if len(self.steps) < 2 else 0.1)
            if self.grid and self.grid.samples:
                fixed = len(self.steps) < 2
                broadcast(self.clients, self.grid.frame(fixed))
                if fixed:
                    self.grid.clear()

    def on_message(self, m):
        if "phys" in m:
            self.status.update(connected=True, phys=m["phys"], model=m["model"], error=None)
            usable = [p for p in m["phys"] if p["spectral"]]
            if not usable:
                raise RuntimeError(f"{m['model']}: the driver was built without spectral scan support "
                                   "(needs CONFIG_PACKAGE_ATH_SPECTRAL)")
            if self.cfg["phy"] not in [p["name"] for p in usable]:
                self.cfg["phy"] = usable[0]["name"]
            radio = self.radio(self.cfg["phy"])
            try:
                steps_for(self.cfg["tune"], radio)
            except ValueError:
                self.cfg["tune"] = f"{radio['freqs'][0]}:HT20"
            self.pending = None
            self.wake.set()
            self.publish()
        elif "busy" in m:
            self.status["busy"] = m["busy"]
            if self.steps and self.plan()[0] != self.steps:
                self.wake.set()
            self.publish()
        elif "ack" in m or "error" in m:
            if m.get("ack") == self.pending:
                self.pending = None
            self.status["error"] = m.get("error")
            self.publish()

    def on_data(self, tlvs):
        batch = {}
        for typ, payload in tlvs:
            if typ == MSG:
                self.on_message(json.loads(payload))
            else:
                # keep order between steps: flush when the tuning changes
                key = (typ, payload[1:3])
                if batch and key not in batch:
                    self.on_samples(batch)
                    batch = {}
                batch.setdefault(key, []).append(payload)
        self.on_samples(batch)

    def on_samples(self, batch):
        if not self.grid or self.pending is not None:
            return
        for (typ, _), payloads in batch.items():
            for start, mw in decode(typ, payloads):
                if len(self.steps) > 1:
                    first = span(*self.steps[0], self.driver)[0]
                    if start == first and self.last_start not in (None, first):
                        broadcast(self.clients, self.grid.frame(True))
                        self.grid.clear()
                    self.last_start = start
                self.grid.add(start, mw)

    async def session(self):
        script = "\n".join(l for l in (HERE / "agent.uc").read_text().splitlines()
                           if not l.startswith("//")).encode() + b"\n"
        cmd = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
               "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3"]
        if self.args.jump:
            cmd += ["-J", self.args.jump]
        remote = f"head -c {len(script)} > /tmp/fft-agent.uc && exec ucode /tmp/fft-agent.uc"
        proc = await asyncio.create_subprocess_exec(
            *cmd, "--", self.args.host, "sh -c " + shlex.quote(remote),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        errors = []

        async def read_stderr():
            async for line in proc.stderr:
                errors.append(line.decode(errors="replace").strip())
                del errors[:-5]

        async def send(cmd):
            proc.stdin.write(json.dumps(cmd).encode() + b"\n")
            await proc.stdin.drain()

        proc.stdin.write(script)
        parser = Parser()
        async with Background(read_stderr(), self.controller(send)) as bg:
            try:
                while data := await asyncio.wait_for(proc.stdout.read(65536), 25):
                    self.on_data(parser.feed(data))
                    bg.check()
                raise RuntimeError("; ".join(errors) or "SSH connection closed")
            finally:
                proc.stdin.close()  # EOF makes the agent restore the radio
                try:
                    await asyncio.wait_for(proc.wait(), 4)
                except TimeoutError:
                    proc.kill()

    async def demo(self):
        async def send(cmd):
            nonlocal steps
            steps = cmd.get("steps", [])
            self.pending = None
        steps, i = [], 0
        parser = Parser()
        freqs = [*range(2412, 2463, 5), *range(5180, 5321, 20), *range(5500, 5701, 20),
                 *range(5745, 5826, 20)]
        self.on_message({"model": "Simulated AP",
                         "phys": [{"name": n, "driver": d, "freqs": freqs, "vht": d == "ath10k", "spectral": True}
                                  for n, d in (("phy0", "ath9k"), ("phy1", "ath10k"))]})
        async with Background(self.controller(send)) as bg:
            while True:
                await asyncio.sleep(0.04)
                bg.check()
                if steps:
                    i += 1
                    self.on_data(parser.feed(demo_samples(*steps[i // 2 % len(steps)], 30, self.driver)))

    async def run(self):
        while True:
            self.pending = None
            try:
                await (self.demo() if self.args.demo else self.session())
            except (RuntimeError, OSError, TimeoutError) as e:
                self.status.update(connected=False, error=str(e) or "AP stopped responding")
                self.grid, self.steps = None, []
                print("AP:", self.status["error"], "- retrying in 5 s", flush=True)
                self.publish()
            await asyncio.sleep(5)


class Background:
    """Runs helper tasks alongside a block and surfaces their exceptions."""

    def __init__(self, *coros):
        self.coros = coros

    async def __aenter__(self):
        self.tasks = [asyncio.create_task(c) for c in self.coros]
        return self

    def check(self):
        for t in self.tasks:
            if t.done() and t.exception():
                raise t.exception()

    async def __aexit__(self, *exc):
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


def encode(freq, width, dbm, driver="ath9k"):
    """Builds a driver-format sample from per-bin dBm (demo source and tests)."""
    mw = 10 ** (np.asarray(dbm) / 10)
    mag = np.sqrt(mw / mw.max()) * 255
    exp = 0
    data = np.clip(np.round(mag), 0, 255).astype("u1")
    noise = -95
    rssi = lambda p: int(np.clip(round(10 * np.log10(p.sum()) - noise), -128, 127))
    if driver == "ath10k":
        rec = np.zeros((), np.dtype([("h", ATH10K), ("data", "u1", len(data))]))
        rec["data"] = data
        h = rec["h"]
        h["width"] = round(len(data) * DF[driver])
        h["freq"] = round(span(freq, width, driver)[0] + h["width"] / 2)
        h["noise"], h["rssi"], h["max_mag"] = noise, rssi(mw), 255
        typ = 3
    elif width == "HT20":
        rec = np.array((exp, freq, rssi(mw), noise, 255, 0, 0, 0, data), HT20)
        typ = 1
    else:
        rec = np.array((3 if width == "HT40+" else 2, freq, (rssi(mw[:64]), rssi(mw[64:])), 0,
                        (noise, noise), (255, 255), (0, 0), (0, 0), exp, data), HT40)
        typ = 2
    return struct.pack(">BH", typ, rec.nbytes) + rec.tobytes()


def demo_samples(freq, width, count, driver):
    start, n = span(freq, width, driver)
    f = start + np.arange(n) * DF[driver]
    out = []
    for _ in range(count):
        p = np.random.exponential(10 ** (-113 / 10), n)
        for centre, half, level, duty in ((2437, 8.3, -68, .3), (2462, 8.3, -80, .2),
                                          (5180, 8.3, -72, .3), (5230, 18, -78, .25),
                                          (5785, 8.3, -75, .3)):
            if random.random() < duty:
                p += np.where(abs(f - centre) < half, np.random.exponential(10 ** (level / 10), n), 0)
        p += 10 ** (-85 / 10) * np.exp(-((f - 5186) / .3) ** 2)
        hop = 2402 + random.randrange(79)
        p += 10 ** (-70 / 10) * np.exp(-((f - hop) / .5) ** 2)
        out.append(encode(freq, width, 10 * np.log10(p), driver))
    return b"".join(out)


def http(connection, request):
    if request.path == "/ws":
        return None
    if request.path != "/":
        return connection.respond(404, "not found\n")
    body = (HERE / "static/index.html").read_bytes()
    return Response(200, "OK", Headers({"Content-Type": "text/html; charset=utf-8",
                                        "Content-Length": str(len(body)),
                                        "Cache-Control": "no-store", "Connection": "close"}), body)


async def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("host", nargs="?", help="AP to SSH into, e.g. root@192.168.1.1")
    ap.add_argument("-J", "--jump", help="SSH jump host")
    ap.add_argument("-p", "--port", type=int, default=8073)
    ap.add_argument("--demo", action="store_true", help="simulated signals, no AP needed")
    args = ap.parse_args()
    if not args.demo and not args.host:
        ap.error("give the AP's SSH address, or --demo")
    hub = Hub(args)
    origins = [f"http://{h}:{args.port}" for h in ("127.0.0.1", "localhost")]
    async with serve(hub.client, "127.0.0.1", args.port, process_request=http, origins=origins,
                     compression=None):
        print(f"Open {origins[0]}/", flush=True)
        async with asyncio.TaskGroup() as tg:
            tg.create_task(hub.run())
            tg.create_task(hub.framer())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
