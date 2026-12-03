"""Export actual vs predicted jets for the whole adsb.fi history, for explainer/timeline.html.

usage: OMP_NUM_THREADS=1 uv run python research/export_timeline.py   (~2 min)

Two predictions per half-hour:
- oos: out of sample. The final joint model refit on the 1st of every month from Jan 2024 on, using
  only earlier data, predicts that month. The last refit (on data before the most recent 1st)
  carries on as the forecast to EXTEND_TO.
- ins: in sample. One fit on all data, so it has seen the day it predicts.
Times are exported as UTC steps plus New York UTC-offset change points; the page plots New York
wall-clock time, the clock the model's weekly profile uses.
"""
import os
import sys
import json
import datetime as dt
import warnings
from urllib.parse import quote

import numpy as np
import pandas as pd

sys.path[:0] = [os.path.dirname(__file__), os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "model")]
warnings.filterwarnings("ignore")
from model import ROOT, LOCAL_TZ, load_series, origins
from joint import load_adsbx, joint_frame, backtest_joint, fit_predict_joint, fi_rows
from evaluate import final_joint

OUT = ROOT / "explainer" / "timeline.json"
OOS_START = "2024-01-01"
EXTEND_TO = "2027-01-15 23:30Z"


def ints(a):
    return [None if not np.isfinite(v) else int(round(v)) for v in a]


def main():
    y = load_series()
    fj = joint_frame(y, load_adsbx(), extend_to=EXTEND_TO)
    model = final_joint()
    last = y.index[-1]
    first_of_month = pd.Timestamp(last.year, last.month, 1, tz="UTC")
    orig = origins(start=OOS_START, end=str(first_of_month.date())) + [pd.Timestamp(EXTEND_TO) + pd.Timedelta("30min")]
    oos = fi_rows(fj, backtest_joint(fj, model, orig))
    ins = fi_rows(fj, fit_predict_joint(fj, model, pd.Timestamp("2030-01-01", tz="UTC"))[0])
    f = fj[fj.src == 0]
    idx = f.index

    # New York UTC offset (minutes) at each change point
    off = (idx.tz_convert(LOCAL_TZ).tz_localize(None) - idx.tz_localize(None)).total_seconds().values // 60
    chg = np.r_[0, np.nonzero(np.diff(off))[0] + 1]

    # named days and holiday anchors, for labels
    day = f.drop_duplicates("date")
    days = []
    for r in day.itertuples():
        sp = r.special if isinstance(r.special, str) else None
        hol = r.hol if isinstance(r.hol, str) and r.hol_off == 0 else None
        if sp or hol:
            days.append(dict(d=str(r.date), sp=sp, hol=hol))

    data = dict(
        generated=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        t0=idx[0].isoformat(), step_min=30, n=len(idx),
        off=[[int(i), int(off[i])] for i in chg],
        last_obs=int(np.nonzero(f["y"].notna().values)[0][-1]),
        oos_start=int(np.searchsorted(idx, pd.Timestamp(OOS_START, tz="UTC"))),
        refits=[o.isoformat() for o in orig[:-1]],
        actual=ints(f["y"].values), oos=ints(oos.values), ins=ints(ins.values), days=days,
    )
    OUT.write_text(json.dumps(data, separators=(",", ":")))
    print("wrote", OUT, f"{OUT.stat().st_size / 1e6:.2f} MB")
    base = os.environ.get("AGENT_FILES_URL")
    if base:
        print(f"{base}/#{quote(str(OUT))}")


if __name__ == "__main__":
    main()
