"""Bottom-up experiment: model each region's business jets on its own clock, add up the forecasts.
Result (adsb.fi-only L9 spec, log fit): total 50.65 / 44.39 jets, sum of regions 52.15 / 43.77.

usage: OMP_NUM_THREADS=1 uv run python research/regional.py [spec=L9|final] [loss=log|abs]

Compares the summed regional forecasts with the same spec fitted to the total, adsb.fi rows only,
same rolling-origin backtest. Prints MAE of the total for Y1 / Y2.
"""
import os
import sys
import warnings
from concurrent.futures import ProcessPoolExecutor

import numpy as np
import pandas as pd

sys.path[:0] = [os.path.dirname(__file__), os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "model")]
warnings.filterwarnings("ignore")
from model import ROOT, Spec, build_frame, backtest, origins, FI_START
from regions import load, NAMES, TZ

MODEL_REGIONS = NAMES
HOL = ["roles", "special", "offsets_shape", "xmas_dow"]
FINAL = dict(trend="hinge", lam_hinge=500, half_life=365, season=5, holiday=HOL, off_window=5, lam_hol=10,
             hol_sens=True, season_shape=6, season_shape_annual=2, season_dow=3, season_dow_shape=3, dst_block=True)


def series():
    j = load()[[f"jet_{r}" for r in NAMES]]
    j.columns = NAMES
    return j[j.index >= pd.Timestamp(FI_START, tz="UTC")]


def run(name, y, tz, kw):
    f = build_frame(y.where(y > 0), tz=tz)
    return name, backtest(f, Spec(name, **kw), origins())


def main():
    args = dict(a.split("=", 1) for a in sys.argv[1:])
    kw = dict(FINAL)
    if args.get("loss") == "abs":
        kw.update(loss="abs", lam_hol=3)
    J = series()
    total = J.sum(axis=1).where(J.notna().all(axis=1))
    jobs = [("total", total, "America/New_York", kw)]
    jobs += [(r, J[r], TZ[r], {**kw, "holiday": HOL + (["eu"] if r == "europe" else [])}) for r in MODEL_REGIONS]
    jobs += [(r + "_ny", J[r], "America/New_York", kw) for r in MODEL_REGIONS]
    with ProcessPoolExecutor(len(jobs)) as ex:
        res = dict(ex.map(run, *zip(*jobs)))
    y = total
    out = pd.DataFrame(res)
    out.to_parquet(ROOT / "data" / "runs" / f"regional_{args.get('loss', 'log')}.parquet")
    y1 = (y.index >= "2024-11-01") & (y.index < "2025-11-01")
    y2 = y.index >= "2025-11-01"
    ok = y.notna()

    def mae(p):
        return [(p - y)[m & ok & p.notna()].abs().mean() for m in (y1, y2)]
    print("total model        Y1=%.2f Y2=%.2f" % tuple(mae(out["total"])))
    print("sum of regions     Y1=%.2f Y2=%.2f" % tuple(mae(out[MODEL_REGIONS].sum(axis=1))))
    print("sum, all NY clock  Y1=%.2f Y2=%.2f" % tuple(mae(out[[r + "_ny" for r in MODEL_REGIONS]].sum(axis=1))))
    for r in MODEL_REGIONS:
        e = [(out[r] - J[r])[m & J[r].notna()].abs().mean() for m in (y1, y2)]
        print(f"  {r:12s} mean {J[r][y2].mean():7.1f}  MAE Y1={e[0]:.2f} Y2={e[1]:.2f}")


if __name__ == "__main__":
    main()
