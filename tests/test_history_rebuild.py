"""Rebuilt history must measure each slot exactly as the live refresh does.

Every half-hour count is the number of unique aircraft airborne anywhere in the
file, not in its newest slice: readsb does not write every aircraft into every
slice.  These tests pin the rebuild and the live refresh to the same numbers.
"""

import datetime as dt
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "ingest"))
sys.path.insert(0, str(ROOT_DIR / "tests"))

from db_migrations import migrate_schema  # noqa: E402
import update_latest_heatmap  # noqa: E402
from heatmap_source import archive_path_for  # noqa: E402
from parse_heatmap import parse_airborne_hexes  # noqa: E402
from test_live_refresh_coverage import (  # noqa: E402
    ICAO_POINTS,
    NON_ICAO_POINTS,
    TRACKED_HEXES,
    encode_record,
    run_script,
    slot_path,
    write_heatmap,
)

DAY = dt.date(2026, 10, 1)


def slot_slices(slot, airborne):
    """The first ``airborne`` aircraft fly in alternate slices; none is airborne in every one.

    The rest are on the ground throughout, so neither the newest slice nor the
    largest slice gives the half-hour count.
    """
    slices = []
    for position in range(4):
        records = [
            encode_record(point0, altitude_ft=30000 if offset < airborne and offset % 2 == position % 2 else "ground")
            for offset, point0 in enumerate(ICAO_POINTS)
        ]
        records += [encode_record(point0) for offset, point0 in enumerate(NON_ICAO_POINTS[:airborne]) if offset % 2 == position % 2]
        slices.append((slot + dt.timedelta(minutes=28, seconds=30 * position), records))
    return slices


class HistoryRebuildTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.temp_dir.name)
        self.archive = self.root / "archive"
        self.cache = self.root / "cache"
        self.slots = [dt.datetime(DAY.year, DAY.month, DAY.day, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=30 * index) for index in range(48)]
        for index, slot in enumerate(self.slots):
            slices = slot_slices(slot, index % len(TRACKED_HEXES) + 1)
            write_heatmap(archive_path_for(self.archive, slot), slices)
            write_heatmap(slot_path(self.cache, slot), slices)

    def tearDown(self):
        self.temp_dir.cleanup()

    def seed_db(self, name):
        path = self.root / name
        connection = sqlite3.connect(path)
        connection.executescript((ROOT_DIR / "schema.sql").read_text("utf8"))
        connection.executemany(
            "INSERT INTO tracked_aircraft (hex, registration, label, source) VALUES (?, ?, ?, 'test')",
            [(hex_value, hex_value.upper(), hex_value.upper()) for hex_value in TRACKED_HEXES],
        )
        connection.commit()
        connection.close()
        return path

    def counts(self, path):
        connection = sqlite3.connect(path)
        rows = dict(connection.execute("SELECT sampled_at, concurrent_count FROM concurrent_metrics"))
        connection.close()
        return rows

    def test_rebuild_matches_live_refresh(self):
        rebuilt_main = self.seed_db("rebuilt-main.sqlite")
        rebuilt_untracked = self.root / "rebuilt-untracked.sqlite"
        run_script(
            "ingest/rebuild_history.py",
            "--heatmap-root", str(self.archive),
            "--start-date", DAY.isoformat(),
            "--end-date", (DAY + dt.timedelta(days=1)).isoformat(),
            "--main-db", str(rebuilt_main),
            "--untracked-db", str(rebuilt_untracked),
            "--workers", "2",
        )
        rebuilt = self.counts(rebuilt_main)
        self.assertEqual(len(rebuilt), 48)

        for index, slot in enumerate(self.slots):
            sampled_at = (slot + dt.timedelta(minutes=29, seconds=30)).isoformat()
            self.assertEqual(rebuilt[sampled_at], index % len(TRACKED_HEXES) + 1, sampled_at)

        untracked = self.counts(rebuilt_untracked)
        for index, slot in enumerate(self.slots):
            sampled_at = (slot + dt.timedelta(minutes=29, seconds=30)).isoformat()
            self.assertEqual(untracked[sampled_at], min(index % len(TRACKED_HEXES) + 1, len(NON_ICAO_POINTS)), sampled_at)

        live_main = self.seed_db("live-main.sqlite")
        connection = sqlite3.connect(live_main)
        tracked_by_hex = {hex_value: {"registration": hex_value.upper()} for hex_value in TRACKED_HEXES}
        for slot in self.slots:
            path = slot_path(self.cache, slot)
            latest_slice = update_latest_heatmap.parse_latest_slice(path)
            _, half_hour_hexes = parse_airborne_hexes(str(path), TRACKED_HEXES)
            update_latest_heatmap.ingest_slot(connection, tracked_by_hex, latest_slice, half_hour_hexes)
        connection.commit()
        connection.close()
        self.assertEqual(self.counts(live_main), rebuilt)

    def test_backfill_reads_archive(self):
        db_path = self.seed_db("backfill.sqlite")
        completed = subprocess.run(
            [
                sys.executable,
                "ingest/backfill_history.py",
                "--db", str(db_path),
                "--heatmap-root", str(self.archive),
                "--start-date", DAY.isoformat(),
                "--end-date", (DAY + dt.timedelta(days=1)).isoformat(),
            ],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        counts = self.counts(db_path)
        self.assertEqual(len(counts), 48)
        self.assertEqual(max(counts.values()), len(TRACKED_HEXES))


class LegacyNameMigrationTest(unittest.TestCase):
    def test_renames_exchange_era_keys_and_sources(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.executescript((ROOT_DIR / "schema.sql").read_text("utf8"))
        connection.execute("INSERT INTO meta (key, value) VALUES ('adsbx_heatmap_slot_key', '2026-10-01:10')")
        connection.execute(
            "INSERT INTO live_snapshot (hex, observed_at, is_airborne, source) VALUES ('a00001', '2026-10-01T05:29:30+00:00', 1, 'adsbx_heatmap')"
        )
        connection.execute(
            "INSERT INTO observations (observed_at, hex, source) VALUES ('2026-10-01T05:29:30+00:00', 'a00001', 'adsbx_heatmap')"
        )
        migrate_schema(connection)
        self.assertEqual(
            connection.execute("SELECT value FROM meta WHERE key = 'heatmap_slot_key'").fetchone()[0],
            "2026-10-01:10",
        )
        self.assertEqual(connection.execute("SELECT source FROM live_snapshot").fetchone()[0], "heatmap")
        self.assertEqual(connection.execute("SELECT source FROM observations").fetchone()[0], "heatmap")
        self.assertIsNone(connection.execute("SELECT 1 FROM meta WHERE key LIKE 'adsbx%'").fetchone())


class StateDbSizeTest(unittest.TestCase):
    def test_unused_registry_table_is_dropped_and_space_reclaimed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = pathlib.Path(temp_dir) / "state.sqlite"
            connection = sqlite3.connect(path)
            connection.executescript((ROOT_DIR / "schema.sql").read_text("utf8"))
            connection.execute("CREATE TABLE aircraft_metadata (hex TEXT PRIMARY KEY, model TEXT)")
            connection.executemany(
                "INSERT INTO aircraft_metadata VALUES (?, ?)", [(f"{index:06x}", "x" * 400) for index in range(20000)]
            )
            connection.commit()
            before = path.stat().st_size

            migrate_schema(connection)
            connection.close()
            connection = sqlite3.connect(path)
            self.assertIsNone(
                connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'aircraft_metadata'").fetchone()
            )
            connection.close()
            self.assertLess(path.stat().st_size, before / 10)


if __name__ == "__main__":
    unittest.main()
