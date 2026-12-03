"""Add adsb.fi half-hours to business-jets-half-hourly.csv straight from heatmap files.

usage: uv run python research/build_adsbfi_series.py --start 2023-01-29 --end 2023-10-30 --root DIR [--root DIR ...]

A half-hour's count is the number of tracked business jets airborne anywhere in its heatmap file,
measured by the ingestion parser (ingest/) with the tracked cohort, so new rows match the live pipeline.
Roots are searched in order, in either mirror layout (YYYY/MM/DD/heatmap/NN.bin.ttf or
YYYY/MM/DD/NN.bin.ttf). Only files from adsb.fi belong here: adsbx-proxy's cache is adsb.fi only
from 2026-10-28T14:00Z. Existing rows are kept unless --replace is passed; --check only compares.
"""
import argparse
import datetime as dt
import os
import sqlite3
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from urllib.parse import quote

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ingest"))
COHORT_DB = str(ROOT / "data" / "ews-main.sqlite")  # a state DB holding the tracked cohort
CSV = ROOT / "series" / "business-jets-half-hourly.csv"
_hexes = None


def cohort(db):
    c = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
    return frozenset(r[0] for r in c.execute("SELECT hex FROM tracked_aircraft WHERE source != 'demo'"))


def init(hexes):
    global _hexes
    _hexes = hexes


def count(job):
    from backfill_history import summarize_heatmap_file
    slot, path = job
    try:
        _, seen = summarize_heatmap_file(path, _hexes)
    except Exception as e:
        print(f"{path}: {e}", file=sys.stderr, flush=True)
        return slot, None
    return slot, len(seen)


def find(roots, day, n):
    for r in roots:
        base = Path(r) / f"{day:%Y/%m/%d}"
        for p in (base / "heatmap" / f"{n:02d}.bin.ttf", base / f"{n:02d}.bin.ttf"):
            if p.exists():
                return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True, help="first day, inclusive")
    ap.add_argument("--end", required=True, help="last day, exclusive")
    ap.add_argument("--root", action="append", required=True)
    ap.add_argument("--db", default=COHORT_DB)
    ap.add_argument("--csv", default=str(CSV))
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--replace", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    start, end = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
    jobs, absent = [], 0
    for k in range((end - start).days):
        day = start + dt.timedelta(k)
        for n in range(48):
            slot = pd.Timestamp(day, tz="UTC") + pd.Timedelta(minutes=30 * n)
            p = find(a.root, day, n)
            if p:
                jobs.append((slot, p))
            elif slot + pd.Timedelta(minutes=30) < pd.Timestamp.now(tz="UTC"):
                absent += 1
    print(f"{len(jobs)} files, {absent} past slots without a file", flush=True)
    with ProcessPoolExecutor(a.workers, initializer=init, initargs=(cohort(a.db),)) as ex:
        got = dict(r for r in ex.map(count, jobs, chunksize=4) if r[1] is not None)
    new = pd.Series(got, name="total").sort_index()
    new.index.name = "datetime"
    old = pd.read_csv(a.csv, parse_dates=["datetime"]).set_index("datetime")["total"]
    both = pd.concat([old, new], axis=1, keys=["old", "new"], join="inner")
    print(f"overlap with csv: {len(both)} rows, {(both.old != both.new).sum()} differ")
    if len(both):
        print(both[both.old != both.new].head(10))
    if a.check:
        return
    out = pd.concat([old, new]) if a.replace else pd.concat([new, old])
    out = out[~out.index.duplicated(keep="last")].sort_index().astype(int)
    out.to_csv(a.csv, date_format="%Y-%m-%dT%H:%M:%SZ", lineterminator="\r\n")  # the csv ews exported is CRLF
    print(f"wrote {a.csv}: {len(out)} rows, {out.index[0]} to {out.index[-1]}")
    base = os.environ.get("AGENT_FILES_URL")
    if base:
        print(f"{base}/#{quote(str(Path(a.csv).resolve()))}")


if __name__ == "__main__":
    main()
