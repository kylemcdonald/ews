"""Regional business-jet, airliner and other-aircraft counts, and same-half-hour traffic covariates.

usage: uv run python research/regions.py   (data/heatmaps from extract_heatmaps.py -> regions-half-hourly.csv)

Regions are unions of 10-degree cells, assigned by each aircraft's first airborne position in the
half-hour, so every count splits the same way and the regions sum to the adsb.fi total. Columns are
<kind>_<region> for kind in jet (the tracked cohort), airliner (large and regional airliners) and
other (every other airborne ICAO aircraft: mostly general aviation, helicopters, military).
"""
import glob
import os
from functools import lru_cache
from urllib.parse import quote

import numpy as np
import pandas as pd

from model import ROOT

HM = ROOT / "data" / "heatmaps"
CSV = ROOT / "series" / "regions-half-hourly.csv"
# (name, lat_lo, lat_hi, lon_lo, lon_hi); first match wins, everything else is "other"
REGIONS = [
    ("us_east", 20, 50, -90, -60),
    ("us_central", 20, 50, -110, -90),
    ("us_west", 20, 50, -130, -110),
    ("europe", 30, 70, -20, 40),
]
NAMES = [r[0] for r in REGIONS] + ["other"]
KINDS = ["jet", "airliner", "other"]
TZ = dict(us_east="America/New_York", us_central="America/Chicago", us_west="America/Los_Angeles",
          europe="Europe/Paris", other="America/New_York")


def cell_region():
    lat = (np.arange(18 * 36) // 36) * 10 - 90
    lon = (np.arange(18 * 36) % 36) * 10 - 180
    out = np.full(18 * 36, len(REGIONS))
    for i, (_, a, b, c, d) in reversed(list(enumerate(REGIONS))):
        out[(lat >= a) & (lat < b) & (lon >= c) & (lon < d)] = i
    return out


def build():
    c = pd.concat([pd.read_parquet(p) for p in sorted(glob.glob(str(HM / "cells-*.parquet")))])
    c["region"] = np.array(NAMES)[cell_region()[c["cell"].values]]
    c["other"] = c["all"] - c["jet"] - c["airliner"]
    g = c.groupby(["slot", "region"])[KINDS].sum().unstack("region").fillna(0).astype(int).sort_index()
    g.columns = [f"{k}_{r}" for k, r in g.columns]
    g = g[[f"{k}_{r}" for k in KINDS for r in NAMES]]
    g.index = pd.DatetimeIndex(g.index).strftime("%Y-%m-%dT%H:%M:%SZ")
    g.index.name = "datetime"
    g.to_csv(CSV)
    print("wrote", CSV, len(g), "rows")
    base = os.environ.get("AGENT_FILES_URL")
    if base:
        print(f"{base}/#{quote(str(CSV))}")


@lru_cache(None)
def load():
    d = pd.read_csv(CSV, parse_dates=["datetime"]).set_index("datetime")
    return d.reindex(pd.date_range(d.index[0], d.index[-1], freq="30min"))


def lag_local(s: pd.Series, days: int, tz: str):
    """s at the same local wall-clock time `days` days earlier (DST-aware)."""
    wall = s.index.tz_convert(tz).tz_localize(None) - pd.Timedelta(days=days)
    src = wall.tz_localize(tz, ambiguous=False, nonexistent="shift_forward").tz_convert("UTC")
    return pd.Series(s.reindex(src).values, index=s.index)


def causal_z(a: pd.Series, weeks=4, tz="America/New_York"):
    """log(a) minus its median at the same local half-hour of the week over the previous `weeks` weeks."""
    la = np.log(a.clip(lower=1))
    lag = pd.concat([lag_local(la, 7 * k, tz) for k in range(1, weeks + 1)], axis=1)
    return la - lag.median(axis=1)


COV_COLS = [f"cov_{k}_{r}" for k in ("airliner", "other") for r in NAMES]


def add_coverage(fj: pd.DataFrame, kinds=("airliner", "other"), weeks=4, clip=1.0):
    """Add cov_<kind>_<region> columns to a joint frame: how far the region's airliner / other traffic
    in this half-hour is from its usual level (causal_z: past weeks only, so a live system has it
    too), times the region's share of the business jets in the air. Coverage gaps and weather or ATC
    disruptions move all traffic together. ADS-B Exchange rows and future rows get 0."""
    d = load()
    jet = d[[f"jet_{r}" for r in NAMES]]
    share = jet.div(jet.sum(axis=1), axis=0)
    fj = fj.copy()
    fi = fj["src"].values == 0
    for k in kinds:
        for r in NAMES:
            v = causal_z(d[f"{k}_{r}"], weeks, TZ[r]).clip(-clip, clip) * share[f"jet_{r}"]
            col = np.zeros(len(fj))
            col[fi] = v.reindex(fj.index[fi]).fillna(0).values
            fj[f"cov_{k}_{r}"] = col
    return fj


if __name__ == "__main__":
    build()
