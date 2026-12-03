"""Half-hourly count of business jets in the air, from adsbx-proxy takeoff/landing endpoints.

usage: uv run python research/build_adsbx_series.py [--endpoints data/adsbx_endpoints.parquet]

A flight is a takeoff followed by a landing of the same airframe within MAX_FLIGHT_H hours.
A jet counts in a half-hour slot if any part of a flight overlaps it, the same rule the
adsb.fi series uses ("seen airborne anywhere in the file"), except that a jet counts for the
whole flight, including stretches with no reception (oceans, gaps in coverage).

Unpaired endpoints (a takeoff whose next endpoint is another takeoff, or a landing without a
takeoff before it) are imputed with the median flight duration, so a lost track still counts.

Columns:
  airborne   paired flights + imputed halves of unpaired endpoints
  paired     paired flights only
  takeoffs, landings   endpoints in the slot
The ADS-B Exchange source switched to the adsb.fi mirror at SOURCE_SWITCH; rows from then on are
flagged source=adsbfi.
"""
import argparse
import os
from pathlib import Path
from urllib.parse import quote
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
SLOT = 1800
MAX_FLIGHT_H = 18
MIN_FLIGHT_S = 300
START = pd.Timestamp("2020-05-22", tz="UTC")
SOURCE_SWITCH = pd.Timestamp("2026-10-28T14:00Z")


def flights(e: pd.DataFrame):
    e = e.sort_values(["icao", "ts"], kind="stable")
    icao, ts, land = e.icao.values, e.ts.values, e.landing.values
    same = icao[1:] == icao[:-1]
    dt = ts[1:] - ts[:-1]
    pair = same & (land[:-1] == 0) & (land[1:] == 1) & (dt >= MIN_FLIGHT_S) & (dt <= MAX_FLIGHT_H * 3600)
    i = np.nonzero(pair)[0]
    t0, t1 = ts[i], ts[i + 1]
    used = np.zeros(len(e), bool); used[i] = True; used[i + 1] = True
    lone_to = ts[~used & (land == 0)]
    lone_ld = ts[~used & (land == 1)]
    return t0, t1, lone_to, lone_ld, dict(endpoints=len(e), paired=len(i), lone_takeoffs=len(lone_to),
                                          lone_landings=len(lone_ld))


def slot_counts(t0, t1, n0, n):
    """Number of intervals [t0, t1] overlapping each slot (difference array)."""
    k0 = t0 // SLOT - n0; k1 = t1 // SLOT - n0
    ok = (k1 >= 0) & (k0 < n)
    d = np.zeros(n + 1, np.int64)
    np.add.at(d, np.clip(k0[ok], 0, n), 1)
    np.add.at(d, np.clip(k1[ok] + 1, 0, n), -1)
    return np.cumsum(d)[:n]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoints", default=str(ROOT / "data" / "adsbx_endpoints.parquet"))
    ap.add_argument("--out", default=str(ROOT / "series" / "adsbx-business-jets-half-hourly.csv"))
    a = ap.parse_args()
    e = pd.read_parquet(a.endpoints)
    t0, t1, lto, lld, st = flights(e)
    med = int(np.median(t1 - t0))
    n0 = int(START.timestamp()) // SLOT
    n = int(e.ts.max()) // SLOT - n0 + 1
    paired = slot_counts(t0, t1, n0, n)
    imputed = slot_counts(np.concatenate([lto, lld - med]), np.concatenate([lto + med, lld]), n0, n)
    idx = pd.date_range(START, periods=n, freq="30min")
    tk = np.bincount(np.clip(e.ts.values[e.landing.values == 0] // SLOT - n0, 0, n - 1), minlength=n)
    ld = np.bincount(np.clip(e.ts.values[e.landing.values == 1] // SLOT - n0, 0, n - 1), minlength=n)
    out = pd.DataFrame({"airborne": paired + imputed, "paired": paired, "takeoffs": tk, "landings": ld,
                        "source": np.where(idx >= SOURCE_SWITCH, "adsbfi", "adsbx")}, index=idx)
    out.index.name = "datetime"
    # the last slot is still being written
    out = out.iloc[:-1]
    out.to_csv(a.out, date_format="%Y-%m-%dT%H:%M:%SZ")
    print({**st, "median_flight_min": med / 60, "rows": len(out)})
    print("wrote", a.out)
    base = os.environ.get("AGENT_FILES_URL")
    if base:
        print(f"{base}/#{quote(str(Path(a.out).resolve()))}")


if __name__ == "__main__":
    main()
