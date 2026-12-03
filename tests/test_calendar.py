"""Calendar tables the forecast depends on."""
import datetime as dt
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "model"))
import cal  # noqa: E402
from model import special_day  # noqa: E402


class CalendarTest(unittest.TestCase):
    def test_holiday_tables_reach_past_next_year(self):
        # Extend ROSH_HASHANAH, YOM_KIPPUR and PASSOVER in model/cal.py when this fails.
        horizon = dt.date.today().year + 2
        for table in (cal.ROSH_HASHANAH, cal.YOM_KIPPUR, cal.PASSOVER):
            self.assertGreaterEqual(table[-1].year, horizon)
            self.assertEqual([d.year for d in table], list(range(table[0].year, table[-1].year + 1)))

    def test_yom_kippur_is_nine_days_after_rosh_hashanah(self):
        for rh, yk in zip(cal.ROSH_HASHANAH, cal.YOM_KIPPUR):
            self.assertEqual((yk - rh).days, 9)

    def test_known_dates(self):
        self.assertEqual(cal.easter(2026), dt.date(2026, 4, 5))
        self.assertEqual(cal.us_holidays(2026)["thanksgiving"], dt.date(2026, 11, 26))
        self.assertEqual(special_day(dt.date(2026, 11, 25)), "thanksgiving_eve")
        self.assertEqual(special_day(dt.date(2026, 4, 13)), "masters_mon")
        self.assertEqual(cal.jewish_day(dt.date(2026, 9, 21)), "yk")


if __name__ == "__main__":
    unittest.main()
