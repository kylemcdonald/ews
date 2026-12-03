"""Time the live forecast on this machine: a cold start (every monthly fit) and an ordinary run.

usage: uv run python research/benchmark.py [--cohort global_business_jet] [--end 2026-11-01]

Builds a throwaway state DB from the published half-hourly series, so it needs no credentials.
An ordinary half-hourly refresh costs the "warm" time; the "cold" time is paid once after the model
changes, and one month's fit ("month") once a month.
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "model"))
import live  # noqa: E402


def state_from_series(db, csv=ROOT / "series" / "business-jets-half-hourly.csv", start="2023-10-30", end=None,
                      cohort="global_business_jet"):
    """A minimal state DB holding the counts of a series csv, stamped the way ingestion stamps them."""
    con = sqlite3.connect(db)
    con.executescript((ROOT / "schema.sql").read_text("utf8"))
    rows = []
    with open(csv) as handle:
        next(handle)
        for line in handle:
            stamp, total = line.strip().split(",")[:2]
            if stamp[:10] < start or (end and stamp[:10] >= end):
                continue
            at = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")) + dt.timedelta(minutes=29, seconds=30)
            rows.append((at.isoformat(), int(float(total))))
    con.executemany("INSERT OR REPLACE INTO concurrent_metrics (sampled_at, concurrent_count) VALUES (?, ?)", rows)
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('heatmap_sampled_at', ?)", (rows[-1][0],))
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('cohort_source', ?)", (cohort,))
    con.execute("INSERT OR REPLACE INTO tracked_aircraft (hex, source) VALUES ('000000', ?)", (cohort,))
    con.commit()
    return con


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cohort", default="global_business_jet")
    ap.add_argument("--end", default=None, help="drop series rows from this date on")
    a = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        con = state_from_series(os.path.join(tmp, "state.sqlite"), end=a.end, cohort=a.cohort)
        quiet = lambda message: None
        times = {}
        t = time.perf_counter(); live.build(con, a.cohort, "main", log=quiet); times["cold"] = time.perf_counter() - t
        t = time.perf_counter(); snapshot, signal = live.build(con, a.cohort, "main", log=quiet); times["warm"] = time.perf_counter() - t
        newest = con.execute("SELECT MAX(origin) FROM model_fits").fetchone()[0]
        con.execute("DELETE FROM model_fits WHERE origin = ?", (newest,))
        t = time.perf_counter(); live.build(con, a.cohort, "main", log=quiet); times["month"] = time.perf_counter() - t
        fits = con.execute("SELECT COUNT(*), SUM(LENGTH(payload)) FROM model_fits").fetchone()
    print(json.dumps({"cohort": a.cohort, "cpus": os.cpu_count(), "threads": os.environ.get("OMP_NUM_THREADS"),
                      "seconds": {k: round(v, 1) for k, v in times.items()}, "fits": fits[0],
                      "fitBytes": fits[1], "snapshotBytes": len(json.dumps(snapshot)), "signal": signal}))


if __name__ == "__main__":
    main()
