import json
import shutil
import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

import spectrum as s


class Test(unittest.TestCase):
    def test_wire_sizes(self):
        self.assertEqual((s.HT20.itemsize + 3, s.HT40.itemsize + 3), (76, 155))
        self.assertEqual(s.ATH10K.itemsize + 3, 29)
        self.assertEqual(s.IQ.itemsize + 3, 28)

    def test_parser_split_and_resync(self):
        one = s.encode(5180, "HT20", np.full(56, -100.0))
        p, got = s.Parser(s.SIZES), []
        stream = one + b"\xff\xff\xff" + one
        for i in range(0, len(stream), 7):
            got += p.feed(stream[i:i + 7])
        self.assertEqual([t for t, _ in got], [1, 1])
        self.assertEqual(p.skipped, 3)

    def tone(self, freq, width, at, driver="ath9k"):
        start, n = s.span(freq, width, driver)
        df = s.DF[driver]
        dbm = np.full(n, -110.0)
        dbm[round((at - start) / df)] = -60
        (typ, payload), = s.Parser(s.SIZES).feed(s.encode(freq, width, dbm, driver))
        (got, mw), = s.decode(typ, [payload])
        i = mw[0].argmax()
        self.assertEqual(got, start)
        self.assertAlmostEqual(got + i * df, at, delta=df / 2)
        self.assertAlmostEqual(10 * np.log10(mw[0, i]), -60, delta=1)

    def test_tone_lands_on_frequency(self):
        self.tone(5180, "HT20", 5185)
        self.tone(5180, "HT40+", 5205)
        self.tone(5200, "HT40-", 5175)
        self.tone(2437, "HT20", 2440, "ath10k")
        self.tone(5200, "HT40-", 5175, "ath10k")
        self.tone(5745, "80MHz", 5800, "ath10k")
        self.tone(5785, "80MHz", 5800, "ath10k")

    def test_ath10k_bin_count_mismatch_keeps_power(self):
        for bins in (64, 128, 256):
            rec = np.zeros((), np.dtype([("h", s.ATH10K), ("data", "u1", bins)]))
            rec["data"] = 50
            h = rec["h"]
            h["width"], h["freq"], h["noise"], h["rssi"] = 44, 5190, -95, 30
            (start, mw), = s.decode(3, [rec.tobytes()])
            self.assertEqual((start, mw.shape), (5168, (1, 128)))
            self.assertAlmostEqual(10 * np.log10(mw.sum()), -65, places=3)

    def iq(self, *args, **head):
        """Has the page's code decode one simulated mt76 record, with header fields replaced as given"""
        np.random.seed(0)  # the record has random phases
        rec = bytearray(s.encode(*args, "mt76"))
        h = np.frombuffer(rec, s.IQ, 1, offset=3)
        for k, v in head.items():
            h[k] = v
        out = subprocess.run(["node", "-e", """
            const fs = require("fs"), rec = fs.readFileSync(0);
            const decode = eval(fs.readFileSync(process.argv[1], "utf8") + ";decodeIq");
            const r = decode(new Uint8Array([0, 0, 0, 0, ...rec]).buffer, 4);
            console.log(JSON.stringify(r && [r.start, r.rows, [...r.sum], [...r.peak]]))""",
                              str(s.HERE / "static/iq.js")], input=rec, capture_output=True, check=True)
        r = json.loads(out.stdout)
        return r and (r[0], r[1], np.array(r[2]) / r[1], np.array(r[3]))

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_iq_tone_lands_on_frequency(self):
        for freq, width, at in ((2437, "HT20", 2440), (2472, "HT40-", 2450), (5180, "HT40+", 5205),
                                (5785, "80MHz", 5800), (5180, "160MHz", 5321.25)):
            start, n = s.span(freq, width, "mt76")
            i = round((at - start) / s.DF["mt76"])
            dbm = np.full(n, -120.0)
            dbm[i] = -60
            got, rows, avg, peak = self.iq(freq, width, dbm)
            self.assertEqual((got, rows, len(avg)), (start, 8192 // n - 1, n))
            self.assertEqual((avg.argmax(), peak.argmax()), (i, i))
            # the window spreads a tone over three bins
            self.assertAlmostEqual(10 * np.log10(avg[i - 1:i + 2].sum()), -60, delta=.2)

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_iq_header(self):
        dbm = np.full(64, -90.0)
        want = self.iq(2437, "HT20", dbm)
        np.testing.assert_array_equal(self.iq(2437, "HT20", dbm, rate=0)[2], want[2])  # old driver
        self.assertEqual(len(self.iq(2437, "HT20", dbm, rate=80)[2]), 64)
        for bad in ({"rate": 10}, {"rate": 50}, {"width": 0}, {"freq": 0}):
            self.assertIsNone(self.iq(2437, "HT20", dbm, **bad), bad)

    def test_iq_resync(self):
        one = s.encode(5180, "80MHz", np.full(256, -100.0), "mt76")
        p, got = s.Parser(s.SIZES), []
        stream = one + one[:1000] + one + one  # the rest of a record is missing
        for i in range(0, len(stream), 32768):
            got += p.feed(stream[i:i + 32768])
        self.assertEqual((got[0][1], got[-1][1]), (one[3:], one[3:]))

    def hub(self, phys):
        hub = s.Hub(SimpleNamespace(demo=False))
        hub.busy = {}
        hub.on_data([(s.MSG, json.dumps({"model": "test", "phys": phys}).encode())])
        return hub

    def test_radios_are_independent(self):
        phy = lambda n: {"name": n, "driver": "ath9k", "vht": False, "spectral": True, "freqs": [2412, 5180, 5200]}
        hub = self.hub([phy("phy0"), phy("phy1")])
        a, b = hub.radios
        self.assertEqual([r.cfg["tune"] for r in hub.radios], ["5180:HT20", "2412:HT20"])
        b.configure({"tune": "5180:HT20"})  # same channel, so only the index tells them apart
        for r in hub.radios:
            self.assertEqual(r.command(True)["phy"], r.name)
        one = s.encode(5180, "HT20", np.full(56, -100.0))
        frame = lambda i, d: bytes([s.DATA]) + (len(d) + 1).to_bytes(2, "big") + bytes([i]) + d
        # samples of both radios split across interleaved chunks
        stream = frame(0, one[:30]) + frame(1, one + one[:9]) + frame(0, one[30:]) + frame(1, one[9:])
        hub.on_data(s.Parser(s.AGENT).feed(stream))
        self.assertEqual((a.grid.samples, b.grid.samples), (1, 2))
        self.assertEqual((a.parser.skipped, b.parser.skipped), (0, 0))
        self.assertEqual(b.grid.frame(1, True)[:4], b"\x01\x00\x01\x00")
        a.configure({"on": False})
        self.assertTrue(a.command(True)["stop"])
        self.assertIsNotNone(b.grid)
        # a busy interface pins only its own radio
        hub.on_message({"busy": {"phy1": {"dev": "wlan1", "freq": 5200, "width": 20, "center": 5200}}})
        self.assertEqual((a.changed, b.changed), (False, True))
        self.assertEqual(b.command(True)["steps"], [[5200, "HT20"]])
        # settings survive a reconnect
        hub.on_message({"model": "test", "phys": [phy("phy0"), phy("phy1")]})
        self.assertEqual([r.cfg["on"] for r in hub.radios], [False, True])

    def test_interface_without_a_channel(self):
        hub = self.hub([{"name": "phy0", "driver": "ath9k", "vht": False, "spectral": True, "freqs": [2412]}])
        r, = hub.radios
        ack = lambda: hub.on_message({"ack": 1})
        hub.on_message({"busy": {"phy0": {"dev": "sta0"}}})
        hub.pending = 1, r
        self.assertTrue(r.command(True)["stop"])
        ack()
        self.assertIn("sta0", r.error)
        hub.on_message({"busy": {"phy0": {"dev": "sta0"}}})
        self.assertFalse(r.changed)
        # connected now
        hub.on_message({"busy": {"phy0": {"dev": "sta0", "freq": 2412, "width": 20, "center": 2412}}})
        self.assertTrue(r.changed)
        hub.pending = 1, r
        self.assertEqual(r.command(True)["steps"], [[2412, "HT20"]])
        ack()
        self.assertIsNone(r.error)
        hub.on_message({"busy": {"phy0": {"dev": "sta0"}}})
        r.configure({"takeover": True})
        self.assertFalse(r.command(True)["follow"])

    def test_radio_without_spectral_support(self):
        phy = lambda n, ok: {"name": n, "driver": "ath9k", "vht": False, "spectral": ok, "freqs": [5180]}
        hub = self.hub([phy("phy0", False), phy("phy1", True)])
        self.assertEqual([r.changed for r in hub.radios], [False, True])
        with self.assertRaises(RuntimeError):
            self.hub([phy("phy0", False)])

    def test_sweeps(self):
        r9 = lambda f: {"driver": "ath9k", "vht": False, "freqs": list(f)}
        f5 = [*range(5180, 5321, 20), *range(5500, 5701, 20), *range(5745, 5826, 20)]
        steps = s.steps_for("sweep5", r9(f5))
        self.assertEqual({x for f, w in steps for x in ((f, f + 20) if w != "HT20" else (f,))}, set(f5))
        self.assertEqual(s.steps_for("sweep2", r9(range(2412, 2463, 5))), [[2412, "HT40+"], [2462, "HT40-"]])
        for bad in ("5180:HT80", "1:HT20", "5180:80MHz", "5180:HT20;reboot"):
            with self.assertRaises(ValueError):
                s.steps_for(bad, r9(f5))
        r10 = {"driver": "ath10k", "vht": True, "freqs": f5}
        self.assertEqual(s.steps_for("sweep5", r10),
                         [[5180, "80MHz"], [5260, "80MHz"], [5500, "80MHz"], [5580, "80MHz"],
                          [5660, "HT40+"], [5700, "HT20"], [5745, "80MHz"], [5825, "HT20"]])
        with self.assertRaises(ValueError):
            s.steps_for("5660:80MHz", r10)

    def test_mt76_settings(self):
        phy = {"name": "phy1", "driver": "mt76", "vht": True, "bw160": True, "spectral": True,
               "freqs": [*range(5180, 5321, 20), *range(5500, 5701, 20)]}
        self.assertEqual(s.steps_for("5180:160MHz", phy), [[5180, "160MHz"]])
        for other in ({"bw160": False}, {"driver": "ath10k"}, {"freqs": phy["freqs"][1:]}):
            with self.assertRaises(ValueError):
                s.steps_for("5180:160MHz", {**phy, **other})
        self.assertEqual(s.steps_for("sweep5", phy), [[5180, "160MHz"], [5500, "160MHz"], [5660, "HT40+"], [5700, "HT20"]])
        hub = self.hub([phy])
        r, = hub.radios
        r.configure({"period": 0})
        self.assertEqual(r.command(True)["period"], 10)
        for width, centre, want in ((160, 5250, "160MHz"), (80, 5210, "80MHz"), (40, 5190, "HT40+"), (20, 5180, "HT20")):
            hub.on_message({"busy": {"phy1": {"dev": "ap0", "freq": 5180, "width": width, "center": centre}}})
            self.assertEqual(r.command(True)["steps"], [[5180, want]])
        one = s.encode(5180, "HT20", np.full(64, -100.0), "mt76")
        with mock.patch.object(s, "broadcast") as sent:
            r.on_data(one[:100])
            r.on_data(one[100:])
        self.assertEqual(sent.call_args_list, [mock.call(hub.clients, b"\x02\0\0\0" + one)])


if __name__ == "__main__":
    unittest.main()
