"""Live forecast: turns a cohort's state DB into the published snapshot and signal.

usage: uv run python model/live.py --db data/ews-main.sqlite --output tmp/dashboard.json
           [--signal tmp/signal.json] [--endpoint main] [--cohort global_business_jet] [--refit]

Every half-hour is predicted by a fit made at the start of its UTC month from earlier data only,
exactly as in the backtest (research/evaluate.py). The model is a function of the calendar, so a
month's forecast is computed once, when the month begins, and saved in the state DB (table
`model_fits`): an ordinary run only reads counts and compares. A month is refitted when the model
code or spec changes, or with --refit.

The emergency level compares the excess over the forecast with the past year of excesses:
level 5 starts at the largest excess of the 365 days before today.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import math
import os
import sqlite3
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

HALF_HOUR = 1800
DAY = 86400
SLOTS_PER_DAY = 48
MODEL_NAME = "break-calendar-ridge"  # the name the site knows this model family by
MODEL_FILES = ("cal.py", "model.py", "joint.py", "spec.py")
HISTORY_COHORT = "global_business_jet"  # the ADS-B Exchange record was extracted for this cohort
LOOKBACK_DAYS = 365          # the published archive, the uncertainty band and the level calibration
MIN_TRAINING_DAYS = 28
MIN_LOG_STD = 0.02
EMERGENCY_LEVELS = 5
MIN_ALARM_TYPICAL_ERRORS = 4  # level 5 needs at least this many median absolute errors
PATH_POINTS = 6
SOURCE = "heatmap"

HOLIDAY_LABELS = {
    "new_year": "New Year's Day", "mlk": "Martin Luther King Jr. Day", "presidents": "Washington's Birthday",
    "easter": "Easter", "memorial": "Memorial Day", "juneteenth": "Juneteenth", "july4": "Independence Day",
    "labor": "Labor Day", "columbus": "Columbus Day", "veterans": "Veterans Day",
    "thanksgiving": "Thanksgiving", "christmas": "Christmas",
}


# ----------------------------------------------------------------------------- time helpers

def epoch(iso: str) -> float:
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def iso_z(seconds: float) -> str:
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def month_start(seconds: float) -> int:
    d = dt.datetime.fromtimestamp(seconds, dt.timezone.utc)
    return int(dt.datetime(d.year, d.month, 1, tzinfo=dt.timezone.utc).timestamp())


def next_month(seconds: float) -> int:
    d = dt.datetime.fromtimestamp(seconds, dt.timezone.utc)
    return int(dt.datetime(d.year + (d.month == 12), d.month % 12 + 1, 1, tzinfo=dt.timezone.utc).timestamp())


# ----------------------------------------------------------------------------- monthly fits

def model_key(cohort: str, first_slot: int) -> str:
    """Changes whenever the model code, the spec, or the start of the record changes."""
    h = hashlib.sha256()
    for name in MODEL_FILES:
        h.update((HERE / name).read_bytes())
    h.update(f"{cohort}:{first_slot}".encode())
    return h.hexdigest()[:16]


def ensure_table(con):
    con.execute("CREATE TABLE IF NOT EXISTS model_fits (origin TEXT PRIMARY KEY, key TEXT NOT NULL, payload BLOB NOT NULL)")


def load_fit(con, origin: int, key: str):
    row = con.execute("SELECT payload FROM model_fits WHERE origin = ? AND key = ?", (iso_z(origin), key)).fetchone()
    if not row:
        return None
    with np.load(io.BytesIO(row[0]), allow_pickle=False) as z:
        return {k: z[k] for k in z.files}


def save_fit(con, origin: int, key: str, fit: dict):
    buf = io.BytesIO()
    np.savez_compressed(buf, **fit)
    con.execute("INSERT OR REPLACE INTO model_fits (origin, key, payload) VALUES (?, ?, ?)",
                (iso_z(origin), key, buf.getvalue()))


def fit_months(slots, counts, origins, cohort, start=None, log=print):
    """Fits the model at each origin (UTC month start, seconds) on the rows before it and predicts
    that whole month. `start` is the saved fit of the month before the first origin, if any. Yields (origin, fit) with fit = expected counts per half-hour of the month, the
    log contributions of holiday terms and of the trend, and the coefficients."""
    import pandas as pd
    from model import build_frame, design, fit_predict, group_of
    from joint import joint_frame, load_adsbx, design_joint, fit_predict_joint
    from spec import final_joint, final_single

    idx = pd.to_datetime(np.asarray(slots, dtype="int64"), unit="s", utc=True)
    y = pd.Series(np.asarray(counts, dtype=float), index=idx)
    y = y[~y.index.duplicated(keep="last")].sort_index()
    y = y.where(y > 0)  # a zero is a feeder outage, and log(0) would poison the fit
    end = pd.Timestamp(next_month(origins[-1]), unit="s", tz="UTC") - pd.Timedelta(minutes=30)
    joint = cohort == HISTORY_COHORT
    if joint:
        j = final_joint()
        f = joint_frame(y, load_adsbx(), extend_to=end)
        n = int((f["src"].values == 0).sum())
        cached = design_joint(f, j, f["t"].values[:n].max())
    else:
        s = final_single()
        f = build_frame(y, extend_to=end)
        n = len(f)
        cached = design(f, s, f["t"].max())
    X, _, names = cached
    grp = np.array([group_of(name) for name in names])
    fi_index = f.index[:n]
    beta = None
    if start is not None:
        # a saved fit may have fewer columns than this design: a trend knot added since had no rows
        # before that fit's origin, so its coefficient was zero
        saved = dict(zip(str(start["names"]).split("\n"), start["beta"]))
        beta = np.array([saved.get(name, 0.0) for name in names])
    for origin in origins:
        a = pd.Timestamp(origin, unit="s", tz="UTC")
        b = pd.Timestamp(next_month(origin), unit="s", tz="UTC")
        if joint:
            _, coef = fit_predict_joint(f, j, a, cached=cached, beta0=beta)
        else:
            _, coef = fit_predict(f, s, a, cached=cached, beta0=beta)
        beta = coef.values
        m = np.nonzero((fi_index >= a) & (fi_index < b))[0]
        Xm = X[m]
        log(f"fitted {cohort} at {a:%Y-%m-%d}: {int(f['y'].values[:n][fi_index < a].size)} rows before it")
        yield origin, {
            "expected": np.exp(Xm @ beta),
            "holiday": (Xm[:, grp == "holiday"] @ beta[grp == "holiday"]).astype("float32"),
            "trend": (Xm[:, grp == "trend"] @ beta[grp == "trend"]).astype("float32"),
            "beta": beta,
            "names": np.array("\n".join(names)),
        }


def monthly_forecast(con, slots, counts, cohort, refit=False, log=print):
    """Expected count, holiday and trend log-contributions and fit origin for every half-hour from the
    first needed month to the end of the current one, as dicts keyed by slot (epoch seconds)."""
    ensure_table(con)
    first, last = int(slots[0]), int(slots[-1])
    earliest = next_month(first + MIN_TRAINING_DAYS * DAY - 1)
    origin = max(month_start(last - (LOOKBACK_DAYS + 1) * DAY), earliest)
    origins = []
    while origin <= last:
        origins.append(origin)
        origin = next_month(origin)
    if not origins:
        return {}, None
    key = model_key(cohort, first)
    fits = {} if refit else {o: load_fit(con, o, key) for o in origins}
    missing = [o for o in origins if fits.get(o) is None]
    if missing:
        # refit from the first missing month on, so every month starts from its predecessor's fit
        todo = [o for o in origins if o >= missing[0]]
        before = fits.get(origins[origins.index(todo[0]) - 1]) if todo[0] != origins[0] else None
        for o, fit in fit_months(slots, counts, todo, cohort, start=before, log=log):
            fits[o] = fit
            save_fit(con, o, key, fit)
        con.execute("DELETE FROM model_fits WHERE origin < ?", (iso_z(origins[0]),))
        con.commit()
    out = {}
    for o in origins:
        fit = fits[o]
        for i in range(len(fit["expected"])):
            out[o + i * HALF_HOUR] = (float(fit["expected"][i]), float(fit["holiday"][i]), float(fit["trend"][i]), o)
    return out, key


# ----------------------------------------------------------------------------- calendar description

class Days:
    """Per local (New York) date: nearest holiday within 5 days, break role, named day."""

    def __init__(self):
        self.cache = {}

    def get(self, slot: int):
        from zoneinfo import ZoneInfo
        d = dt.datetime.fromtimestamp(slot, ZoneInfo("America/New_York"))
        key = d.date()
        if key not in self.cache:
            self.cache[key] = self.describe(key)
        return self.cache[key], d.hour * 2 + d.minute // 30

    @staticmethod
    def describe(d: dt.date):
        import cal
        from model import _role, special_day, NORMAL_ROLE
        info = cal.break_info([d], bridge=2).join(cal.holiday_offsets([d], window=5))
        row = next(info.itertuples())
        role = _role(row)
        holiday = None
        if isinstance(row.hol, str):
            holiday = {"id": row.hol, "offset": int(row.hol_off), "date": d - dt.timedelta(int(row.hol_off))}
        special = special_day(d)
        xmas = (d - dt.date(d.year if d.month == 12 else d.year - 1, 12, 25)).days
        affected = bool(role != NORMAL_ROLE[d.weekday()] or special or holiday or -8 <= xmas <= 12)
        return {"role": role, "special": special, "holiday": holiday, "affected": affected}


# ----------------------------------------------------------------------------- levels

def level_score(excess, threshold):
    if not (threshold and threshold > 0):
        return 1.0
    return 1 + (EMERGENCY_LEVELS - 1) * min(1.0, max(0.0, excess) / threshold)


def emergency_level(excess, threshold):
    if not (threshold and threshold > 0):
        return 1
    if excess >= threshold:
        return EMERGENCY_LEVELS
    return min(EMERGENCY_LEVELS - 1, math.floor(level_score(excess, threshold)))


def alert_level(excess, threshold):
    if not (threshold and threshold > 0):
        return "normal"
    if excess >= threshold:
        return "alarm"
    return "elevated" if excess >= threshold / 2 else "normal"


def signal_of(count, expected, std, threshold):
    excess = count - expected
    score = level_score(excess, threshold)
    return {
        "divergence": excess,
        "sigmaShift": excess / std if std > 0 else 0,
        "levelScore": score,
        "gaugeValue": (score - 1) / (EMERGENCY_LEVELS - 1),
        "alertLevel": alert_level(excess, threshold),
        "emergencyLevel": emergency_level(excess, threshold),
    }


def calibrate_threshold(days, excess, today=None):
    """Level 5 starts at the largest excess of the past year: each earlier UTC day's peak excess is
    taken, and the largest of them is the threshold, so only that day reached it. Today is left out,
    so a surge is measured against the record it has to beat and stays at level 5 while above it.
    Never below a few typical errors, which only matters for a history with no outlier at all."""
    past = [e for day, e in zip(days, excess) if day != today]
    if not past:
        return None
    floor = MIN_ALARM_TYPICAL_ERRORS * (float(np.median(np.abs(past))) or 1)
    return r2(max(floor, max(past)))


def band(slots_of_day, affected, log_error):
    """Robust spread of the trailing year's out-of-sample log errors per local half-hour of the day
    (ordinary days), smoothed over neighbouring half-hours; holiday-affected days get it scaled by
    how much larger their errors are. Returns (48 values, holiday scale)."""
    ordinary = [[] for _ in range(SLOTS_PER_DAY)]
    for s, a, e in zip(slots_of_day, affected, log_error):
        if not a:
            ordinary[s].append(e)
    everything = [e for values in ordinary for e in values]
    fallback = 1.4826 * (float(np.median(everything)) if everything else 0.1)
    raw = [1.4826 * float(np.median(v)) if len(v) >= 20 else fallback for v in ordinary]
    std = [max(MIN_LOG_STD, (raw[s - 1] + 2 * raw[s] + raw[(s + 1) % SLOTS_PER_DAY]) / 4) for s in range(SLOTS_PER_DAY)]
    ratios = [e / std[s] for s, a, e in zip(slots_of_day, affected, log_error) if a]
    scale = max(1.0, float(np.median(ratios)) / 0.6745) if len(ratios) >= 10 * SLOTS_PER_DAY else 1.0
    return std, scale


# ----------------------------------------------------------------------------- state DB readers

def meta(con, key):
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def tracking_summary(con):
    row = con.execute("""
        SELECT COUNT(*),
               SUM(CASE WHEN source = 'faa_business_jet' THEN 1 ELSE 0 END),
               SUM(CASE WHEN source = 'global_business_jet' THEN 1 ELSE 0 END),
               SUM(CASE WHEN source = 'global_military_aircraft' THEN 1 ELSE 0 END),
               SUM(CASE WHEN source = 'local_watchlist' THEN 1 ELSE 0 END)
        FROM tracked_aircraft WHERE source != 'demo'""").fetchone()
    tracked, faa, glob, military, watch = (int(v or 0) for v in row)
    cohort_source = meta(con, "cohort_source")
    samples = con.execute("SELECT COUNT(*) FROM concurrent_metrics").fetchone()[0]
    if not tracked:
        if cohort_source == "non_icao_untracked" and samples:
            return {"configured": True, "trackedCount": None, "faaCount": 0, "globalCount": 0,
                    "globalMilitaryCount": 0, "watchlistCount": 0, "reason": None,
                    "source": "non_icao_untracked", "sourceLabel": "adsb.fi non-ICAO addresses",
                    "cohortType": "non_icao"}
        return {"configured": False, "trackedCount": 0, "reason": "No cohort loaded yet."}
    if military:
        source, label = "global_military_aircraft", "Global public metadata military flag"
    elif glob:
        source, label = "global_business_jet", "Global public metadata + FAA"
    elif faa:
        source, label = "faa_business_jet", "FAA registry"
    elif watch:
        source, label = "local_watchlist", "Local watchlist"
    else:
        source, label = cohort_source or "custom", "Custom"
    return {"configured": True, "trackedCount": tracked, "faaCount": faa, "globalCount": glob,
            "globalMilitaryCount": military, "watchlistCount": watch, "reason": None,
            "source": source, "sourceLabel": label, "cohortType": "military" if military else "business_jet"}


def live_aircraft(con):
    rows = con.execute("""
        SELECT hex, registration, COALESCE(label, registration, hex), observed_at, lat, lon,
               altitude_ft, ground_speed_kt, track, is_airborne
        FROM live_snapshot
        WHERE is_airborne = 1 AND source = ? AND lat IS NOT NULL AND lon IS NOT NULL
        ORDER BY observed_at DESC, 3 ASC""", (SOURCE,)).fetchall()
    paths = {}
    if rows:
        marks = ", ".join("?" * len(rows))
        for hex_, observed, lat, lon in con.execute(f"""
            SELECT hex, observed_at, lat, lon FROM (
                SELECT hex, observed_at, lat, lon,
                       ROW_NUMBER() OVER (PARTITION BY hex ORDER BY observed_at DESC) AS path_rank
                FROM observations
                WHERE source = ? AND hex IN ({marks}) AND is_airborne = 1 AND lat IS NOT NULL AND lon IS NOT NULL)
            WHERE path_rank <= ? ORDER BY hex ASC, observed_at ASC""", (SOURCE, *[r[0] for r in rows], PATH_POINTS)):
            paths.setdefault(hex_, []).append({"observedAt": observed, "lat": float(lat), "lon": float(lon)})
    return [{"hex": r[0], "registration": r[1], "label": r[2], "observed_at": r[3], "lat": r[4], "lon": r[5],
             "altitudeFt": r[6], "groundSpeedKt": r[7], "track": None if r[8] is None else float(r[8]),
             "isAirborne": bool(r[9]), "path": paths.get(r[0], [])} for r in rows]


def half_hour_models(con):
    hexes = meta(con, "half_hour_airborne_hexes")
    if hexes is None:
        return None
    return [{"label": label, "count": int(count)} for label, count in con.execute("""
        SELECT COALESCE(label, registration, hex) AS label, COUNT(*) AS count
        FROM tracked_aircraft WHERE hex IN (SELECT value FROM json_each(?))
        GROUP BY COALESCE(label, registration, hex) ORDER BY count DESC, label ASC""", (hexes,))]


def live_status(con, count):
    try:
        saved = json.loads(meta(con, "heatmap_status") or "{}")
    except ValueError:
        saved = {}
    saved.pop("rolling24hCount", None)
    stored = {"latestSampledAt": meta(con, "heatmap_sampled_at"), "latestSlotKey": meta(con, "heatmap_slot_key"),
              "latestUrl": meta(con, "heatmap_url"), "cachePath": meta(con, "heatmap_cache_path")}
    return {"provider": SOURCE, "providerLabel": "adsb.fi heatmap", "cadenceMinutes": 30, "refreshing": False,
            "nextRefreshAt": None, "lastAttemptAt": None, "lastSuccessAt": None, "lastError": None,
            "usedCache": None, "matchedCount": None, "airborneCount": None,
            **saved, **stored, "concurrentCount": count}


# ----------------------------------------------------------------------------- snapshot

def utc_day(seconds):
    return dt.datetime.fromtimestamp(seconds, dt.timezone.utc).date().isoformat()


def r2(value):
    return value if float(value).is_integer() else round(float(value), 2)


def runs(values):
    out = []
    for v in values:
        if out and out[-1][0] == v:
            out[-1][1] += 1
        else:
            out.append([v, 1])
    return out


def holiday_windows(records):
    windows = {}
    for r in records:
        h = r["day"]["holiday"]
        if not h:
            continue
        key = (h["id"], h["date"])
        t = int(round(r["time"] * 1000))
        w = windows.setdefault(key, {"start": t, "end": t + HALF_HOUR * 1000, "lo": h["offset"], "hi": h["offset"],
                                     "sum": 0.0, "n": 0})
        w["start"] = min(w["start"], t); w["end"] = max(w["end"], t + HALF_HOUR * 1000)
        w["lo"] = min(w["lo"], h["offset"]); w["hi"] = max(w["hi"], h["offset"])
        w["sum"] += math.exp(r["holiday"]); w["n"] += 1
    return [{"id": key[0], "label": HOLIDAY_LABELS.get(key[0], key[0]), "holidayDateKey": key[1].isoformat(),
             "startsAt": iso_z(w["start"] / 1000), "endsAt": iso_z(w["end"] / 1000),
             "minOffsetDays": w["lo"], "maxOffsetDays": w["hi"], "averageRatio": round(w["sum"] / w["n"], 3)}
            for key, w in sorted(windows.items(), key=lambda kv: kv[1]["start"])]


def composite(reference_iso, count, record, signal, threshold):
    """The current reading, in the shape the site reads (fields of retired models stay, as nulls)."""
    h = record["day"]["holiday"] if record else None
    ready = record is not None
    ratio = math.exp(record["holiday"]) if ready else None
    expected = record["expected"] if ready else count
    return {
        "asOf": reference_iso,
        "actualConcurrentCount": count,
        "expectedConcurrentCount": expected,
        "expectedConcurrentStdDev": record["std"] if ready else 0,
        "divergence": signal["divergence"],
        "levelScore": signal["levelScore"],
        "timeOfDayExpected": None,
        "timeOfWeekExpected": expected / ratio if ready else None,
        "calendarAdjustment": expected - expected / ratio if ready else None,
        "calendarSampleCount": 0 if ready else None,
        "calendarEffectiveWeight": (1 if h else 0) if ready else None,
        "calendarBlendWeight": (1 if h else 0) if ready else None,
        "annualRatio": None,
        "annualExpectedConcurrentCount": None,
        "dailyRatio": None,
        "rawDailyRatio": None,
        "dailyRatioReady": False if ready else None,
        "holidayId": h["id"] if h else None,
        "holidayLabel": HOLIDAY_LABELS.get(h["id"], h["id"]) if h else None,
        "holidayDateKey": h["date"].isoformat() if h else None,
        "holidayOffsetDays": h["offset"] if h else None,
        "holidaySlot": record["slot_of_day"] if h else None,
        "holidayRatio": ratio,
        "rawHolidayRatio": ratio,
        "holidayRatioStdDev": None,
        "holidayRatioReady": bool(h),
        "holidaySampleCount": 0 if ready else None,
        "holidayEffectiveWeight": (1 if h else 0) if ready else None,
        "holidayBlendWeight": (1 if h else 0) if ready else None,
        "concurrentPredictionModel": MODEL_NAME,
        "concurrentPredictionTimeZone": "America/New_York",
        "weeklySampleCount": 0 if ready else None,
        "timeOfDaySampleCount": 0 if ready else None,
        "timeOfWeekSampleCount": 0 if ready else None,
        "timeOfWeekBlendWeight": 1 if ready else None,
        "sigmaShift": signal["sigmaShift"],
        "gaugeValue": signal["gaugeValue"],
        "alertLevel": signal["alertLevel"],
        "emergencyLevel": signal["emergencyLevel"],
        "alarmExcessThreshold": threshold,
        "elevatedExcessThreshold": threshold / 2 if threshold and threshold > 0 else None,
    }


def build(con, cohort, endpoint, refit=False, now=None, log=print):
    """Returns (snapshot, signal) for a state DB."""
    rows = con.execute("SELECT sampled_at, concurrent_count FROM concurrent_metrics ORDER BY sampled_at").fetchall()
    times = np.array([epoch(r[0]) for r in rows])
    counts = np.array([float(r[1] or 0) for r in rows])
    # a count stamped hh:29:30 covers the half-hour that started at hh:00
    slots = (np.floor(times / HALF_HOUR) * HALF_HOUR).astype("int64")

    forecast, key = monthly_forecast(con, slots, counts, cohort, refit=refit, log=log) if len(rows) else ({}, None)
    days = Days()

    def record_for(slot, time, count, sampled_at):
        hit = forecast.get(int(slot))
        if hit is None:
            return None
        expected, holiday, trend, origin = hit
        day, slot_of_day = days.get(int(slot))
        return {"time": time, "sampledAt": sampled_at, "count": count, "expected": expected, "holiday": holiday,
                "trend": trend, "origin": origin, "day": day, "slot_of_day": slot_of_day}

    last = times[-1] if len(rows) else 0
    records = []
    for (sampled_at, _), time, slot, count in zip(rows, times, slots, counts):
        if time < last - LOOKBACK_DAYS * DAY:
            continue
        record = record_for(slot, time, count, sampled_at)
        records.append(record or {"time": time, "sampledAt": sampled_at, "count": count, "expected": count,
                                  "holiday": 0.0, "trend": 0.0, "origin": None, "day": days.get(int(slot))[0],
                                  "slot_of_day": days.get(int(slot))[1]})
    ready = [r for r in records if r["origin"] is not None]

    scored = [r for r in ready if r["count"] > 0]
    std_by_slot, holiday_scale = band([r["slot_of_day"] for r in scored], [r["day"]["affected"] for r in scored],
                                      [abs(math.log(r["count"] / r["expected"])) for r in scored])

    def std_of(record):
        scale = holiday_scale if record["day"]["affected"] else 1.0
        return record["expected"] * std_by_slot[record["slot_of_day"]] * scale

    for r in records:
        r["std"] = std_of(r) if r["origin"] is not None else 0.0

    # the current reading: the count stored for the live slot, or the newest one
    latest_sampled_at = meta(con, "heatmap_sampled_at")
    reference_iso = latest_sampled_at or iso_z(now or dt.datetime.now(dt.timezone.utc).timestamp())
    reference = epoch(reference_iso)
    threshold = calibrate_threshold([utc_day(r["time"]) for r in ready], [r["count"] - r["expected"] for r in ready],
                                    today=utc_day(reference))
    by_sampled_at = {r["sampledAt"]: r for r in records}
    current = by_sampled_at.get(reference_iso)
    count = current["count"] if current else (counts[-1] if len(rows) else 0.0)
    if current is None:
        slot = int(reference // HALF_HOUR * HALF_HOUR)
        current = record_for(slot, reference, count, reference_iso)
        if current:
            current["std"] = std_of(current)
    elif current["origin"] is None:
        current = None
    count = int(count)
    expected = current["expected"] if current else count
    signal = signal_of(count, expected, current["std"] if current else 0, threshold)
    comp = composite(reference_iso, count, current, signal, threshold)
    tracking = tracking_summary(con)

    archive = {"v": 1, "t0": None, "tr": [], "c": [], "p": [], "s": [], "z": []}
    if records:
        stamps = [int(round(r["time"] * 1000)) for r in records]
        archive = {
            "v": 1,
            "t0": records[0]["sampledAt"],
            "tr": runs([b - a for a, b in zip(stamps, stamps[1:])]),
            "c": [int(r["count"]) for r in records],
            "p": [r2(r["expected"]) for r in records],
            "s": [r2(r["std"]) for r in records],
            "z": [r2((r["count"] - r["expected"]) / r["std"]) if r["std"] > 0 else 0 for r in records],
        }

    generated = iso_z(now or dt.datetime.now(dt.timezone.utc).timestamp())
    model = {"name": MODEL_NAME, "key": key, "commit": os.environ.get("GITHUB_SHA"),
             "fitOrigin": iso_z(current["origin"]) if current else None}
    snapshot = {
        "mode": "configured" if tracking["configured"] else "empty",
        "warning": None if tracking["configured"] else tracking["reason"],
        "cohort": tracking,
        "watchlist": tracking,
        "liveStatus": live_status(con, count),
        "current": {
            "asOf": reference_iso,
            "concurrentCount": count,
            "baselineMean": comp["expectedConcurrentCount"],
            "baselineStdDev": comp["expectedConcurrentStdDev"],
            "divergence": signal["divergence"],
            "zScore": signal["sigmaShift"],
            "levelScore": signal["levelScore"],
            "gaugeValue": signal["gaugeValue"],
            "alertLevel": signal["alertLevel"],
            "emergencyLevel": signal["emergencyLevel"],
            "alarmExcessThreshold": threshold,
            "elevatedExcessThreshold": comp["elevatedExcessThreshold"],
        },
        "signals": {"composite": comp},
        "liveAircraft": live_aircraft(con),
        "halfHourModels": half_hour_models(con),
        "trends": {"archive": archive, "holidayWindows": holiday_windows(ready)},
        "snapshotGeneratedAt": generated,
        "page": {"enabled": True, "endpoint": endpoint, "cohort": cohort, "predictionModel": MODEL_NAME,
                 "predictionTimeZone": "America/New_York", "model": model},
    }
    # the few numbers an alerting system needs, so it never has to parse (or trust) the full snapshot
    signal_doc = {
        "v": 1,
        "cohort": cohort,
        "generatedAt": generated,
        "sampledAt": reference_iso,
        "ready": current is not None and threshold is not None,
        "count": count,
        "expected": round(expected, 2),
        "excess": round(count - expected, 2),
        "threshold": threshold,
        "level": signal["emergencyLevel"],
        "levelScore": round(signal["levelScore"], 3),
        "model": model,
    }
    return snapshot, signal_doc


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--signal", help="also write the small signal file here")
    ap.add_argument("--endpoint", default="main")
    ap.add_argument("--cohort", default="global_business_jet")
    ap.add_argument("--refit", action="store_true", help="discard the saved monthly fits")
    a = ap.parse_args()
    con = sqlite3.connect(a.db)
    snapshot, signal = build(con, a.cohort, a.endpoint, refit=a.refit, log=lambda m: print(m, file=sys.stderr, flush=True))
    con.close()
    Path(a.output).parent.mkdir(parents=True, exist_ok=True)
    Path(a.output).write_text(json.dumps(snapshot, separators=(",", ":"), allow_nan=False) + "\n")
    if a.signal:
        Path(a.signal).write_text(json.dumps(signal, separators=(",", ":"), allow_nan=False) + "\n")
    print(json.dumps({"ok": True, "output": a.output, "asOf": signal["sampledAt"], "count": signal["count"],
                      "expected": signal["expected"], "threshold": signal["threshold"], "level": signal["level"]}))


if __name__ == "__main__":
    main()
