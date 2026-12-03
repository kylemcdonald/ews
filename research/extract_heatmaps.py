"""Extract per-jet positions and coverage counts from the adsb.fi heatmap mirror.

usage: uv run python research/extract_heatmaps.py [--root DIR] [--start 2023-01-29] [--end 2026-11-10] [--workers 12]

One pass over the half-hourly heatmap files, so later splits (region, aircraft type, airport group)
never need the 490 GB mirror again. Writes one parquet pair per month to data/heatmaps/ (resumable):

  jets-YYYY-MM.parquet   one row per tracked business jet airborne in a half-hour, the same set
                         ../ews counts: slot (UTC), hex, first/last/mean position, position count,
                         min/max altitude, first/last seconds into the half-hour.
  cells-YYYY-MM.parquet  per half-hour and 10-degree cell (by each aircraft's first airborne
                         position): unique airborne aircraft, airliners, business jets, positions.
  slices-YYYY-MM.parquet per half-hour: slice count, first/last slice time, slice sizes. A short
                         or missing stretch of slices is an aggregator outage.
"""
import argparse
import datetime as dt
import os
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from urllib.parse import quote

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "heatmaps"
META_DB = str(ROOT / "data" / "ews-main.sqlite")
MARKER = 0x0E7F7C9D
GROUND = -123 & 0xFFFF

_jets = _airl = None


def cohorts(db):
    c = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)
    jets = np.array(sorted(int(h, 16) for (h,) in c.execute(
        "SELECT hex FROM tracked_aircraft WHERE source != 'demo'") if not h.startswith("~")), np.uint32)
    airl = np.array(sorted(int(h, 16) for (h,) in c.execute(
        "SELECT hex FROM aircraft_metadata WHERE category IN ('large_airliner','regional_airliner')")
        if not h.startswith("~")), np.uint32)
    return jets, airl


def init(jets, airl):
    global _jets, _airl
    _jets, _airl = jets, airl


def parse(job):
    slot, path = job
    try:
        raw = np.fromfile(path, dtype=np.uint8)
    except OSError as e:
        print(f"{path}: {e}", file=sys.stderr, flush=True)
        return None
    raw = raw[: len(raw) // 4 * 4]
    u = raw.view(np.uint32)
    s = np.flatnonzero(u == MARKER)
    if not len(s):
        return None
    s = s[(s - s[0]) % 4 == 0]
    n = (len(u) - s[0]) // 4
    rec = u[s[0]: s[0] + 4 * n].reshape(-1, 4)
    w = rec[:, 0]
    mk = w == MARKER
    sid = np.cumsum(mk) - 1
    hs = rec[mk]
    st = (hs[:, 2] / 1000 + hs[:, 1].astype(np.float64) * 4294967.296)  # slice times, unix s
    sizes = np.diff(np.r_[np.flatnonzero(mk), len(rec)]) - 1
    t0 = slot.timestamp()
    rel = (st - t0).astype(np.float32)

    lat_i = rec[:, 1].view(np.int32)
    keep = ~mk & ((w & 0x1000000) == 0) & (lat_i <= 1073741824) & ((rec[:, 3] & 0xFFFF) != GROUND)
    h = (w[keep] & 0xFFFFFF).astype(np.uint32)
    lat = lat_i[keep] / 1e6
    lon = rec[keep, 2].view(np.int32) / 1e6
    alt = (rec[keep, 3] & 0xFFFF).astype(np.int32)
    alt = np.where(alt & 0x8000, alt - 0x10000, alt) * 25
    t = rel[sid[keep]]
    ok = (np.abs(lat) <= 90) & (np.abs(lon) <= 180)
    h, lat, lon, alt, t = h[ok], lat[ok], lon[ok], alt[ok], t[ok]

    uh, first, inv = np.unique(h, return_index=True, return_inverse=True)
    m = len(uh)
    last = np.zeros(m, np.int64)
    last[inv] = np.arange(len(h))  # later records overwrite: the last occurrence wins
    cnt = np.bincount(inv, minlength=m)
    flat, flon = lat[first], lon[first]
    cell = (np.clip(((flat + 90) // 10).astype(int), 0, 17) * 36 + np.clip(((flon + 180) // 10).astype(int), 0, 35))
    isj = np.isin(uh, _jets)
    isa = np.isin(uh, _airl)
    ncell = 18 * 36
    cells = pd.DataFrame({
        "cell": np.arange(ncell, dtype=np.int16),
        "all": np.bincount(cell, minlength=ncell),
        "airliner": np.bincount(cell[isa], minlength=ncell),
        "jet": np.bincount(cell[isj], minlength=ncell),
        "pos": np.bincount(cell, weights=cnt, minlength=ncell).astype(np.int64),
    })
    cells = cells[cells["all"] > 0]
    cells.insert(0, "slot", slot)

    j = np.flatnonzero(isj)
    sel = np.isin(inv, j)
    sums_lat = np.bincount(inv[sel], weights=lat[sel], minlength=m)[j]
    sums_lon = np.bincount(inv[sel], weights=lon[sel], minlength=m)[j]
    amin = np.full(m, 1 << 30)
    amax = np.full(m, -(1 << 30))
    np.minimum.at(amin, inv[sel], alt[sel])
    np.maximum.at(amax, inv[sel], alt[sel])
    jets = pd.DataFrame({
        "slot": slot, "hex": uh[j],
        "lat0": flat[j].astype(np.float32), "lon0": flon[j].astype(np.float32),
        "lat1": lat[last[j]].astype(np.float32), "lon1": lon[last[j]].astype(np.float32),
        "lat": (sums_lat / cnt[j]).astype(np.float32), "lon": (sums_lon / cnt[j]).astype(np.float32),
        "npos": cnt[j].astype(np.int32),
        "alt_min": amin[j].astype(np.int32), "alt_max": amax[j].astype(np.int32),
        "t0": t[first[j]], "t1": t[last[j]],
    })
    reg = sizes[1:] if len(sizes) > 1 else sizes
    sl = dict(slot=slot, n_slices=len(st), t_first=float(rel.min()), t_last=float(rel.max()),
              size_max=int(reg.max()), size_med=float(np.median(reg)), size_min=int(reg.min()),
              n_small=int((reg < 0.6 * reg.max()).sum()), n_all=m, n_jet=int(isj.sum()), n_airliner=int(isa.sum()))
    return jets, cells, sl


def find(root, day, n):
    base = Path(root) / f"{day:%Y/%m/%d}"
    for p in (base / "heatmap" / f"{n:02d}.bin.ttf", base / f"{n:02d}.bin.ttf"):
        if p.exists():
            return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", action="append", default=None)
    ap.add_argument("--start", default="2023-01-29")
    ap.add_argument("--end", default=str(dt.date.today()))
    ap.add_argument("--workers", type=int, default=12)
    a = ap.parse_args()
    roots = a.root or [str(ROOT / "data" / "globe_history")]
    OUT.mkdir(parents=True, exist_ok=True)
    jets, airl = cohorts(META_DB)
    print(f"{len(jets)} tracked jets, {len(airl)} airliners", flush=True)
    start, end = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
    months = pd.period_range(start, end - dt.timedelta(1), freq="M")
    t_start = time.time()
    with ProcessPoolExecutor(a.workers, initializer=init, initargs=(jets, airl)) as ex:
        for mo in months:
            tag = f"{mo.year}-{mo.month:02d}"
            if (OUT / f"slices-{tag}.parquet").exists():
                continue
            d0 = max(start, mo.start_time.date())
            d1 = min(end, (mo + 1).start_time.date())
            jobs = []
            for k in range((d1 - d0).days):
                day = d0 + dt.timedelta(k)
                for n in range(48):
                    p = next((q for r in roots if (q := find(r, day, n))), None)
                    if p:
                        jobs.append((pd.Timestamp(day, tz="UTC") + pd.Timedelta(minutes=30 * n), p))
            if not jobs:
                continue
            res = [r for r in ex.map(parse, jobs, chunksize=4) if r is not None]
            pd.concat([r[0] for r in res], ignore_index=True).to_parquet(OUT / f"jets-{tag}.parquet")
            pd.concat([r[1] for r in res], ignore_index=True).to_parquet(OUT / f"cells-{tag}.parquet")
            pd.DataFrame([r[2] for r in res]).to_parquet(OUT / f"slices-{tag}.parquet")
            print(f"{tag}: {len(res)}/{len(jobs)} files, {time.time() - t_start:.0f}s", flush=True)
    base = os.environ.get("AGENT_FILES_URL")
    if base:
        print(f"{base}/#{quote(str(OUT))}")


if __name__ == "__main__":
    main()
