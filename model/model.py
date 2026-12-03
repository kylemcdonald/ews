"""Heuristic log-linear model of half-hourly business-jet counts.

log(count) = sum of feature blocks (weekly profile, growth trend, season, holiday effects ...)
with block-wise ridge penalties. Fitted either by (optionally weighted / robust) least squares on
log(count), or (loss="abs") by minimizing the absolute error in aircraft.
"""
from __future__ import annotations
import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
import numpy as np
import pandas as pd
import scipy.sparse as sp
import scipy.sparse.linalg as spla

import cal

ROOT = Path(__file__).resolve().parents[1]
LOCAL_TZ = "America/New_York"


# ----------------------------------------------------------------------------- data / frame

FI_START = "2023-10-30"  # the csv reaches back to 2023-01-29, but those rows don't improve the forecast


def load_series(path=ROOT / "series" / "business-jets-half-hourly.csv", start=FI_START) -> pd.Series:
    d = pd.read_csv(path, parse_dates=["datetime"]).set_index("datetime")["total"].astype(float)
    d = d[d.index >= pd.Timestamp(start, tz="UTC")] if start else d
    return d.where(d > 0)  # a zero is a feeder outage, and log(0) would poison the fit


def _slot(idx):
    return (idx.hour * 2 + idx.minute // 30).values


def build_frame(y: pd.Series, extend_to=None, bridge=2, tz=LOCAL_TZ) -> pd.DataFrame:
    idx = y.index
    if extend_to is not None:
        idx = pd.date_range(idx[0], extend_to, freq="30min")
        y = y.reindex(idx)
    loc = idx.tz_convert(tz)
    lon = idx.tz_convert("Europe/London")
    f = pd.DataFrame(index=idx)
    f["y"] = y.values
    f["t"] = ((idx - pd.Timestamp("2023-10-30", tz="UTC")).total_seconds() / 86400 / 365.25).values
    f["utc_sod"] = _slot(idx)
    f["utc_sow"] = idx.day_of_week.values * 48 + f["utc_sod"].values
    f["sod"] = _slot(loc)
    f["dow"] = loc.day_of_week.values
    f["sow"] = f["dow"].values * 48 + f["sod"].values
    f["lon_sod"] = _slot(lon)
    f["date"] = loc.date
    f["doy"] = loc.day_of_year.values
    f["dom"] = loc.day.values
    f["tod"] = (f["sod"].values + 0.5) / 48.0  # local fraction of day
    # utc offset difference between NY and London (normally 5h): flags DST-mismatch weeks
    ny = idx.tz_convert(LOCAL_TZ)
    f["dst_mismatch"] = ((lon.tz_localize(None) - ny.tz_localize(None)).total_seconds() / 3600 != 5).astype(int)
    dates = sorted(set(f["date"]))
    bi = cal.break_info(dates, bridge=bridge)
    ho = cal.holiday_offsets(dates, window=10)
    day = bi.join(ho)
    day["role"] = [_role(r) for r in day.itertuples()]
    day["eff_dow"] = [_eff_dow(r, d) for r, d in zip(day.itertuples(), day.index)]
    day["special"] = [special_day(d) for d in day.index]
    f = f.join(day, on="date")
    return f


def _role(r):
    L = lambda n: min(int(n), 4)
    if r.off:
        if r.brk_len == 1:
            return "off_single"
        if r.pos == 0:
            return f"off_first_L{L(r.brk_len)}"
        if r.to_end == 0:
            return f"off_last_L{L(r.brk_len)}"
        if r.to_end == 1:
            return f"off_penult_L{L(r.brk_len)}"
        return f"off_mid_L{L(r.brk_len)}"
    if r.days_before == 1:
        return f"before1_L{L(r.next_len)}"
    if r.days_after == 1:
        return f"after1_L{L(r.prev_len)}"
    if r.days_before == 2:
        return f"before2_L{L(r.next_len)}"
    if r.days_after == 2:
        return f"after2_L{L(r.prev_len)}"
    return "work_mid"


# The weekday a break-role day "behaves like": days off are Saturdays, the last day off is the
# Sunday (fly home), the day before a break a Friday, the first day back a Monday.
ROLE_WEEKDAY = {"off_first": 5, "off_mid": 5, "off_penult": 5, "off_last": 6, "off_single": 6,
                "before1": 4, "after1": 0}


def _eff_dow(r, d):
    role = _role(r)
    base = role.rsplit("_L", 1)[0]
    return ROLE_WEEKDAY.get(base, d.weekday())


def special_day(d: dt.date):
    """Named days with idiosyncratic traffic that roles alone can't explain."""
    y = d.year
    h = cal.us_holidays(y)
    tg = h["thanksgiving"]; e = h["easter"]
    sb = cal.nth_weekday(y, 2, 6, 2) if y >= 2022 else None  # Super Bowl: 2nd Sunday of Feb (since 2022)
    ms = cal.nth_weekday(y, 4, 6, 2)   # Masters Sunday
    pres = h["presidents"]
    names = {
        # recurring events found in the residuals; listed first so that the classic named days
        # below win when two fall on the same date (Masters Sunday can be Easter)
        pres + dt.timedelta(6): "presidents_week_sun",  # fly home from the Presidents' Day school break
        **{ms - dt.timedelta(k): "masters_week" for k in range(1, 6)},  # Tuesday to Saturday
        ms + dt.timedelta(1): "masters_mon",                              # everyone flies home
        cal.nth_weekday(y, 5, 5, 1) + dt.timedelta(1): "derby_sun",      # Kentucky Derby (and Miami GP) departures
        cal.nth_weekday(y, 8, 6, 3) + dt.timedelta(1): "monterey_mon",   # Monterey Car Week departures
        tg - dt.timedelta(6): "pre_thanksgiving_fri",  # weeklong trips start here; the +-5 day offsets stop short
        tg - dt.timedelta(1): "thanksgiving_eve",
        tg: "thanksgiving",
        tg + dt.timedelta(1): "black_friday",
        tg + dt.timedelta(2): "thanksgiving_sat",
        tg + dt.timedelta(3): "thanksgiving_sun",
        dt.date(y, 12, 23): "dec23",
        dt.date(y, 12, 24): "christmas_eve",
        dt.date(y, 12, 25): "christmas",
        dt.date(y, 12, 26): "dec26",
        dt.date(y, 12, 27): "dec27",
        dt.date(y, 12, 28): "dec28",
        dt.date(y, 12, 29): "dec29",
        dt.date(y, 12, 30): "dec30",
        dt.date(y, 12, 31): "nye",
        dt.date(y, 1, 1): "new_year",
        dt.date(y, 1, 2): "jan2",
        dt.date(y, 1, 3): "jan3",
        e - dt.timedelta(2): "good_friday",
        e - dt.timedelta(1): "easter_sat",
        e: "easter",
        e + dt.timedelta(1): "easter_monday",
        cal.nth_weekday(y, 5, 6, 2): "mothers_day",
        cal.nth_weekday(y, 6, 6, 3): "fathers_day",
        dt.date(y, 7, 3): "jul3",
        dt.date(y, 7, 4): "july4",
        dt.date(y, 7, 5): "jul5",
        dt.date(y, 10, 31): "halloween",
        sb: "super_bowl",
    }
    if sb:
        names[sb + dt.timedelta(1)] = "super_bowl_mon"
    return names.get(d)


# European holidays (business jets are ~30% European)
def eu_day(d: dt.date):
    e = cal.easter(d.year)
    names = {e + dt.timedelta(39): "ascension", e + dt.timedelta(50): "whit_monday",
             dt.date(d.year, 5, 1): "may_day", dt.date(d.year, 8, 15): "assumption"}
    return names.get(d)


# ----------------------------------------------------------------------------- feature blocks

def daily_fourier(tod, K):
    cols = [np.ones_like(tod)]
    for k in range(1, K + 1):
        cols += [np.sin(2 * np.pi * k * tod), np.cos(2 * np.pi * k * tod)]
    return np.column_stack(cols)


def onehot(codes, n=None):
    codes = np.asarray(codes)
    n = n or (codes.max() + 1)
    valid = codes >= 0
    rows = np.nonzero(valid)[0]
    return sp.csr_matrix((np.ones(len(rows)), (rows, codes[valid])), shape=(len(codes), n))


def cat_x_shape(cats, tod, K, levels=None, level_col=None):
    """Categorical (None = no effect) times a daily shape. K=None -> full 48-slot shape.

    level_col replaces the constant (whole-day) column, e.g. by the holiday sensitivity curve."""
    cats = pd.Series(cats).astype(object).where(pd.notna(cats), None).values
    levels = levels or sorted({c for c in cats if c is not None})
    lut = {c: i for i, c in enumerate(levels)}
    code = np.array([lut.get(c, -1) if c is not None else -1 for c in cats])
    if K is None:
        slot = np.minimum((tod * 48).astype(int), 47)
        cc = np.where(code >= 0, code * 48 + slot, -1)
        return onehot(cc, len(levels) * 48), [f"{l}@{s}" for l in levels for s in range(48)]
    B = daily_fourier(tod, K)
    if level_col is not None:
        B[:, 0] = level_col
    m = B.shape[1]
    rows, cols, vals = [], [], []
    for j in range(m):
        ok = code >= 0
        rows.append(np.nonzero(ok)[0]); cols.append(code[ok] * m + j); vals.append(B[ok, j])
    X = sp.csr_matrix((np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
                      shape=(len(code), len(levels) * m))
    return X, [f"{l}#{j}" for l in levels for j in range(m)]


@dataclass
class Spec:
    name: str
    profile: str = "sow_local"         # sod_local | sow_utc | sow_local
    trend: str | None = None            # None | linear | hinge | quad
    season: int = 0                     # annual Fourier harmonics
    season_shape: int = 0               # annual x daily-shape interaction harmonics (daily)
    season_shape_annual: int = 1        # annual harmonics used in the interaction
    season_dow: int = 0                 # annual harmonics x weekday interaction
    season_dow_shape: int = 0           # annual x weekday x daily-shape (3-way) daily harmonics
    season_dow_shape_annual: int | None = None  # annual harmonics in the 3-way term (default: season_dow)
    lam_inter: float = 10.0
    holiday: list = field(default_factory=list)  # blocks: offsets, offsets_shape, remap, roles, special, eu
    hol_K: int | None = 3               # daily shape harmonics for holiday blocks
    jewish_K: int | None = 1            # daily shape harmonics for the Jewish-holiday block
    jewish_lam: float = 1.0             # its ridge, relative to lam_hol
    jewish_rh2: bool = True             # second day of Rosh Hashanah counts
    lam_hol: float = 30.0               # ridge (per-row-equivalent) for holiday blocks
    lam_off: float | None = None        # ridge for the per-holiday offset block (default lam_hol)
    off_window: int = 10                # days around each holiday covered by the offset block
    off_holidays: tuple | None = None   # restrict offset block to these holidays
    lam_season: float = 1.0
    tz_mix: bool = False                # add London & UTC slot-of-day blocks
    dst_block: bool = False             # DST-mismatch x slot-of-day
    dow_trend: bool = False             # weekday-specific growth
    half_life: float | None = None      # recency weighting (days)
    robust: bool = False                # Huber IRLS
    loss: str = "log"                   # log: squared log error | abs: absolute error in aircraft
    abs_delta: float = 5.0              # abs loss is quadratic within this many aircraft of the actual
    abs_rel: float = 0.06               # typical |error| / count: scale of the abs loss against the ridge
    anchor_days: int | None = None      # re-level forecasts to the trailing N-day residual
    anchor_damp: float = 1.0
    hinge_every: float = 0.25           # years between trend knots
    hol_sens: bool = False              # holiday level effects follow the shared sensitivity curve s(t)
    shift: tuple = ()                   # blocks (roles, special, offsets) that also get rise/fall time shifts
    lam_shift: float = 10.0
    shift_ref: str = "dow"              # reference curve for the shift basis: dow | global
    lam_hinge: float = 2000.0
    tod_trend: int = 0                  # daily harmonics of a time-of-day-specific trend (0 = off)
    tod_trend_hinge: bool = False       # also bend it at the hinge knots
    lam_tod_trend: float = 10.0
    lam_tod_hinge: float = 2000.0
    dom: str | None = None              # day-of-month effect: onehot | start (days 1-7 only)
    lam_dom: float = 10.0
    easter_weeks: tuple | None = None   # (first, last) week relative to Easter week that gets its own level
    lam_easter: float = 10.0
    cov: tuple = ()                     # frame columns used as continuous covariates
    lam_cov: float = 1.0


REF_END = "2024-11-01"  # reference curves use only data before the first backtest origin


def shift_basis(f: pd.DataFrame, by="dow"):
    """d log(profile)/d hour, split at the daily peak into a rise and a fall column.

    A day whose curve is the reference curve moved later by s hours has log y(t) = ref(t - s)
    ~ ref(t) - s * ref'(t), so a coefficient of -s on these columns is a time shift in hours:
    one coefficient for the morning rise, one for the evening fall."""
    m = (f.index < REF_END) & f["y"].notna().values
    if "src" in f:
        m &= f["src"].values == 0
    g = f[m]
    ly = np.log(g["y"]) - np.log(g["y"]).groupby(g["date"]).transform("mean")
    keys = g["dow"] if by == "dow" else pd.Series(0, index=g.index)
    rise = np.zeros(len(f)); fall = np.zeros(len(f))
    fk = f["dow"].values if by == "dow" else np.zeros(len(f), int)
    tod = (np.arange(48) + 0.5) / 48
    B = daily_fourier(tod, 6)
    dB = np.column_stack([np.zeros(48)] + [c for k in range(1, 7) for c in
                         (2 * np.pi * k / 24 * np.cos(2 * np.pi * k * tod), -2 * np.pi * k / 24 * np.sin(2 * np.pi * k * tod))])
    for k in np.unique(fk):
        sel = (keys == k).values
        curve = ly[sel].groupby(g["sod"][sel]).mean().reindex(range(48)).values
        c = np.linalg.lstsq(B, curve, rcond=None)[0]
        ref, d = B @ c, dB @ c
        pk = int(np.argmax(ref))
        r = np.where(np.arange(48) < pk, d, 0.0); fl = np.where(np.arange(48) >= pk, d, 0.0)
        rows = fk == k
        rise[rows] = r[f["sod"].values[rows]]; fall[rows] = fl[f["sod"].values[rows]]
    return np.column_stack([rise, fall])


NORMAL_ROLE = {0: "after1_L2", 1: "after2_L2", 2: "work_mid", 3: "before2_L2", 4: "before1_L2",
               5: "off_first_L2", 6: "off_last_L2"}


def holiday_sensitivity(f: pd.DataFrame, K=4, weeks=4):
    """How strongly each local half-hour responds when a whole day is busier or quieter than usual.

    For every day: its log curve minus the mean curve of the same weekday in the surrounding
    +-`weeks` normal weeks, regressed per half-hour on the day's log-total ratio to those weeks.
    A slope of 1 means "scales with the day"; overnight NY (European daytime) is ~0.55 and the
    US evening ~1.4, so a holiday that adds (removes) US travel adds (removes) it mostly in the
    afternoon/evening. Uses only data before REF_END. Returns s per row of f, count-weighted mean 1."""
    m = (f.index < REF_END) & f["y"].notna().values
    if "src" in f:
        m &= f["src"].values == 0  # joint frames: adsb.fi rows only
    g = f[m]
    ly = np.log(g["y"])
    shape = (ly - ly.groupby(g["date"]).transform("mean")).groupby([g["date"], g["sod"]]).mean().unstack()
    tot = g["y"].groupby(g["date"]).sum()
    info = g.drop_duplicates("date").set_index("date")
    norm = pd.Series([(r == NORMAL_ROLE[d]) and pd.isna(sp_) and not (isinstance(h, str) and abs(o) <= 5)
                      for r, d, sp_, h, o in zip(info.role, info.dow, info.special, info.hol, info.hol_off)],
                     index=info.index)
    dev, lvl = [], []
    for d in shape.index:
        cand = [d + dt.timedelta(7 * k) for k in range(-weeks, weeks + 1) if k]
        cand = [c for c in cand if c in norm.index and norm[c]]
        if len(cand) < 3:
            continue
        dev.append(shape.loc[d] - shape.loc[cand].mean())
        lvl.append(np.log(tot[d] / tot[cand].mean()))
    dev = pd.DataFrame(dev); lvl = np.array(lvl)
    slope = np.array([np.polyfit(lvl[dev[c].notna()], dev[c].dropna(), 1)[0] for c in range(48)]) + 1
    tod = (np.arange(48) + 0.5) / 48
    B = daily_fourier(tod, K)
    sm = B @ np.linalg.lstsq(B, slope, rcond=None)[0]
    prof = np.exp(shape.mean().values)
    sm = sm / (sm * prof).sum() * prof.sum()
    return sm[f["sod"].values], sm


def cat_x_cols(cats, C, levels=None):
    """Categorical (None = no effect) times given columns C (n x m)."""
    cats = pd.Series(cats).astype(object).where(pd.notna(cats), None).values
    levels = levels or sorted({c for c in cats if c is not None})
    lut = {c: i for i, c in enumerate(levels)}
    code = np.array([lut.get(c, -1) if c is not None else -1 for c in cats])
    ok = code >= 0
    m = C.shape[1]
    rows = np.repeat(np.nonzero(ok)[0], m)
    cols = (code[ok][:, None] * m + np.arange(m)[None, :]).ravel()
    X = sp.csr_matrix((C[ok].ravel(), (rows, cols)), shape=(len(code), len(levels) * m))
    return X, [f"{l}~shift{j}" for l in levels for j in range(m)]


def design(f: pd.DataFrame, s: Spec, t_end: float):
    """Returns (X csr, penalty vector, names). t_end = training cutoff in years (for trend)."""
    blocks, pens, names = [], [], []

    def add(X, lam, nm):
        X = sp.csr_matrix(X)
        blocks.append(X); pens.append(np.full(X.shape[1], lam)); names.extend(nm)

    n = len(f)
    if s.profile == "sod_local":
        add(onehot(f["sod"].values, 48), 1e-6, [f"sod{i}" for i in range(48)])
    elif s.profile == "sow_utc":
        add(onehot(f["utc_sow"].values, 336), 1e-6, [f"sow{i}" for i in range(336)])
    elif s.profile == "sow_local":
        add(onehot(f["sow"].values, 336), 1e-6, [f"sow{i}" for i in range(336)])
    elif s.profile == "dow_x_sod":  # separable: day level + shared daily shape
        add(onehot(f["dow"].values, 7), 1e-6, [f"dow{i}" for i in range(7)])
        add(onehot(f["sod"].values, 48)[:, 1:], 1e-6, [f"sod{i}" for i in range(1, 48)])

    t = f["t"].values
    if s.trend == "linear":
        add(t[:, None], 0.0, ["t"])
    elif s.trend == "log":  # saturating growth: log(1 + t/tau)
        add(np.log1p(np.maximum(t, -0.7) / 0.75)[:, None], 0.0, ["logt"])  # clamp: joint rows reach t<0
    elif s.trend == "quad":
        add(np.column_stack([t, t ** 2]), 0.0, ["t", "t2"])
    elif s.trend == "hinge":
        add(t[:, None], 0.0, ["t"])
        t0 = (t[f["src"].values == 0] if "src" in f else t).min()  # joint frames: knots span adsb.fi rows
        knots = np.arange(t0 + s.hinge_every, max(t_end - 0.05, t0 + s.hinge_every), s.hinge_every)
        H = np.maximum(t[:, None] - knots[None, :], 0.0)
        add(H, s.lam_hinge, [f"hinge{k:.2f}" for k in knots])
    if s.tod_trend:  # growth that differs by local time of day (US vs European hours grow apart)
        B = daily_fourier(f["tod"].values, s.tod_trend)[:, 1:]
        add(B * t[:, None], s.lam_tod_trend, [f"todt{i}" for i in range(B.shape[1])])
        if s.tod_trend_hinge and s.trend == "hinge":
            t0 = (t[f["src"].values == 0] if "src" in f else t).min()
            knots = np.arange(t0 + s.hinge_every, max(t_end - 0.05, t0 + s.hinge_every), s.hinge_every)
            H = np.maximum(t[:, None] - knots[None, :], 0.0)
            C = np.column_stack([H[:, k] * B[:, i] for k in range(H.shape[1]) for i in range(B.shape[1])])
            add(C, s.lam_tod_hinge, [f"todh{k:.2f}_{i}" for k in knots for i in range(B.shape[1])])
    if s.dow_trend:
        D = onehot(f["dow"].values, 7).toarray()[:, 1:] * t[:, None]
        add(D, 10.0, [f"dowt{i}" for i in range(1, 7)])

    if s.season:
        ang = 2 * np.pi * f["doy"].values / 365.25
        S = np.column_stack([fn(k * ang) for k in range(1, s.season + 1) for fn in (np.sin, np.cos)])
        add(S, s.lam_season, [f"season{i}" for i in range(S.shape[1])])
    if s.season_shape:
        ang = 2 * np.pi * f["doy"].values / 365.25
        A = np.column_stack([fn(k * ang) for k in range(1, s.season_shape_annual + 1) for fn in (np.sin, np.cos)])
        B = daily_fourier(f["tod"].values, s.season_shape)[:, 1:]
        S = np.column_stack([A[:, i] * B[:, j] for i in range(A.shape[1]) for j in range(B.shape[1])])
        add(S, s.lam_inter, [f"sshape{i}" for i in range(S.shape[1])])
    if s.season_dow:
        ang = 2 * np.pi * f["doy"].values / 365.25
        A = np.column_stack([fn(k * ang) for k in range(1, s.season_dow + 1) for fn in (np.sin, np.cos)])
        W = onehot(f["dow"].values, 7).toarray()
        S = np.column_stack([A[:, i] * W[:, j] for i in range(A.shape[1]) for j in range(7)])
        add(S, s.lam_inter, [f"sdow{i}" for i in range(S.shape[1])])
        if s.season_dow_shape:
            B = daily_fourier(f["tod"].values, s.season_dow_shape)[:, 1:]
            A = A[:, :2 * (s.season_dow_shape_annual or s.season_dow)]
            S = np.column_stack([A[:, i] * W[:, j] * B[:, k] for i in range(A.shape[1]) for j in range(7) for k in range(B.shape[1])])
            add(S, s.lam_inter * 3, [f"sdows{i}" for i in range(S.shape[1])])

    if s.dom:  # flying dips in the first days of a month, whatever the weekday
        dom = f["dom"].values
        code = dom - 1 if s.dom == "onehot" else np.where(dom <= 7, dom - 1, -1)
        nd = 31 if s.dom == "onehot" else 7
        add(onehot(code, nd), s.lam_dom, [f"dom{i + 1}" for i in range(nd)])
    if s.easter_weeks:  # spring break moves with Easter; the annual cycle can't follow it
        a, b = s.easter_weeks
        ed = {y: cal.easter(y) for y in {d.year for d in set(f["date"])}}
        wk = {d: (d - ed[d.year]).days // 7 for d in set(f["date"])}
        code = np.array([wk[d] - a if a <= wk[d] <= b else -1 for d in f["date"]])
        add(onehot(code, b - a + 1), s.lam_easter, [f"easterwk{k:+d}" for k in range(a, b + 1)])

    if s.tz_mix:
        add(onehot(f["lon_sod"].values, 48)[:, 1:], 50.0, [f"lon{i}" for i in range(1, 48)])
        add(onehot(f["utc_sod"].values, 48)[:, 1:], 50.0, [f"utc{i}" for i in range(1, 48)])
    if s.dst_block:
        m = f["dst_mismatch"].values
        X = onehot(np.where(m == 1, f["utc_sod"].values, -1), 48)
        add(X, 50.0, [f"dst{i}" for i in range(48)])

    tod = f["tod"].values
    lam = s.lam_hol
    SB = shift_basis(f, s.shift_ref) if s.shift else None
    LC = holiday_sensitivity(f)[0] if s.hol_sens else None

    def add_shift(key, cats):
        if key in s.shift:
            X, nm = cat_x_cols(cats, SB); add(X, s.lam_shift, nm)

    for h in s.holiday:
        if h == "offsets":  # ews-like: holiday x day offset, whole-day multiplier
            cats = [f"{a}{int(b):+d}" if isinstance(a, str) and abs(b) <= s.off_window else None
                    for a, b in zip(f["hol"], f["hol_off"])]
            X, nm = cat_x_shape(cats, tod, 0); add(X, lam, nm)
        elif h == "offsets_shape":
            cats = [f"{a}{int(b):+d}" if isinstance(a, str) and abs(b) <= s.off_window
                    and (s.off_holidays is None or a in s.off_holidays) else None
                    for a, b in zip(f["hol"], f["hol_off"])]
            X, nm = cat_x_shape(cats, tod, s.hol_K, level_col=LC); add(X, s.lam_off or lam, nm)
            add_shift("offsets", cats)
        elif h == "remap":
            # replace the weekday profile by the profile of the weekday the day behaves like
            eff = f["eff_dow"].values * 48 + f["sod"].values
            diff = onehot(eff, 336) - onehot(f["sow"].values, 336)
            # The remap shares the sow coefficients: implement by adding the difference onto block 0
            blocks[0] = blocks[0] + diff.tocsr() if s.profile == "sow_local" else blocks[0]
        elif h == "roles":
            # learned effect of each break role (only on days whose role differs from a normal week)
            cats = [r if r != NORMAL_ROLE[d] else None for r, d in zip(f["role"], f["dow"])]
            X, nm = cat_x_shape(cats, tod, s.hol_K, level_col=LC); add(X, lam, nm)
            add_shift("roles", cats)
        elif h == "special":
            X, nm = cat_x_shape(list(f["special"]), tod, s.hol_K, level_col=LC); add(X, lam, nm)
            add_shift("special", list(f["special"]))
        elif h == "hol_roles":
            # per-holiday break-role effects on the major days-off holidays: "july4>:off_last"
            # recurs every year whatever weekday July 4 falls on, unlike the offset "july4+2"
            def key(a, b, r, d):
                if not isinstance(a, str) or abs(b) > s.off_window or a not in cal.DAY_OFF_HOLIDAYS \
                        or r == NORMAL_ROLE[d]:
                    return None
                return f"{a}{'<' if b < 0 else '>' if b > 0 else '='}:{r.rsplit('_L', 1)[0]}"
            cats = [key(a, b, r, d) for a, b, r, d in zip(f["hol"], f["hol_off"], f["role"], f["dow"])]
            X, nm = cat_x_shape(cats, tod, s.hol_K, level_col=LC); add(X, s.lam_off or lam, nm)
        elif h == "special_full":
            X, nm = cat_x_shape(list(f["special"]), tod, None); add(X, lam / 4, nm)
        elif h == "eu":
            X, nm = cat_x_shape([eu_day(d) for d in f["date"]], tod, s.hol_K); add(X, lam, nm)
        elif h == "jewish":  # High Holy Days and Passover: a workday that falls on one loses business trips
            # two shared effects, workdays only: the holiday itself and its eve (few instances each)
            def k(d):
                j = cal.jewish_day(d)
                if j is None or d.weekday() >= 5 or (j == "rh2" and not s.jewish_rh2):
                    return None
                return "jew_erev" if j.startswith("erev") else "jew_day"
            X, nm = cat_x_shape([k(d) for d in f["date"]], tod, s.jewish_K, level_col=LC); add(X, lam * s.jewish_lam, nm)
        elif h == "ski":  # Presidents' Day week & spring break: winter-vacation lift
            pres = {d: cal.nth_weekday(d.year, 2, 0, 3) for d in set(f["date"])}
            cats = [("ski_week" if -9 <= (d - pres[d]).days <= 6 else None) for d in f["date"]]
            X, nm = cat_x_shape(cats, tod, 1); add(X, lam, nm)
        elif h == "xmas_dow":  # winter break: weekday pattern flattens, Saturdays become travel days
            def k(d):
                o = (d - dt.date(d.year if d.month == 12 else d.year - 1, 12, 25)).days
                return f"xmas_w{d.weekday()}" if -8 <= o <= 12 else None
            X, nm = cat_x_shape([k(d) for d in f["date"]], tod, s.hol_K, level_col=LC); add(X, lam, nm)
        elif h == "xmas_season":  # smooth lift/drop Dec 15 - Jan 10
            def k(d):
                o = (d - dt.date(d.year if d.month == 12 else d.year - 1, 12, 25)).days
                return f"xs{o:+d}" if -10 <= o <= 16 else None
            X, nm = cat_x_shape([k(d) for d in f["date"]], tod, 0); add(X, lam * 3, nm)
        else:
            raise ValueError(h)

    if s.cov:  # continuous same-half-hour covariates (frame columns; 0 where unknown)
        C = np.column_stack([np.nan_to_num(f[c].values.astype(float)) for c in s.cov])
        add(C, s.lam_cov, [f"cov:{c}" for c in s.cov])

    X = sp.hstack(blocks).tocsr()
    return X, np.concatenate(pens), names


class Gram:
    """X' diag(w) X for a fixed sparse X, fast for any number of weight vectors w.

    Columns that are nonzero on more than `dense_frac` of rows (season x clock, season, trend) are
    split off. Within one weekday and trend segment, rows share the same set of nonzero dense
    columns, so rows are grouped by that pattern and each group's block is a small dense matrix:
    its Gram and its cross-product with the sparse one-hot columns become BLAS calls."""
    def __init__(self, X, dense_frac=0.05):
        X = sp.csr_matrix(X)
        self.X = X
        n, p = X.shape
        nnz_col = np.bincount(X.indices, minlength=p)
        self.dc = np.nonzero(nnz_col > dense_frac * n)[0]
        self.sc = np.nonzero(nnz_col <= dense_frac * n)[0]
        D = X[:, self.dc].tocsr()
        self.S = X[:, self.sc].tocsr()
        B = np.zeros((n, len(self.dc)), bool)
        B[np.repeat(np.arange(n), np.diff(D.indptr)), D.indices] = True
        key = np.packbits(B, axis=1)
        _, first, inv = np.unique(key, axis=0, return_index=True, return_inverse=True)
        order = np.argsort(inv.ravel(), kind="stable")
        bounds = np.searchsorted(inv.ravel()[order], np.arange(len(first) + 1))
        self.groups = []
        for g in range(len(first)):
            r = order[bounds[g]:bounds[g + 1]]
            a = np.nonzero(B[first[g]])[0]
            if len(a) == 0:
                continue
            Sg = self.S[r]
            u = np.unique(Sg.indices)  # sparse columns these rows touch
            self.groups.append((r, a, u, D[r][:, a].toarray(), Sg[:, u].T.tocsr()))

    def blocks(self, w):
        """X' diag(w) X as (dense x dense, sparse x dense, sparse x sparse as a sparse matrix)."""
        dc, sc = self.dc, self.sc
        Add = np.zeros((len(dc), len(dc)))
        Asd = np.zeros((len(sc), len(dc)))
        for r, a, u, Dg, StG in self.groups:
            Wd = Dg * w[r, None]
            Add[np.ix_(a, a)] += Dg.T @ Wd
            Asd[np.ix_(u, a)] += StG @ Wd
        Ass = (self.S.T @ self.S.multiply(w[:, None]).tocsr()).tocsc()
        return Add, Asd, Ass


def solve(X, y, w, pen):
    """Ridge-penalized weighted least squares. X is a sparse matrix or a Gram built from one
    (build the Gram once when solving repeatedly with the same X).

    When the one-hot block of the normal matrix is very sparse (e.g. holiday shapes on all 48
    half-hours), it is factored by sparse LU and only the Schur complement on the dense columns
    is solved densely; otherwise the whole matrix is solved densely."""
    G = X if isinstance(X, Gram) else Gram(X)
    dc, sc = G.dc, G.sc
    Add, Asd, Ass = G.blocks(w)
    Add[np.diag_indices_from(Add)] += pen[dc] + 1e-9
    Ass = Ass + sp.diags(pen[sc] + 1e-9, format="csc")
    b = G.X.T @ (w * y)
    x = np.empty(len(b))
    if len(dc) == 0 or Ass.nnz >= 0.05 * len(sc) ** 2:
        A = np.empty((len(b), len(b)))
        A[np.ix_(dc, dc)] = Add
        A[np.ix_(sc, dc)] = Asd
        A[np.ix_(dc, sc)] = Asd.T
        A[np.ix_(sc, sc)] = Ass.toarray()
        return np.linalg.solve(A, b)
    lu = spla.splu(Ass)
    Z = lu.solve(Asd)
    zb = lu.solve(b[sc])
    x[dc] = np.linalg.solve(Add - Asd.T @ Z, b[dc] - Asd.T @ zb)
    x[sc] = zb - Z @ x[dc]
    return x


def fit_abs(X, y, w, pen, beta, delta=5.0, rel=0.06, ref=None, iters=30, tol=1e-4):
    """Minimize sum w * rho(y - exp(X beta)) + ridge, rho = Huber(delta), i.e. absolute error in aircraft.

    Each step is the weighted least-squares problem in log space that linearizes the loss around the
    current fit: row weight yhat^2 / max(|e|, delta), working response X beta + e / yhat. So a row
    counts in proportion to its size, unlike the log fit where every row counts the same. Steps are
    damped until the true objective falls. `ref` selects the rows that set the loss scale (a constant
    from y alone, so results don't depend on the starting point): with typical errors of `rel` times
    the count, the mean row weight is the mean of w, so ridge penalties keep their per-row meaning."""
    ref = slice(None) if ref is None else ref
    G = Gram(X)
    c = rel * w[ref].mean() / (w[ref] * y[ref]).mean()

    def objective(b):
        e = y - np.exp(X @ b)
        a = np.abs(e)
        rho = np.where(a <= delta, e * e / (2 * delta), a - delta / 2)
        return 2 * c * (w * rho).sum() + (pen * b * b).sum()

    obj = objective(beta)
    for _ in range(iters):
        eta = X @ beta
        yhat = np.exp(eta)
        e = y - yhat
        d = c * w * yhat ** 2 / np.maximum(np.abs(e), delta)
        step = solve(G, eta + e / yhat, d, pen) - beta
        for alpha in (1.0, 0.5, 0.25, 0.125, 0.0625):
            new = objective(beta + alpha * step)
            if new < obj:
                break
        else:
            break
        beta = beta + alpha * step
        done = obj - new < tol * obj
        obj = new
        if done:
            break
    return beta


def fit_predict(f: pd.DataFrame, s: Spec, train_end: pd.Timestamp, pred_mask=None, cached=None, beta0=None):
    """Fit on rows before train_end, predict all rows. Returns predicted counts and coefficients.

    `cached` = (X, pen, names) from design(); knots/levels with no training rows are ridge-shrunk
    to zero, so one design built on all rows serves every fold."""
    train = (f.index < train_end) & f["y"].notna().values
    t_end = f.loc[train, "t"].max()
    X, pen, names = cached or design(f, s, t_end)
    y = np.log(f["y"].values)
    Xt, yt = X[train], y[train]
    w = np.ones(train.sum())
    if s.half_life:
        age = (t_end - f.loc[train, "t"].values) * 365.25
        w = 0.5 ** (age / s.half_life)
    # penalties are specified per "row": scale by mean weight so they mean the same w/ weighting
    pen_eff = pen * w.mean() * 48 / 48
    beta = solve(Xt, yt, w, pen_eff) if beta0 is None or s.loss != "abs" else beta0
    if s.robust and s.loss != "abs":
        G = Gram(Xt)
        for _ in range(4):
            r = yt - Xt @ beta
            sc = 1.4826 * np.median(np.abs(r)) * 1.345
            hw = np.minimum(1.0, sc / np.maximum(np.abs(r), 1e-9))
            beta = solve(G, yt, w * hw, pen_eff)
    if s.loss == "abs":
        beta = fit_abs(Xt, f["y"].values[train], w, pen_eff, beta, s.abs_delta, s.abs_rel)
    pred = X @ beta
    if s.anchor_days:
        r = yt - Xt @ beta
        tt = f.loc[train, "t"].values
        recent = tt > t_end - s.anchor_days / 365.25
        pred = pred + s.anchor_damp * np.mean(r[recent])
    return pd.Series(np.exp(pred), index=f.index), pd.Series(beta, index=names)


# ----------------------------------------------------------------------------- backtest

def origins(start="2024-11-01", end="2026-11-01", freq="MS"):
    return list(pd.date_range(start, end, freq=freq, tz="UTC"))


def group_of(name):
    if name == "xt" or name.startswith(("xsow", "xhinge", "xseason", "x_")):
        return "adsbx"  # joint model: ADS-B Exchange-only translation terms (zero on adsb.fi rows)
    for pre, g in [("dowt", "trend"), ("todt", "trend"), ("todh", "trend"), ("sow", "profile"), ("sod", "profile"), ("dow", "profile"),
                   ("logt", "trend"), ("hinge", "trend"), ("season", "season"), ("sshape", "inter"),
                   ("sdow", "inter"), ("dst", "inter"), ("lon", "inter"), ("utc", "inter"),
                   ("dom", "season"), ("easterwk", "season")]:
        if name.startswith(pre):
            return g
    if name in ("t", "t2"):
        return "trend"
    if name.startswith("cov:"):
        return "cov"
    return "holiday"


GROUPS = ["profile", "trend", "season", "inter", "holiday", "anchor"]


def backtest_components(f, s, origin_list):
    """Like backtest, but also returns per-row log contributions of each component group."""
    X, pen, names = design(f, s, f["t"].max())
    grp = np.array([group_of(n) for n in names])
    comp = {g: np.full(len(f), np.nan) for g in GROUPS}
    pred = np.full(len(f), np.nan)
    for a, b in zip(origin_list[:-1], origin_list[1:]):
        p, beta = fit_predict(f, s, a, cached=(X, pen, names))
        m = (f.index >= a) & (f.index < b)
        Xm = X[m]
        total = np.zeros(m.sum())
        for g in GROUPS[:-1]:
            c = Xm[:, grp == g] @ beta.values[grp == g]
            comp[g][m] = c; total += c
        comp["anchor"][m] = np.log(p[m].values) - total
        pred[m] = p[m].values
    return pd.Series(pred, index=f.index), {g: pd.Series(v, index=f.index) for g, v in comp.items()}


def backtest(f: pd.DataFrame, s: Spec, origin_list):
    """Rolling origin: refit at each origin, predict until the next. Returns out-of-sample preds."""
    out = pd.Series(np.nan, index=f.index)
    cached = design(f, s, f["t"].max())
    beta = None
    for a, b in zip(origin_list[:-1], origin_list[1:]):
        p, beta = fit_predict(f, s, a, cached=cached, beta0=None if beta is None else beta.values)
        m = (f.index >= a) & (f.index < b)
        out[m] = p[m]
    return out


def metrics(y, p, mask=None):
    m = y.notna() & p.notna()
    if mask is not None:
        m &= mask
    y, p = y[m], p[m]
    e = p - y
    lr = np.log(p / y)
    return dict(MAE=np.abs(e).mean(), WAPE=np.abs(e).sum() / y.sum() * 100, MAPE=np.mean(np.abs(e) / y) * 100,
                RMSLE=np.sqrt(np.mean(lr ** 2)) * 100, bias=(p.sum() / y.sum() - 1) * 100,
                dayWAPE=(lambda Y, P: np.abs(P - Y).sum() / Y.sum() * 100)(
                    y.groupby(y.index.floor("D")).sum(), p.groupby(p.index.floor("D")).sum()))
