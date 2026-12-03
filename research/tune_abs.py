"""Rolling-origin sweep of absolute-error fits. Scores are mean absolute error in aircraft.

usage: OMP_NUM_THREADS=1 uv run python research/tune_abs.py name=json_overrides ...
       e.g. final='{}' log='{"loss":"log"}' hol10='{"lam_hol":10}'

Each argument is a run; overrides are final_joint() keywords. "_fi_start": date sets the first
adsb.fi row used, "_cov": {add_coverage kwargs} adds regional traffic columns (regions.py), and "_save": path writes the out-of-sample predictions to a parquet file. Holiday-day splits use the same masks as evaluate.py.
"""
import json
import os
import sys
import time
import warnings
from concurrent.futures import ProcessPoolExecutor, as_completed

import numpy as np
import pandas as pd

sys.path[:0] = [os.path.dirname(__file__), os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "model")]
warnings.filterwarnings("ignore")
from evaluate import FI_START, final_joint, masks, load_series, load_adsbx, joint_frame, backtest_joint, fi_rows, origins

_frames = {}


def frame(start, cov=None):
    key = (start, json.dumps(cov, sort_keys=True))
    if key not in _frames:
        y = load_series(start=start)
        fj = joint_frame(y, load_adsbx())
        if cov:
            from regions import add_coverage
            fj = add_coverage(fj, **cov)
        _frames[key] = (y, fj)
    return _frames[key]


def run(name, kw):
    t = time.time()
    save = kw.pop("_save", None)
    y, fj = frame(kw.pop("_fi_start", FI_START), kw.pop("_cov", None))
    drop = kw.pop("_drop_special", None)
    if drop:  # named days to forget, by prefix
        fj = fj.assign(special=fj.special.where(~fj.special.astype(str).str.startswith(tuple(drop))))
    p = fi_rows(fj, backtest_joint(fj, final_joint(name, **kw), origins()))
    f = fj[fj.src == 0]
    M, hol = masks(f)
    if save:
        pd.DataFrame({"y": f.y, "p": p, "hol": hol}).to_parquet(save)
    e = (p - f.y).abs()
    out = {k: e[m].mean() for k, m in M.items() if k != "all"}
    out["Y1hol"] = e[M["Y1"] & hol].mean()
    out["Y1bias"] = (p - f.y)[M["Y1"]].mean()
    out["Y2bias"] = (p - f.y)[M["Y2"]].mean()
    out["s"] = time.time() - t
    return name, out


if __name__ == "__main__":
    runs = [a.split("=", 1) for a in sys.argv[1:]]
    with ProcessPoolExecutor(min(len(runs), 12)) as ex:
        futs = [ex.submit(run, n, json.loads(k)) for n, k in runs]
        for fu in as_completed(futs):
            n, o = fu.result()
            print(f"{n:24s} " + " ".join(f"{k}={v:.2f}" for k, v in o.items()), flush=True)
