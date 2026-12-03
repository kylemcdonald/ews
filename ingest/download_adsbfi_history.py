#!/usr/bin/env python3
"""Mirror adsb.fi half-hour heatmaps for a date range into a local archive.

Files are stored with the same layout as the server
(``<root>/YYYY/MM/DD/heatmap/NN.bin.ttf``), so the archive can be read by
``backfill_history.py --heatmap-root``.  The download is resumable: valid
files already on disk are skipped, and slots adsb.fi does not have (404) are
recorded in ``<root>/missing.tsv`` so later runs do not retry them unless
``--retry-missing`` is passed.

adsb.fi allows one request per second and temporarily blocks an IP that makes
too many invalid requests (403, 404 and 429 all count).  Every worker shares one
limiter that starts at most ``--requests-per-second`` requests, a 5xx pauses all
workers, and a 403 or 429 stops the run, since retrying would only extend a block.
"""

from __future__ import annotations

import argparse
import datetime as dt
import pathlib
import sys
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor

from heatmap_source import archive_path_for, download_bytes, looks_like_heatmap, url_for, validate_payload


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", required=True, help="Archive root directory.")
    parser.add_argument("--start-date", required=True, help="Inclusive start date in YYYY-MM-DD.")
    parser.add_argument("--end-date", help="Exclusive end date in YYYY-MM-DD (default: tomorrow UTC).")
    parser.add_argument("--workers", type=int, default=4, help="Parallel downloads (they share the request limiter).")
    parser.add_argument("--requests-per-second", type=float, default=1.0, help="Request starts per second across all workers.")
    parser.add_argument("--retry-missing", action="store_true", help="Retry slots previously recorded as 404.")
    parser.add_argument("--timeout", type=int, default=120)
    return parser.parse_args()


class Limiter:
    """Spaces request starts across every worker and holds them all during a pause."""

    def __init__(self, requests_per_second):
        self.lock = threading.Lock()
        self.interval = 1 / requests_per_second
        self.next_start = 0.0
        self.stopped = False

    def acquire(self):
        """Wait for this worker's turn; returns False once the run is stopped."""
        with self.lock:
            if self.stopped:
                return False
            start = max(self.next_start, time.monotonic())
            self.next_start = start + self.interval
        time.sleep(max(0.0, start - time.monotonic()))
        return not self.stopped

    def pause(self, seconds):
        with self.lock:
            self.next_start = max(self.next_start, time.monotonic() + seconds)

    def stop(self):
        with self.lock:
            self.stopped = True


def main():
    args = parse_args()
    root = pathlib.Path(args.root)
    root.mkdir(parents=True, exist_ok=True)
    start = dt.date.fromisoformat(args.start_date)
    end = dt.date.fromisoformat(args.end_date) if args.end_date else dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=1)
    now = dt.datetime.now(dt.timezone.utc)
    missing_path = root / "missing.tsv"
    known_missing = set()
    if missing_path.exists() and not args.retry_missing:
        known_missing = {line.split("\t")[0] for line in missing_path.read_text().splitlines() if line}

    jobs = []
    skipped = 0
    for offset in range((end - start).days):
        day = start + dt.timedelta(days=offset)
        for index in range(48):
            slot_end = dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=30 * (index + 1))
            if slot_end > now:
                continue
            path = archive_path_for(root, day, index)
            key = f"{day.isoformat()}:{index:02d}"
            if key in known_missing or (path.exists() and looks_like_heatmap(path)):
                skipped += 1
                continue
            jobs.append((key, day, index, path))

    total = len(jobs)
    print(f"{total} slots to download, {skipped} already present or known missing", file=sys.stderr, flush=True)
    limiter = Limiter(args.requests_per_second)
    stats_lock = threading.Lock()
    stats = {"done": 0, "bytes": 0, "missing": 0, "failed": 0, "throttled": 0, "blocked": None}
    missing_handle = missing_path.open("a")
    started = time.monotonic()

    def report():
        elapsed = time.monotonic() - started
        rate = stats["bytes"] / max(elapsed, 1e-6) / 1e6
        print(
            f"{stats['done']}/{total} done, {stats['missing']} missing, {stats['failed']} failed, "
            f"{stats['throttled']} throttled, {stats['bytes'] / 1e9:.1f} GB, {rate:.1f} MB/s",
            file=sys.stderr,
            flush=True,
        )

    def work(job):
        key, day, index, path = job
        url = url_for(day, index)
        for attempt in range(1, 9):
            if not limiter.acquire():
                return
            try:
                data = download_bytes(url, args.timeout)
                validate_payload(data)
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix(".ttf.part")
                temporary.write_bytes(data)
                temporary.replace(path)
                with stats_lock:
                    stats["done"] += 1
                    stats["bytes"] += len(data)
                    if stats["done"] % 200 == 0:
                        report()
                return
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    with stats_lock:
                        stats["missing"] += 1
                        missing_handle.write(f"{key}\t404\n")
                        missing_handle.flush()
                    return
                if error.code in (403, 429):
                    with stats_lock:
                        stats["blocked"] = stats["blocked"] or f"{key}: HTTP {error.code}"
                    limiter.stop()
                    return
                if error.code >= 500:
                    retry_after = error.headers.get("Retry-After")
                    delay = float(retry_after) if retry_after and retry_after.isdigit() else min(300, 15 * attempt)
                    with stats_lock:
                        stats["throttled"] += 1
                    print(f"{key}: HTTP {error.code}, pausing {delay:.0f}s", file=sys.stderr, flush=True)
                    limiter.pause(delay)
                    continue
                print(f"{key}: HTTP {error.code}", file=sys.stderr, flush=True)
            except (OSError, ValueError, EOFError) as error:
                print(f"{key}: {error}", file=sys.stderr, flush=True)
            time.sleep(min(60, 2**attempt))
        with stats_lock:
            stats["failed"] += 1

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(work, jobs))
    missing_handle.close()
    report()
    if stats["blocked"]:
        print(f"Stopped after {stats['blocked']}: adsb.fi is rate limiting this IP. Rerun later to resume.", file=sys.stderr)
    return 1 if stats["failed"] or stats["blocked"] else 0


if __name__ == "__main__":
    sys.exit(main())
