"""Joint model: learn calendar effects from the long ADS-B Exchange record, forecast adsb.fi.

Both series are stacked as rows of one regression. Calendar blocks (holidays, season x clock,
DST) are shared, so every Thanksgiving since 2020 informs the adsb.fi forecast. The translation
between networks is a set of source-specific blocks for the ADS-B Exchange rows: its own growth
trend (knots over its whole range), a weekly-profile offset (it counts jets over oceans and has a
different feeder geography) and an annual-season offset. Optional shrunk source x holiday offsets
let a holiday act a little differently in "airborne" counts than in "seen" counts.

adsb.fi rows are predicted with the shared blocks only; ADS-B Exchange rows never enter the score.
"""
from __future__ import annotations
from dataclasses import dataclass, replace
import numpy as np
import pandas as pd
import scipy.sparse as sp

from model import ROOT, GROUPS, Spec, Gram, build_frame, design, solve, fit_abs, onehot, group_of, load_series

ADSBX_CSV = ROOT / "series" / "adsbx-business-jets-half-hourly.csv"


def load_adsbx(col="airborne", start=None):
    d = pd.read_csv(ADSBX_CSV, parse_dates=["datetime"]).set_index("datetime")
    d = d[d.source == "adsbx"]
    if start is not None:
        d = d[d.index >= start]
    return d[col].astype(float).where(d[col] > 0)


@dataclass
class Joint:
    base: Spec
    x_weight: float = 1.0               # weight of an ADS-B Exchange row relative to an adsb.fi row
    x_half_life: float | None = None    # recency half-life (days) for ADS-B Exchange rows (None: base's)
    x_start: str = "2020-06-01"
    x_season: bool = True               # ADS-B Exchange annual-season offset
    x_hol: float | None = None          # ridge for source x holiday offsets (None: no offsets)
    x_inter: bool = False               # source x season-clock interaction offsets
    x_drop_outliers: float | None = None  # drop adsbx rows whose log ratio to fi deviates > this
    lam_x_profile: float = 1.0
    lam_x_hinge: float = 500.0


def joint_frame(y_fi: pd.Series, y_x: pd.Series, **kw):
    f1 = build_frame(y_fi, **kw); f1["src"] = 0
    f2 = build_frame(y_x); f2["src"] = 1
    return pd.concat([f1, f2])


def flag_outages(f: pd.DataFrame, thresholds=(0.1, 0.15, 0.2, 0.3)):
    """Mark half-hours where one network dropped out: the log ratio adsb.fi / ADS-B Exchange departs
    from its local norm (median over the same local half-hour, +-14 days). A low ratio flags the adsb.fi
    row, a high one the ADS-B Exchange row. Rows without a partner stay ok. Adds ok_<thr> columns."""
    a = f[f.src == 0]; b = f[f.src == 1]
    r = np.log(a["y"]) - np.log(b["y"].reindex(a.index))
    key = a["sod"]
    norm = r.groupby(key).transform(lambda v: v.rolling(29 * 1, center=True, min_periods=10).median())
    dev = (r - norm).fillna(0.0)
    for thr in thresholds:
        bad_fi = dev < -thr; bad_x = dev > thr
        f["ok_%g" % thr] = np.concatenate([~bad_fi.values.astype(bool),
                                          ~bad_x.reindex(b.index).fillna(False).values.astype(bool)])
    return dev


def design_joint(f: pd.DataFrame, j: Joint, t_end: float):
    s = j.base
    X, pen, names = design(f, s, t_end)
    x = (f["src"].values == 1).astype(float)
    fi = 1.0 - x
    grp = np.array([group_of(n) for n in names])
    # shared trend applies to adsb.fi rows only; ADS-B Exchange gets its own below
    tr = grp == "trend"
    X = X.tocsc()
    X = sp.hstack([X[:, ~tr], X[:, tr].multiply(fi[:, None])]).tocsr()
    names = list(np.array(names)[~tr]) + list(np.array(names)[tr])
    pen = np.concatenate([pen[~tr], pen[tr]])
    grp = np.array([group_of(n) for n in names])
    blocks, pens, nm = [X], [pen], list(names)

    def add(B, lam, n):
        B = sp.csr_matrix(B); blocks.append(B); pens.append(np.full(B.shape[1], lam)); nm.extend(n)

    t = f["t"].values
    D = sp.diags(x)
    add(D @ onehot(f["sow"].values, 336), j.lam_x_profile, [f"xsow{i}" for i in range(336)])
    tx = t[x == 1]
    t0 = tx.min() if len(tx) else 0.0
    knots = np.arange(t0 + s.hinge_every, max(t_end - 0.05, t0 + s.hinge_every), s.hinge_every)
    H = np.column_stack([t, np.maximum(t[:, None] - knots[None, :], 0.0)]) * x[:, None]
    add(H[:, :1], 0.0, ["xt"])
    add(H[:, 1:], j.lam_x_hinge, [f"xhinge{k:.2f}" for k in knots])
    if j.x_season and s.season:
        ang = 2 * np.pi * f["doy"].values / 365.25
        S = np.column_stack([fn(k * ang) for k in range(1, s.season + 1) for fn in (np.sin, np.cos)]) * x[:, None]
        add(S, 10.0, [f"xseason{i}" for i in range(S.shape[1])])
    if j.x_inter:
        sel = np.isin(grp, ["inter"])
        Xi = X[:, sel].multiply(x[:, None])
        add(Xi, s.lam_inter * 3, [f"x_{n}" for n in np.array(names)[sel]])
    if j.x_hol is not None:
        sel = grp == "holiday"
        Xh = X[:, sel].multiply(x[:, None])
        add(Xh, j.x_hol, [f"x_{n}" for n in np.array(names)[sel]])
    return sp.hstack(blocks).tocsr(), np.concatenate(pens), nm


def fit_predict_joint(f, j: Joint, train_end, cached=None, beta0=None):
    s = j.base
    train = (f.index < train_end) & f["y"].notna().values
    src = f["src"].values
    train &= (src == 0) | (f.index >= j.x_start)
    if j.x_drop_outliers is not None:
        train &= f["ok_%g" % j.x_drop_outliers].values
    t_end = f.loc[train & (src == 0), "t"].max()
    X, pen, names = cached or design_joint(f, j, t_end)
    y = np.log(f["y"].values)
    Xt, yt = X[train], y[train]
    age = (t_end - f["t"].values[train]) * 365.25
    st = src[train]
    w = np.ones(train.sum())
    if s.half_life:
        w = np.where(st == 0, 0.5 ** (age / s.half_life), w)
    hx = j.x_half_life or s.half_life
    w = np.where(st == 1, j.x_weight * (0.5 ** (np.maximum(age, 0) / hx) if hx else 1.0), w)
    pen_eff = pen * w[st == 0].mean()
    beta = solve(Xt, yt, w, pen_eff) if beta0 is None or s.loss != "abs" else beta0
    if s.robust and s.loss != "abs":
        G = Gram(Xt)
        for _ in range(4):
            r = yt - Xt @ beta
            sc = 1.4826 * np.median(np.abs(r)) * 1.345
            beta = solve(G, yt, w * np.minimum(1.0, sc / np.maximum(np.abs(r), 1e-9)), pen_eff)
    if s.loss == "abs":
        beta = fit_abs(Xt, f["y"].values[train], w, pen_eff, beta, s.abs_delta, s.abs_rel, ref=st == 0)
    pred = X @ beta
    if s.anchor_days:  # re-level adsb.fi forecasts to their trailing residual
        r = yt - Xt @ beta
        recent = (st == 0) & (f["t"].values[train] > t_end - s.anchor_days / 365.25)
        pred = pred + s.anchor_damp * np.mean(r[recent]) * (src == 0)
    return pd.Series(np.exp(pred), index=f.index), pd.Series(beta, index=names)


def backtest_joint(f, j: Joint, origin_list):
    out = np.full(len(f), np.nan)
    # one design for all folds: knots/levels without training rows are ridge-shrunk to zero
    cached = design_joint(f, j, f.loc[f.src == 0, "t"].max())
    beta = None
    for a, b in zip(origin_list[:-1], origin_list[1:]):
        p, beta = fit_predict_joint(f, j, a, cached=cached, beta0=None if beta is None else beta.values)
        m = (f.index >= a) & (f.index < b)
        out[m] = p.values[m]
    return pd.Series(out, index=f.index)


def fi_rows(f: pd.DataFrame, p: pd.Series):
    """adsb.fi part of a joint-frame series (adsb.fi rows come first)."""
    n = int((f["src"].values == 0).sum())
    return pd.Series(p.values[:n], index=f.index[:n])


def backtest_components_joint(f, j: Joint, origin_list):
    """backtest_joint plus per-row log contributions of each component group, adsb.fi rows only."""
    X, pen, names = design_joint(f, j, f.loc[f.src == 0, "t"].max())
    grp = np.array([group_of(n) for n in names])
    n = int((f["src"].values == 0).sum())
    comp = {g: np.full(n, np.nan) for g in GROUPS}
    pred = np.full(n, np.nan)
    idx = f.index[:n]
    beta = None
    for a, b in zip(origin_list[:-1], origin_list[1:]):
        p, beta = fit_predict_joint(f, j, a, cached=(X, pen, names), beta0=None if beta is None else beta.values)
        m = np.nonzero((idx >= a) & (idx < b))[0]
        Xm = X[m]
        total = np.zeros(len(m))
        for g in GROUPS[:-1]:
            c = Xm[:, grp == g] @ beta.values[grp == g]
            comp[g][m] = c; total += c
        comp["anchor"][m] = np.log(p.values[m]) - total
        pred[m] = p.values[m]
    return pd.Series(pred, index=idx), {g: pd.Series(v, index=idx) for g, v in comp.items()}
