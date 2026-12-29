import unittest

import numpy as np

import spectrum as s


class Test(unittest.TestCase):
    def test_wire_sizes(self):
        self.assertEqual((s.HT20.itemsize + 3, s.HT40.itemsize + 3), (76, 155))
        self.assertEqual(s.ATH10K.itemsize + 3, 29)

    def test_parser_split_and_resync(self):
        one = s.encode(5180, "HT20", np.full(56, -100.0))
        p, got = s.Parser(), []
        stream = one + b"\xff\xff\xff" + one + b"\xf0\x00\x02{}"
        for i in range(0, len(stream), 7):
            got += p.feed(stream[i:i + 7])
        self.assertEqual([t for t, _ in got], [1, 1, s.MSG])
        self.assertEqual(p.skipped, 3)

    def tone(self, freq, width, at, driver="ath9k"):
        start, n = s.span(freq, width, driver)
        df = s.DF[driver]
        dbm = np.full(n, -110.0)
        dbm[round((at - start) / df)] = -60
        (typ, payload), = s.Parser().feed(s.encode(freq, width, dbm, driver))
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


if __name__ == "__main__":
    unittest.main()
