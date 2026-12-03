"""Run the hypothesis ladder + alternatives, and export everything the explainer needs.

usage: OMP_NUM_THREADS=1 [WORKERS=8] uv run python research/evaluate.py
"""
import os
import sys
import json
import datetime as dt
import warnings
from concurrent.futures import ProcessPoolExecutor
from urllib.parse import quote

import numpy as np
import pandas as pd

sys.path[:0] = [os.path.dirname(__file__), os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "model")]
warnings.filterwarnings("ignore")
from model import *  # noqa
from joint import (Joint, joint_frame, load_adsbx, backtest_joint, backtest_components_joint,
                   design_joint, fit_predict_joint, fi_rows, flag_outages)
from spec import HOL, HOL_J, FINAL, FINAL_J, JOINT_FIELDS, final_joint  # noqa
from regions import add_coverage, COV_COLS

OUT = ROOT / "explainer" / "data.json"
COARSE = dict(season_dow=3, season_dow_shape_annual=None, dom=None, easter_weeks=None)  # the calendar up to L12
EVENTS = ("presidents_week_sun", "masters_week", "masters_mon", "derby_sun", "monterey_mon")
LOG_FIT = dict(loss="log", robust=True, lam_hol=10, x_weight=1)
# Cumulative ladder: each step adds one idea to the one before.
LADDER = [
    ("L0", "Time of day only", "One average 24-hour curve (in New York time). No weekdays, no growth.",
     Spec("L0", profile="sod_local")),
    ("L1", "Weekly profile (UTC)", "A separate curve for every half-hour of the week, on the UTC clock.",
     Spec("L1", profile="sow_utc")),
    ("L2", "Weekly profile (local time)", "Same, but on the New York clock, so the curve follows daylight saving time.",
     Spec("L2", profile="sow_local")),
    ("L3", "+ steady growth", "A straight-line growth trend in log space: more feeders, more jets seen.",
     Spec("L3", trend="linear")),
    ("L4", "+ adaptive growth", "Growth can bend (hinge knots every quarter); recent data weighs more (1-year half-life).",
     Spec("L4", trend="hinge", lam_hinge=500, half_life=365)),
    ("L5", "+ annual season", "A smooth yearly cycle (5 Fourier harmonics).",
     Spec("L5", trend="hinge", lam_hinge=500, half_life=365, season=5)),
    ("L6", "+ holiday calendar (per-day)", "Every holiday gets its own multiplier for each day from 5 days before to 5 after. This is close to the existing ews approach.",
     Spec("L6", trend="hinge", lam_hinge=500, half_life=365, season=5, holiday=["offsets"], off_window=5, lam_hol=10)),
    ("L7", "+ breaks, named days, daily shapes", "Holidays become longer weekends ('breaks'), with bridge days (Fri Jan 2 after a Thursday New Year) taken off too: the day before is a getaway day and the last day off is the fly-home day. Named days (Thanksgiving, Christmas Eve, Mother's Day, Halloween…) get their own effects. Every holiday effect lands mostly in US afternoon/evening hours (a shared sensitivity curve) and has its own time-of-day shape on top.",
     Spec("L7", trend="hinge", lam_hinge=500, half_life=365, season=5, holiday=["roles", "special", "offsets_shape"], off_window=5, lam_hol=10, hol_sens=True)),
    ("L8", "+ Christmas-break weekdays", "Between Dec 17 and Jan 6 the usual week falls apart: Saturdays become busy travel days.",
     Spec("L8", trend="hinge", lam_hinge=500, half_life=365, season=5, holiday=HOL, off_window=5, lam_hol=10, hol_sens=True)),
    ("L9", "+ season × clock interactions", "The daily curve and the weekday mix change through the year (Europe's summer, Florida's winter), plus a fix for the weeks when US and EU daylight saving time disagree. This is the best model that uses adsb.fi alone.",
     Spec("L9", **FINAL)),
    ("L10", "+ learn from ADS-B Exchange history", "Fit the same model jointly with six years of ADS-B Exchange flights (May 2020 – Oct 2026), counted from takeoff to landing so jets over oceans still count. Holidays, the yearly cycle and the clock effects are shared, so every holiday since 2020 teaches the adsb.fi forecast. ADS-B Exchange gets its own growth and weekly profile: the translation between the two feeder networks.",
     final_joint("L10", **LOG_FIT, **COARSE, holiday=HOL)),
    ("L11", "+ minimize absolute error", "Every step so far minimized squared error in log(count), so a 10% miss at 3am cost as much as a 10% miss at the 2pm peak. This step keeps the same multiplicative form but minimizes the absolute error in aircraft, so busy hours count in proportion to their size. Holiday shrinkage and the ADS-B Exchange row weight are retuned for the new objective.",
     final_joint("L11", **COARSE, holiday=HOL)),
    ("L12", "+ Jewish holidays", "Rosh Hashanah, Yom Kippur and the first days of Passover cut business flying by 6–12% when they fall on a workday, and their eves a little less. Two shared effects (the holiday, its eve), workdays only, learned from every occurrence since 2020 in the joint data.",
     final_joint("L12", **COARSE)),
    ("L13", "+ finer calendar (final)", "Three things the smooth yearly cycle could not follow. Each weekday gets its own yearly cycle with 8 harmonics instead of 3, so a Friday in March can differ from a Friday in May. The first week of every month runs low (the 2nd by about 4%), on both networks and in every year. And spring break moves with Easter, so the seven weeks around it get their own levels.",
     final_joint("L13")),
]

ALTERNATIVES = [
    ("ADS-B Exchange", "Holidays learned from adsb.fi only (not shared)", dict(x_hol=0.01)),
    ("ADS-B Exchange", "ADS-B Exchange rows fade with a 1-year half-life", dict(x_half_life=365)),
    ("ADS-B Exchange", "ADS-B Exchange rows never fade", dict(x_half_life=1e9)),
    ("ADS-B Exchange", "ADS-B Exchange keeps its own yearly cycle", dict(x_season=True)),
    ("ADS-B Exchange", "Skip 2020 (pandemic recovery)", dict(x_start="2021-01-01")),
    ("ADS-B Exchange", "Paired flights only (no imputed takeoffs/landings)", dict(_paired=True)),
    ("ADS-B Exchange", "Drop half-hours where one network dropped out", dict(x_drop_outliers=0.15)),
    ("Weekday profile", "Separable: weekday level × one shared daily shape", dict(profile="dow_x_sod")),
    ("Weekday profile", "Extra London and UTC clock curves (time-zone mix)", dict(tz_mix=True)),
    ("Growth", "Straight-line growth (no bends, no recency)", dict(trend="linear", half_life=None)),
    ("Growth", "Quadratic growth", dict(trend="quad", half_life=None)),
    ("Growth", "Saturating growth log(1+t/τ)", dict(trend="log", half_life=None)),
    ("Growth", "Bending growth, no recency weighting", dict(half_life=None)),
    ("Growth", "Growth that varies by weekday", dict(dow_trend=True)),
    ("Growth", "Growth that varies by time of day (US vs European hours)", dict(tod_trend=2)),
    ("Growth", "+ nudge halfway to last 14 days' level", dict(anchor_days=14, anchor_damp=0.5)),
    ("Growth", "+ snap to last 28 days' level", dict(anchor_days=28, anchor_damp=1.0)),
    ("Holidays", "Weekday remap (ews idea: holiday = Sunday, eve = Friday)", dict(holiday=["remap"] + HOL_J)),
    ("Holidays", "Without break roles", dict(holiday=["special", "offsets_shape", "xmas_dow", "jewish"])),
    ("Holidays", "Without named special days", dict(holiday=["roles", "offsets_shape", "xmas_dow", "jewish"])),
    ("Holidays", "Without per-holiday day offsets", dict(holiday=["roles", "special", "xmas_dow", "jewish"])),
    ("Holidays", "Per-holiday offsets ±10 days", dict(off_window=10)),
    ("Holidays", "Holiday shapes on all 48 half-hours (no smoothing)", dict(hol_K=None)),
    ("Holidays", "No bridge days (Fri Jan 2 after a Thursday New Year is a workday)", dict(_bridge=0)),
    ("Holidays", "Without the named Friday before Thanksgiving week", dict(_no_tg_fri=True)),
    ("Holidays", "Holiday effects scale the whole day (no sensitivity curve)", dict(hol_sens=False)),
    ("Holidays", "+ rise/fall time shifts for every role, named day and offset", dict(shift=("roles", "special", "offsets"))),
    ("Holidays", "+ per-holiday break roles (July 4 → last day off, any weekday)", dict(holiday=HOL_J + ["hol_roles"])),
    ("Holidays", "Stronger holiday shrinkage (λ=30)", dict(lam_hol=30)),
    ("Holidays", "+ European holidays (Ascension, Whit Monday, May 1, Aug 15)", dict(holiday=HOL_J + ["eu"])),
    ("Holidays", "+ ski week (Presidents' Day week)", dict(holiday=HOL_J + ["ski"])),
    ("Fitting", "Squared log error, same settings as final", dict(loss="log", robust=True)),
    ("Fitting", "Absolute error, settings tuned for the log fit", dict(lam_hol=10, x_weight=1)),
    ("Fitting", "Absolute error, stronger holiday shrinkage only (λ=10)", dict(lam_hol=10)),
    ("Fitting", "Absolute error, equal ADS-B Exchange row weight", dict(x_weight=1)),
    ("adsb.fi history", "Also use adsb.fi from Jan 29, 2023 (9 more months)", dict(_fi_all=True)),
    ("Fitting", "Fewer seasonal harmonics (3)", dict(season=3)),
    ("Calendar", "Weekday yearly cycles with 3 harmonics (as in L12)", dict(season_dow=3)),
    ("Calendar", "Weekday yearly cycles with 5 harmonics", dict(season_dow=5)),
    ("Calendar", "Weekday yearly cycles with 12 harmonics", dict(season_dow=12)),
    ("Calendar", "Weekday yearly cycles: 8 harmonics in the time-of-day term too", dict(season_dow_shape_annual=None)),
    ("Calendar", "Without the start-of-month dip", dict(dom=None)),
    ("Calendar", "An effect for every day of the month (31 instead of 7)", dict(dom="onehot")),
    ("Calendar", "Without the weeks around Easter", dict(easter_weeks=None)),
    ("Calendar", "Without event days (Masters, Derby Sunday, Monterey Monday, Presidents' week Sunday)", dict(_no_events=True)),
    ("Traffic", "+ same-half-hour airliner and other traffic in each region", dict(_cov=True, cov=tuple(COV_COLS))),
]


def masks(f):
    normal = {0: "after1_L2", 1: "after2_L2", 2: "work_mid", 3: "before2_L2", 4: "before1_L2",
              5: "off_first_L2", 6: "off_last_L2"}
    hol = np.array([(r != normal[d]) or pd.notna(s) for r, d, s in zip(f.role, f.dow, f.special)])
    y1 = (f.index >= "2024-11-01") & (f.index < "2025-11-01")
    y2 = f.index >= "2025-11-01"
    return dict(Y1=y1, Y2=y2, Y2hol=y2 & hol, Y2norm=y2 & ~hol, all=(f.index >= "2024-11-01")), hol


def score(f, p, M):
    out = {}
    for k, m in M.items():
        mm = metrics(f.y, p, pd.Series(m, index=f.index))
        out[k] = round(mm["WAPE"], 3)
        out[k + "mae"] = round(mm["MAE"], 2)
        if k == "Y2":
            out["Y2day"] = round(mm["dayWAPE"], 3); out["Y2bias"] = round(mm["bias"], 3)
            out["Y2rmsle"] = round(mm["RMSLE"], 3)
    return out


def adsbx_summary(y, yx):
    """Daily means of both records, and the adsb.fi / ADS-B Exchange ratio by New York half-hour."""
    dx = yx.groupby(yx.index.tz_convert(LOCAL_TZ).date).mean()
    both = pd.DataFrame({"fi": y, "x": yx}).dropna()
    both = both[both.index >= both.index[-1] - pd.Timedelta(days=365)]
    loc = both.index.tz_convert(LOCAL_TZ)
    ratio = np.exp(np.log(both.fi / both.x).groupby(loc.hour * 2 + loc.minute // 30).mean())
    return dict(dates=[str(d) for d in dx.index], y=[None if not np.isfinite(v) else round(float(v), 1) for v in dx.values],
                ratio=np.round(ratio.values, 3).tolist(), ratio_mean=round(float(np.exp(np.log(both.fi / both.x).mean())), 3),
                start=str(yx.index[0].date()), end=str(yx.index[-1].date()))


def main():
    y = load_series()
    f = build_frame(y)
    M, hol = masks(f)
    orig = origins()
    print(f"rows {len(f)}  folds {len(orig) - 1}", flush=True)

    yx = load_adsbx()
    fj = joint_frame(y, yx); flag_outages(fj)
    frames = {"": fj, "bridge0": joint_frame(y, yx, bridge=0), "paired": joint_frame(y, load_adsbx("paired")),
              "fi_all": joint_frame(load_series(start=None), yx),
              "no_tg_fri": fj.assign(special=fj.special.where(fj.special != "pre_thanksgiving_fri")),
              "no_events": fj.assign(special=fj.special.where(~fj.special.isin(EVENTS))),
              "cov": add_coverage(fj)}

    def alt_model(n, kw):
        key = "bridge0" if kw.get("_bridge") == 0 else "paired" if kw.get("_paired") else "fi_all" if kw.get("_fi_all") \
            else "no_tg_fri" if kw.get("_no_tg_fri") else "no_events" if kw.get("_no_events") \
            else "cov" if kw.get("_cov") else ""
        return frames[key], final_joint(n, **{k: v for k, v in kw.items() if not k.startswith("_")})

    def run_bt(ex, fr, m, o=orig):
        return ex.submit(backtest_joint, fr, m, o) if isinstance(m, Joint) else ex.submit(backtest, f, m, o)

    with ProcessPoolExecutor(int(os.environ.get("WORKERS", 8))) as ex:
        # longest jobs first: the weekly refit has 104 folds, the rest 24
        weekly_f = run_bt(ex, fj, final_joint(), origins(freq="W-MON", start="2024-11-04", end="2026-11-02"))
        comp_f = ex.submit(backtest_components_joint, fj, final_joint(), orig)
        # the last ladder step is the final model, whose predictions come with the components
        lad_f = [run_bt(ex, fj, s) for *_, s in LADDER[:-1]]
        alt_f = [run_bt(ex, *alt_model(n, kw)) for _, n, kw in ALTERNATIVES]
        final_p, comps = comp_f.result()
        lad_p = [x.result() for x in lad_f]
        lad_p = [fi_rows(fj, p) if isinstance(s, Joint) else p for (*_, s), p in zip(LADDER, lad_p)] + [final_p]
        alt_p = [fi_rows(alt_model(n, kw)[0], x.result()).reindex(f.index) for (_, n, kw), x in zip(ALTERNATIVES, alt_f)]
        weekly_p = fi_rows(fj, weekly_f.result())

    ladder = []
    for (key, name, desc, s), p in zip(LADDER, lad_p):
        sc = score(f, p, M)
        ladder.append(dict(key=key, name=name, desc=desc, **sc))
        print(f"{key:4s} {name:40s} " + " ".join(f"{k}={v:.2f}" for k, v in sc.items()), flush=True)
    # derived: average of the final (absolute-error) and the squared-log-error fits
    log_p = alt_p[[n for _, n, _ in ALTERNATIVES].index("Squared log error, same settings as final")]
    alt_rows = ALTERNATIVES + [("Fitting", "Average of the absolute-error and squared-log-error fits", None)]
    alt_p = alt_p + [(final_p + log_p) / 2]
    alts = []
    for (grp, name, _), p in zip(alt_rows, alt_p):
        sc = score(f, p, M)
        alts.append(dict(group=grp, name=name, **sc))
        print(f"ALT {grp:10s} {name:60s} Y1={sc['Y1mae']:.2f} Y2={sc['Y2mae']:.2f} hol={sc['Y2holmae']:.2f}", flush=True)

    # Operational setting: refit every Monday instead of every month.
    weekly = score(f, weekly_p, M)
    # Noise floor: if we knew each day's true average level, how much error is left within days?
    r = np.log(f.y / final_p)
    day_shift = r.groupby(f["date"]).transform("mean")
    oracle = score(f, final_p * np.exp(day_shift), M)
    print("weekly refit", weekly, "\nday-level oracle", oracle, flush=True)
    # How much of the error is half-hour-to-half-hour jitter? If y = smooth + white noise, then
    # y_t - (y_{t-1} + y_{t+1}) / 2 has 1.5x the noise variance; its MAE / sqrt(1.5) is the noise MAE.
    e = (f.y - final_p).where(pd.Series(M["Y2"], index=f.index))
    jitter = (e - (e.shift(1) + e.shift(-1)) / 2).abs().mean() / np.sqrt(1.5)
    noise = dict(jitter=round(float(jitter), 1), acf1=round(float(e.autocorr(1)), 2),
                 acf8=round(float(e.autocorr(8)), 2), acf48=round(float(e.autocorr(48)), 2))
    print("noise", noise, flush=True)

    # ---------------------------------------------------------------- full fit on all data + forecast
    futj = joint_frame(y, yx, extend_to="2027-01-15 23:30Z")
    nf = int((futj.src == 0).sum())
    fut = futj.iloc[:nf]
    fj_model = final_joint()
    fs = fj_model.base
    X, pen, names = design_joint(futj, fj_model, fut["t"].max())
    p_all, beta = fit_predict_joint(futj, fj_model, pd.Timestamp("2030-01-01", tz="UTC"), cached=(X, pen, names))
    p_all = fi_rows(futj, p_all)
    X = X[:nf]
    grp = np.array([group_of(n) for n in names])
    contrib = {g: pd.Series(X[:, grp == g] @ beta.values[grp == g], index=fut.index) for g in GROUPS[:-1]}
    obs = fut["y"].notna().values
    insample = score(fut[obs], p_all[obs], {"all": np.ones(obs.sum(), bool)})["all"]

    # weekly profile as a multiplier around its mean (local clock)
    prof = contrib["profile"][obs].groupby(fut["sow"][obs]).mean()
    lvl_now = float(f.y[f.index >= f.index[-1] - pd.Timedelta(days=28)].mean())
    profile = np.exp(prof - np.log(np.exp(prof).mean()))
    # growth index (daily)
    tr = contrib["trend"].groupby(fut["date"]).mean()
    tr = np.exp(tr - tr.iloc[0])
    # season multiplier by day of year
    se = contrib["season"][obs].groupby(fut["doy"][obs]).mean()
    se = np.exp(se - np.log(np.exp(se).mean()))
    # season x clock interaction: month x local half-hour
    it = contrib["inter"][obs].groupby([fut.index[obs].month, fut["sod"][obs]]).mean().unstack()
    # holiday effects: per named/role day, mean multiplier and 48-slot curve (from all fitted rows)
    hc = contrib["holiday"]
    special = {}
    for nm, g in hc[obs].groupby(fut["special"][obs]):
        curve = g.groupby(fut["sod"][obs][g.index]).mean()
        special[nm] = dict(mult=float(np.exp(g).mean()), curve=np.round(np.exp(curve).values, 3).tolist())
    normal = {0: "after1_L2", 1: "after2_L2", 2: "work_mid", 3: "before2_L2", 4: "before1_L2",
              5: "off_first_L2", 6: "off_last_L2"}
    roles = {}
    rcoef = {n: v for n, v in beta.items() if any(n.startswith(r) for r in ("off_", "before", "after", "work"))}
    role_levels = sorted({n.split("#")[0] for n in rcoef})
    days = fut.drop_duplicates("date")
    tod = (np.arange(48) + 0.5) / 48
    B = daily_fourier(tod, fs.hol_K)
    if fs.hol_sens:
        B[:, 0] = holiday_sensitivity(fut)[1]
    for rl in role_levels:
        c = np.array([rcoef.get(f"{rl}#{j}", 0.0) for j in range(B.shape[1])])
        curve = np.exp(B @ c)
        n_days = int(((days.role == rl) & (days.dow.map(normal) != rl) & (days.date <= y.index[-1].date())).sum())
        roles[rl] = dict(mult=float(curve.mean()), curve=np.round(curve, 3).tolist(), n=n_days)

    # ---------------------------------------------------------------- export
    win = f.index >= "2024-11-01"
    fwin = fut.index >= "2024-11-01"
    def ints(s):
        return [None if not np.isfinite(v) else int(round(v)) for v in s]
    day = fut[fwin].drop_duplicates("date")
    dayinfo = [dict(d=str(r.date), role=r.role, sp=r.special if isinstance(r.special, str) else None,
                    hol=r.hol if isinstance(r.hol, str) else None,
                    off=None if not isinstance(r.hol, str) else int(r.hol_off)) for r in day.itertuples()]
    daily_all = f.groupby("date").agg(y=("y", "mean"))
    daily_all["p"] = final_p.groupby(f["date"]).mean()
    data = dict(
        generated=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        start=fut.index[fwin][0].isoformat(), n=int(fwin.sum()), n_obs=int(win.sum()),
        last_obs=y.index[-1].isoformat(),
        actual=ints(fut.y[fwin]),
        preds={k: ints(p[win]) for (k, *_), p in zip(LADDER, lad_p)},
        forecast=ints(p_all[fwin & ~obs]) if (fwin & ~obs).any() else [],
        comps={g: [None if not np.isfinite(v) else round(float(v), 3) for v in comps[g][win]] for g in GROUPS},
        hol_mask=[int(x) for x in hol[win]],
        adsbx=adsbx_summary(y, yx),
        ladder=ladder, alternatives=alts, weekly_refit=weekly, oracle=oracle, noise=noise, insample=insample,
        dayinfo=dayinfo,
        daily=dict(dates=[str(d) for d in daily_all.index], y=[round(v, 1) for v in daily_all.y],
                   p=[None if not np.isfinite(v) else round(v, 1) for v in daily_all.p]),
        fit=dict(sens=np.round(holiday_sensitivity(fut)[1], 3).tolist(), profile=np.round(profile.values, 4).tolist(), level_now=round(lvl_now, 1),
                 trend=dict(dates=[str(d) for d in tr.index], v=np.round(tr.values, 4).tolist()),
                 season=np.round(se.reindex(range(1, 367)).ffill().values, 4).tolist(),
                 inter=np.round(np.exp(it.values), 4).tolist(),
                 special=special, roles=roles,
                 growth_per_year=float(tr[y.index[-2].date()] / tr[y.index[-2].date() - dt.timedelta(365)] - 1)),
    )
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(data, separators=(",", ":")))
    print("wrote", OUT, f"{OUT.stat().st_size / 1e6:.1f} MB")
    base = os.environ.get("AGENT_FILES_URL")
    if base:
        print(f"{base}/#{quote(str(OUT))}")


if __name__ == "__main__":
    main()
