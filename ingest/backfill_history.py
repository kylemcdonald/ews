#!/usr/bin/env python3

import argparse
import datetime as dt
import json
import pathlib
import sqlite3
import sys
from concurrent.futures import ProcessPoolExecutor
from parse_heatmap import parse_airborne_hexes
from db_migrations import migrate_schema
from heatmap_source import archive_path_for, fetch_heatmap, url_for as source_url_for


ROOT_DIR = pathlib.Path(__file__).resolve().parents[1]
DATA_DIR = ROOT_DIR / "data"
CONFIG_DIR = ROOT_DIR / "config"
DB_PATH = DATA_DIR / "ews-main.sqlite"
SCHEMA_PATH = ROOT_DIR / "schema.sql"
CACHE_DIR = DATA_DIR / "cache" / "heatmaps"


def parse_args():
    parser = argparse.ArgumentParser(description="Backfill adsb.fi heatmap data into SQLite.")
    parser.add_argument(
        "--watchlist",
        help="Optional path to watchlist JSON file. If omitted, tracked aircraft are loaded from SQLite.",
    )
    parser.add_argument("--db", default=str(DB_PATH), help="SQLite database path.")
    parser.add_argument("--start-date", help="Inclusive start date in YYYY-MM-DD.")
    parser.add_argument("--end-date", help="Exclusive end date in YYYY-MM-DD.")
    parser.add_argument("--days", type=int, default=365, help="Number of trailing days to backfill when start/end are omitted.")
    parser.add_argument("--relative-days", type=int, help="Backfill the last N complete UTC days.")
    parser.add_argument("--skip-download", action="store_true", help="Use cached heatmaps only.")
    parser.add_argument("--keep-cache", action="store_true", help="Keep downloaded heatmap files after parsing.")
    parser.add_argument("--rate-limit-seconds", type=float, default=1.0, help="Delay between download requests (adsb.fi allows 1 per second).")
    parser.add_argument(
        "--heatmap-root",
        help="Read heatmaps from a local adsb.fi mirror (YYYY/MM/DD/heatmap/NN.bin.ttf) instead of downloading.",
    )
    parser.add_argument("--workers", type=int, default=1, help="Parallel parser processes for --heatmap-root.")
    return parser.parse_args()


def ensure_directories():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)


def load_watchlist(path):
    watchlist_path = pathlib.Path(path)
    if not watchlist_path.exists():
        raise FileNotFoundError(
            f"Watchlist not found at {watchlist_path}. Copy {CONFIG_DIR / 'watchlist.example.json'} first."
        )

    entries = json.loads(watchlist_path.read_text("utf8"))
    if not isinstance(entries, list):
        raise ValueError("Watchlist JSON must be an array.")

    normalized = []
    for index, entry in enumerate(entries):
        hex_value = str(entry.get("hex", "")).strip().lower().replace("0x", "").replace("~", "")
        if len(hex_value) != 6 or any(char not in "0123456789abcdef" for char in hex_value):
            raise ValueError(f"Watchlist entry {index + 1} has an invalid hex code: {entry.get('hex')}")
        normalized.append(
            {
                "hex": hex_value,
                "registration": str(entry.get("registration", "")).strip().upper() or None,
                "label": str(entry.get("label", "")).strip() or None,
                "source": "local_watchlist",
                "notes": str(entry.get("notes", "")).strip() or None,
            }
        )

    return normalized


def determine_date_range(args):
    today = dt.datetime.now(dt.timezone.utc).date()

    if args.start_date and args.end_date:
        start_date = dt.date.fromisoformat(args.start_date)
        end_date = dt.date.fromisoformat(args.end_date)
        return start_date, end_date

    if args.relative_days is not None:
        end_date = today
        start_date = end_date - dt.timedelta(days=args.relative_days)
        return start_date, end_date

    end_date = today
    start_date = end_date - dt.timedelta(days=args.days)
    return start_date, end_date


def open_db(path):
    pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA_PATH.read_text("utf8"))
    migrate_schema(connection)
    return connection


def load_tracking_entries_from_db(connection):
    rows = connection.execute(
        """
        SELECT hex, registration, label, source, notes
        FROM tracked_aircraft
        WHERE source != 'demo'
        ORDER BY hex ASC
        """
    ).fetchall()

    return [dict(row) for row in rows]


def upsert_watchlist(connection, entries):
    connection.executemany(
        """
        INSERT INTO tracked_aircraft (hex, registration, label, source, notes)
        VALUES (:hex, :registration, :label, :source, :notes)
        ON CONFLICT(hex) DO UPDATE SET
          registration = excluded.registration,
          label = excluded.label,
          source = excluded.source,
          notes = excluded.notes
        """,
        entries,
    )


def purge_demo_state(connection):
    deleted = connection.execute("DELETE FROM tracked_aircraft WHERE source = 'demo'").rowcount
    connection.execute("DELETE FROM observations WHERE source = 'demo'")
    connection.execute("DELETE FROM live_snapshot WHERE source = 'demo'")

    if deleted:
        connection.execute("DELETE FROM concurrent_metrics")
        connection.execute("DELETE FROM daily_metrics")


def cache_path_for(date_value, index):
    return CACHE_DIR / f"{date_value.year:04d}" / f"{date_value.month:02d}" / f"{date_value.day:02d}" / f"{index:02d}.bin.ttf"


def heatmap_url_for(date_value, index):
    return source_url_for(date_value, index)


def download_heatmap(date_value, index, destination, rate_limit_seconds, timeout_seconds=120, max_retries=4):
    result = fetch_heatmap(
        date_value,
        destination,
        timeout_seconds=timeout_seconds,
        rate_limit_seconds=rate_limit_seconds,
        max_retries=max_retries,
        index=index,
    )
    if result.available:
        return True
    return False


def summarize_heatmap_file(path, tracked_hexes):
    """Return (sampled_at, airborne tracked hexes) for one half-hour file.

    This is the same measurement the live refresh stores: every tracked aircraft
    with an airborne position anywhere in the file, stamped with the newest
    slice's time.
    """
    return parse_airborne_hexes(str(path), tracked_hexes)


def iter_slots(start_date, end_date):
    for day_offset in range((end_date - start_date).days):
        date_value = start_date + dt.timedelta(days=day_offset)
        for index in range(48):
            yield date_value, index


def clear_metric_range(connection, start_date, end_date):
    range_start_iso = f"{start_date.isoformat()}T00:00:00+00:00"
    range_end_iso = f"{end_date.isoformat()}T00:00:00+00:00"
    connection.execute(
        """
        DELETE FROM observations
        WHERE source = 'heatmap_history'
          AND observed_at >= ?
          AND observed_at < ?
        """,
        (range_start_iso, range_end_iso),
    )
    connection.execute(
        """
        DELETE FROM concurrent_metrics
        WHERE sampled_at >= ?
          AND sampled_at < ?
        """,
        (range_start_iso, range_end_iso),
    )
    connection.execute(
        """
        DELETE FROM daily_metrics
        WHERE day >= ?
          AND day < ?
        """,
        (start_date.isoformat(), end_date.isoformat()),
    )


def write_metrics(connection, start_date, end_date, summaries):
    """Store per-slot counts and daily rollups from (sampled_at, airborne hexes) summaries."""
    concurrent_rows = {}
    days = {}
    for timestamp, airborne_hexes in summaries:
        if not airborne_hexes:
            continue
        concurrent_rows[timestamp.isoformat()] = len(airborne_hexes)
        day = days.setdefault(timestamp.date().isoformat(), {"unique": set(), "peak": 0, "samples": 0})
        day["unique"].update(airborne_hexes)
        day["peak"] = max(day["peak"], len(airborne_hexes))
        day["samples"] += 1

    connection.executemany(
        """
        INSERT INTO concurrent_metrics (sampled_at, concurrent_count)
        VALUES (?, ?)
        ON CONFLICT(sampled_at) DO UPDATE SET
          concurrent_count = excluded.concurrent_count
        """,
        sorted(concurrent_rows.items()),
    )

    final_daily_rows = []
    for offset in range((end_date - start_date).days):
        day_value = (start_date + dt.timedelta(days=offset)).isoformat()
        day = days.get(day_value)
        final_daily_rows.append(
            {
                "day": day_value,
                "unique_airborne_count": len(day["unique"]) if day else 0,
                "peak_concurrent_count": day["peak"] if day else 0,
                "sample_count": day["samples"] if day else 0,
            }
        )

    connection.executemany(
        """
        INSERT INTO daily_metrics (
          day,
          unique_airborne_count,
          peak_concurrent_count,
          sample_count
        ) VALUES (
          :day,
          :unique_airborne_count,
          :peak_concurrent_count,
          :sample_count
        )
        ON CONFLICT(day) DO UPDATE SET
          unique_airborne_count = excluded.unique_airborne_count,
          peak_concurrent_count = excluded.peak_concurrent_count,
          sample_count = excluded.sample_count
        """,
        final_daily_rows,
    )
    return len(concurrent_rows)


_worker_tracked_hexes = frozenset()


def _init_worker(tracked_hexes):
    global _worker_tracked_hexes
    _worker_tracked_hexes = tracked_hexes


def _summarize_archived_slot(path):
    if not path.exists():
        return None
    try:
        return summarize_heatmap_file(path, _worker_tracked_hexes)
    except Exception as error:  # pragma: no cover - defensive parser handling
        print(f"Could not parse {path}: {error}", file=sys.stderr)
        return None


def summarize_archive(heatmap_root, tracked_hexes, start_date, end_date, workers=1):
    paths = [archive_path_for(heatmap_root, date_value, index) for date_value, index in iter_slots(start_date, end_date)]
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers, initializer=_init_worker, initargs=(tracked_hexes,)) as pool:
            results = list(pool.map(_summarize_archived_slot, paths, chunksize=16))
    else:
        _init_worker(tracked_hexes)
        results = [_summarize_archived_slot(path) for path in paths]
    return [result for result in results if result is not None]


def summarize_downloads(tracked_hexes, start_date, end_date, skip_download, rate_limit_seconds, keep_cache):
    summaries = []
    total_files = (end_date - start_date).days * 48
    for processed_files, (date_value, index) in enumerate(iter_slots(start_date, end_date), start=1):
        destination = cache_path_for(date_value, index)
        if not skip_download:
            if not download_heatmap(date_value, index, destination, rate_limit_seconds):
                continue
        elif not destination.exists():
            continue

        try:
            summary = summarize_heatmap_file(destination, tracked_hexes)
        except Exception as error:  # pragma: no cover - defensive parser handling
            print(f"Could not parse {destination}: {error}", file=sys.stderr)
            summary = None
        finally:
            if destination.exists() and not keep_cache and not skip_download:
                destination.unlink()

        if summary is not None:
            summaries.append(summary)
        if processed_files % 48 == 0:
            print(f"Processed {processed_files}/{total_files} heatmap files", file=sys.stderr)
    return summaries


def ingest_metrics(connection, tracked_by_hex, start_date, end_date, args):
    tracked_hexes = frozenset(tracked_by_hex)
    if args.heatmap_root:
        summaries = summarize_archive(args.heatmap_root, tracked_hexes, start_date, end_date, args.workers)
    else:
        summaries = summarize_downloads(
            tracked_hexes, start_date, end_date, args.skip_download, args.rate_limit_seconds, args.keep_cache
        )
    clear_metric_range(connection, start_date, end_date)
    return write_metrics(connection, start_date, end_date, summaries)


def main():
    args = parse_args()
    ensure_directories()
    start_date, end_date = determine_date_range(args)

    if start_date >= end_date:
        raise ValueError("Start date must be before end date.")

    connection = open_db(args.db)
    if args.watchlist:
        tracked_entries = load_watchlist(args.watchlist)
        tracking_mode = "watchlist_file"
    else:
        tracked_entries = load_tracking_entries_from_db(connection)
        tracking_mode = "database"

    if not tracked_entries:
        raise ValueError("No tracked aircraft found. Run `npm run import:faa` first or pass --watchlist.")

    tracked_by_hex = {entry["hex"]: entry for entry in tracked_entries}
    connection.execute(
        """
        INSERT INTO ingestion_runs (run_type, started_at, status, details)
        VALUES (?, ?, ?, ?)
        """,
        ("historical_backfill", dt.datetime.now(dt.timezone.utc).isoformat(), "running", json.dumps({
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "tracked_count": len(tracked_entries),
            "tracking_mode": tracking_mode,
        })),
    )
    run_id = connection.execute("SELECT last_insert_rowid()").fetchone()[0]

    try:
        purge_demo_state(connection)
        if args.watchlist:
            upsert_watchlist(connection, tracked_entries)
        ingest_metrics(connection, tracked_by_hex, start_date, end_date, args)
        connection.execute(
            "UPDATE ingestion_runs SET finished_at = ?, status = ? WHERE id = ?",
            (dt.datetime.now(dt.timezone.utc).isoformat(), "completed", run_id),
        )
        connection.commit()
    except Exception:
        connection.execute(
            "UPDATE ingestion_runs SET finished_at = ?, status = ? WHERE id = ?",
            (dt.datetime.now(dt.timezone.utc).isoformat(), "failed", run_id),
        )
        connection.commit()
        raise
    finally:
        connection.close()


if __name__ == "__main__":
    main()
