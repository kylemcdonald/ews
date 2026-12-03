#!/usr/bin/env python3
"""Rebuild half-hour history for the main, military, and untracked DBs from a local adsb.fi mirror.

Each heatmap file is read once and measured for every cohort with the same
functions the live refresh uses, so rebuilt history and new live samples are
directly comparable:

- main / military: unique tracked aircraft airborne anywhere in the file
- untracked: unique airborne non-ICAO (~hex) addresses in the file

Each DB must already contain its cohort (``import_faa_cohort.py`` and
``import_global_cohort.py``).  Existing history inside the date range is
replaced; rows outside it are kept.
"""

import argparse
import datetime as dt
import json
import sys
import time
from concurrent.futures import ProcessPoolExecutor

import backfill_history
import track_non_icao_hex
from heatmap_source import archive_path_for


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--heatmap-root", required=True, help="Local mirror root (YYYY/MM/DD/heatmap/NN.bin.ttf).")
    parser.add_argument("--start-date", required=True, help="Inclusive start date in YYYY-MM-DD.")
    parser.add_argument("--end-date", help="Exclusive end date in YYYY-MM-DD (default: tomorrow UTC).")
    parser.add_argument("--main-db", help="Business-jet state DB.")
    parser.add_argument("--military-db", help="Military state DB.")
    parser.add_argument("--untracked-db", help="Non-ICAO state DB.")
    parser.add_argument("--workers", type=int, default=16, help="Parallel parser processes.")
    return parser.parse_args()


_cohorts = {}


def _init_worker(cohorts):
    global _cohorts
    _cohorts = cohorts


def _summarize_slot(path):
    if not path.exists():
        return None
    try:
        result = {
            name: backfill_history.summarize_heatmap_file(path, tracked_hexes)
            for name, tracked_hexes in _cohorts.items()
            if name != "untracked"
        }
        if "untracked" in _cohorts:
            sampled_at, metric_row = track_non_icao_hex.parse_non_icao_metric_heatmap(path)
            result["untracked"] = metric_row if sampled_at is not None else None
        return result
    except Exception as error:  # pragma: no cover - defensive parser handling
        print(f"Could not parse {path}: {error}", file=sys.stderr, flush=True)
        return None


def load_tracked_hexes(path):
    connection = backfill_history.open_db(path)
    try:
        entries = backfill_history.load_tracking_entries_from_db(connection)
    finally:
        connection.close()
    if not entries:
        raise ValueError(f"No tracked aircraft in {path}. Import the cohort first.")
    return frozenset(entry["hex"] for entry in entries)


def record_run(connection, run_type, details):
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    connection.execute(
        """
        INSERT INTO ingestion_runs (run_type, started_at, finished_at, status, details)
        VALUES (?, ?, ?, 'completed', ?)
        """,
        (run_type, now, now, json.dumps(details, separators=(",", ":"))),
    )


def write_tracked_db(path, summaries, start_date, end_date, details):
    connection = backfill_history.open_db(path)
    try:
        backfill_history.purge_demo_state(connection)
        backfill_history.clear_metric_range(connection, start_date, end_date)
        written = backfill_history.write_metrics(connection, start_date, end_date, summaries)
        record_run(connection, "historical_backfill", {**details, "sample_count": written})
        connection.commit()
    finally:
        connection.close()
    return written


def write_untracked_db(path, metric_rows, start_date, end_date, details):
    range_start_iso = f"{start_date.isoformat()}T00:00:00+00:00"
    range_end_iso = f"{end_date.isoformat()}T00:00:00+00:00"
    connection = track_non_icao_hex.open_db(path)
    try:
        connection.execute(
            "DELETE FROM concurrent_metrics WHERE sampled_at >= ? AND sampled_at < ?",
            (range_start_iso, range_end_iso),
        )
        connection.execute(
            "DELETE FROM non_icao_metrics WHERE sampled_at >= ? AND sampled_at < ?",
            (range_start_iso, range_end_iso),
        )
        for metric_row in metric_rows:
            track_non_icao_hex.insert_non_icao_metric_row(connection, metric_row)
            track_non_icao_hex.upsert_dashboard_concurrent_metric(connection, metric_row)
        record_run(connection, "non_icao_scan", {**details, "sample_count": len(metric_rows)})
        connection.commit()
    finally:
        connection.close()
    return len(metric_rows)


def main():
    args = parse_args()
    start_date = dt.date.fromisoformat(args.start_date)
    end_date = (
        dt.date.fromisoformat(args.end_date)
        if args.end_date
        else dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=1)
    )
    if start_date >= end_date:
        raise ValueError("Start date must be before end date.")

    cohorts = {}
    if args.main_db:
        cohorts["main"] = load_tracked_hexes(args.main_db)
    if args.military_db:
        cohorts["military"] = load_tracked_hexes(args.military_db)
    if args.untracked_db:
        cohorts["untracked"] = None
    if not cohorts:
        raise ValueError("Pass at least one of --main-db, --military-db, --untracked-db.")

    paths = [
        archive_path_for(args.heatmap_root, date_value, index)
        for date_value, index in backfill_history.iter_slots(start_date, end_date)
    ]
    collected = {name: [] for name in cohorts}
    started = time.monotonic()
    parsed = 0
    with ProcessPoolExecutor(max_workers=args.workers, initializer=_init_worker, initargs=(cohorts,)) as pool:
        for position, result in enumerate(pool.map(_summarize_slot, paths, chunksize=8), start=1):
            if result is not None:
                parsed += 1
                for name, value in result.items():
                    if value is not None:
                        collected[name].append(value)
            if position % 480 == 0 or position == len(paths):
                elapsed = time.monotonic() - started
                print(
                    f"{position}/{len(paths)} slots, {parsed} parsed, {elapsed / 60:.1f} min elapsed",
                    file=sys.stderr,
                    flush=True,
                )

    details = {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "heatmap_root": str(args.heatmap_root),
        "provider": "adsbfi",
    }
    summary = {"slots": len(paths), "parsed_files": parsed}
    if "main" in cohorts:
        summary["main"] = write_tracked_db(args.main_db, collected["main"], start_date, end_date, details)
    if "military" in cohorts:
        summary["military"] = write_tracked_db(args.military_db, collected["military"], start_date, end_date, details)
    if "untracked" in cohorts:
        summary["untracked"] = write_untracked_db(args.untracked_db, collected["untracked"], start_date, end_date, details)
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
