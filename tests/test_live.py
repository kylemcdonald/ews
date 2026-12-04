"""The live forecast: levels, calibration, and an end-to-end run on a state DB built from the series."""
import math
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest

ROOT_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT_DIR / "model"), str(ROOT_DIR / "research")]
import live  # noqa: E402
from benchmark import state_from_series  # noqa: E402

COHORT = "test_cohort"  # not the business-jet cohort, so the fit is the quick single-record one


class LevelTest(unittest.TestCase):
    def test_level_is_capped_and_needs_the_full_threshold(self):
        self.assertEqual(live.emergency_level(-50, 100), 1)
        self.assertEqual(live.emergency_level(0, 100), 1)
        self.assertEqual(live.emergency_level(49, 100), 2)
        self.assertEqual(live.emergency_level(99.9, 100), 4)
        self.assertEqual(live.emergency_level(100, 100), 5)
        self.assertEqual(live.emergency_level(10_000, 100), 5)
        self.assertEqual(live.level_score(10_000, 100), 5)

    def test_no_threshold_means_no_alarm(self):
        for threshold in (None, 0, -5):
            self.assertEqual(live.emergency_level(1e9, threshold), 1)
            self.assertEqual(live.alert_level(1e9, threshold), "normal")

    def test_threshold_is_the_largest_excess_of_the_days_before_today(self):
        days = ["2026-01-01"] * 3 + ["2026-01-02"] * 2 + ["2026-01-03"] * 2
        excess = [1, 300, -2, 120.4, 3, 6, -4]
        self.assertEqual(live.calibrate_threshold(days, excess), 300)
        self.assertEqual(live.calibrate_threshold(days, excess, today="2026-01-03"), 300)
        # today's own readings never set the threshold they are compared with
        self.assertEqual(live.calibrate_threshold(days, excess, today="2026-01-01"), 120.4)
        self.assertIsNone(live.calibrate_threshold(["2026-01-01"], [500], today="2026-01-01"))
        self.assertIsNone(live.calibrate_threshold([], []))
        # the day that set it is the only one that reached level 5
        self.assertEqual(live.emergency_level(300, 300), 5)
        self.assertEqual(live.emergency_level(120.4, 300), 2)

    def test_threshold_never_falls_below_a_few_typical_errors(self):
        days = [f"2026-01-{d:02d}" for d in range(1, 11)]
        self.assertEqual(live.calibrate_threshold(days, [30, -30] * 5), 4 * 30)

    def test_archive_runs(self):
        self.assertEqual(live.runs([1, 1, 2, 1]), [[1, 2], [2, 1], [1, 1]])


class EndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "state.sqlite")
        cls.con = state_from_series(cls.db, end="2024-05-10", cohort=COHORT)
        cls.fitted = []
        cls.snapshot, cls.signal = live.build(cls.con, COHORT, "main", log=cls.fitted.append)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        cls.tmp.cleanup()

    def test_each_month_is_fitted_once_and_saved(self):
        self.assertEqual(len(self.fitted), 6)  # December 2023 to May 2024
        again = []
        snapshot, signal = live.build(self.con, COHORT, "main", log=again.append)
        self.assertEqual(again, [])
        self.assertEqual(snapshot["trends"], self.snapshot["trends"])
        self.assertEqual(signal["expected"], self.signal["expected"])

    def test_a_new_month_is_fitted_from_the_month_before(self):
        con = sqlite3.connect(":memory:")
        self.con.backup(con)
        newest = con.execute("SELECT MAX(origin) FROM model_fits").fetchone()[0]
        con.execute("DELETE FROM model_fits WHERE origin = ?", (newest,))
        fitted = []
        _, signal = live.build(con, COHORT, "main", log=fitted.append)
        self.assertEqual(len(fitted), 1)
        self.assertAlmostEqual(signal["expected"] / self.signal["expected"], 1, places=2)
        con.close()

    def test_forecast_is_close_to_the_counts(self):
        # the newest month, forecast from six months of history
        archive = self.snapshot["trends"]["archive"]
        pairs = [(c, p) for c, p in zip(archive["c"][-48 * 9:], archive["p"][-48 * 9:]) if c > 0]
        wape = sum(abs(c - p) for c, p in pairs) / sum(c for c, _ in pairs)
        self.assertLess(wape, 0.15)

    def test_snapshot_and_signal_agree(self):
        composite = self.snapshot["signals"]["composite"]
        self.assertTrue(self.signal["ready"])
        self.assertEqual(self.signal["level"], composite["emergencyLevel"])
        self.assertEqual(self.signal["threshold"], composite["alarmExcessThreshold"])
        self.assertEqual(self.signal["count"], composite["actualConcurrentCount"])
        self.assertAlmostEqual(self.signal["excess"], composite["divergence"], places=2)
        self.assertEqual(self.signal["level"], live.emergency_level(self.signal["excess"], self.signal["threshold"]))
        self.assertEqual(self.signal["sampledAt"], self.snapshot["current"]["asOf"])

    def test_a_surge_reaches_level_five_without_moving_the_forecast(self):
        con = sqlite3.connect(":memory:")
        self.con.backup(con)
        last = con.execute("SELECT MAX(sampled_at) FROM concurrent_metrics").fetchone()[0]
        before = self.signal
        surge = int(before["expected"] + before["threshold"] + 25)
        con.execute("UPDATE concurrent_metrics SET concurrent_count = ? WHERE sampled_at = ?", (surge, last))
        fitted = []
        _, signal = live.build(con, COHORT, "main", log=fitted.append)
        self.assertEqual(fitted, [])  # the month's forecast was made before the surge and stays put
        self.assertEqual(signal["expected"], before["expected"])
        self.assertEqual(signal["level"], 5)
        self.assertGreaterEqual(signal["excess"], signal["threshold"])
        self.assertEqual(signal["threshold"], before["threshold"])  # the surge does not raise its own bar
        con.close()

    def test_too_little_history_is_never_an_alarm(self):
        con = sqlite3.connect(":memory:")
        self.con.backup(con)
        con.execute("DELETE FROM concurrent_metrics WHERE sampled_at >= '2023-11-10'")
        con.execute("DELETE FROM model_fits")
        last = con.execute("SELECT MAX(sampled_at) FROM concurrent_metrics").fetchone()[0]
        con.execute("UPDATE meta SET value = ? WHERE key = 'heatmap_sampled_at'", (last,))
        con.execute("UPDATE concurrent_metrics SET concurrent_count = 99999 WHERE sampled_at = ?", (last,))
        snapshot, signal = live.build(con, COHORT, "main", log=lambda m: None)
        self.assertFalse(signal["ready"])
        self.assertEqual(signal["level"], 1)
        self.assertEqual(snapshot["signals"]["composite"]["emergencyLevel"], 1)
        con.close()

    def test_output_is_strict_json(self):
        import json
        json.dumps(self.snapshot, allow_nan=False)
        json.dumps(self.signal, allow_nan=False)
        self.assertFalse(any(isinstance(v, float) and math.isnan(v) for v in self.snapshot["trends"]["archive"]["p"]))


if __name__ == "__main__":
    unittest.main()
