"""Calendar helpers: US holidays, observed dates, and 'break' structure."""
from __future__ import annotations
import datetime as dt
from functools import lru_cache
import numpy as np
import pandas as pd

D = dt.date


def nth_weekday(year, month, weekday, n):
    """n-th weekday (Mon=0) of month; n=-1 for last."""
    if n > 0:
        d = D(year, month, 1)
        d += dt.timedelta((weekday - d.weekday()) % 7)
        return d + dt.timedelta(7 * (n - 1))
    d = D(year + (month == 12), month % 12 + 1, 1) - dt.timedelta(1)
    return d - dt.timedelta((d.weekday() - weekday) % 7)


def easter(year):
    a = year % 19; b = year // 100; c = year % 100
    d = b // 4; e = b % 4; f = (b + 8) // 25; g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30; i = c // 4; k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7; m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31; day = (h + l - 7 * m + 114) % 31 + 1
    return D(year, month, day)


def observed(d):
    return d - dt.timedelta(1) if d.weekday() == 5 else d + dt.timedelta(1) if d.weekday() == 6 else d


def us_holidays(year):
    """Major US holidays: id -> anchor date."""
    tg = nth_weekday(year, 11, 3, 4)
    return {
        "new_year": D(year, 1, 1),
        "mlk": nth_weekday(year, 1, 0, 3),
        "presidents": nth_weekday(year, 2, 0, 3),
        "easter": easter(year),
        "memorial": nth_weekday(year, 5, 0, -1),
        "juneteenth": D(year, 6, 19),
        "july4": D(year, 7, 4),
        "labor": nth_weekday(year, 9, 0, 1),
        "columbus": nth_weekday(year, 10, 0, 2),
        "veterans": D(year, 11, 11),
        "thanksgiving": tg,
        "christmas": D(year, 12, 25),
    }


# Holidays where most of the business-aviation clientele actually takes the day off.
DAY_OFF_HOLIDAYS = {"new_year", "memorial", "july4", "labor", "thanksgiving", "christmas"}
# Minor federal holidays: banks/government off but most businesses work.
MINOR_HOLIDAYS = {"mlk", "presidents", "juneteenth", "columbus", "veterans"}


@lru_cache(None)
def days_off(year, include_minor=False):
    """Set of extra non-work days (besides weekends) in a year."""
    s = set()
    for k, d in list(us_holidays(year).items()) + list(us_holidays(year + 1).items()):
        if k == "easter":
            continue
        if k in DAY_OFF_HOLIDAYS or (include_minor and k in MINOR_HOLIDAYS):
            s.add(d); s.add(observed(d))
    tg = us_holidays(year)["thanksgiving"]
    s.add(tg + dt.timedelta(1))           # Black Friday
    s.add(D(year, 12, 24))                 # Christmas Eve
    s.add(D(year, 12, 31))                 # New Year's Eve
    return s


def is_off(d, include_minor=False, bridge=True):
    if d.weekday() >= 5:
        return True
    return d in days_off(d.year, include_minor) or d in days_off(d.year - 1, include_minor)


def break_info(dates, include_minor=False, christmas_week_off=True, bridge=0):
    """For each date, describe its position in the run of non-work days ('break').

    Returns DataFrame with: off (bool), brk_len (length of the break the day is in / adjacent to),
    pos (0-based index in break), to_end (days remaining), days_before (days until next break
    start if workday), days_after (days since last break end if workday), next_len, prev_len.
    """
    dates = [pd.Timestamp(x).date() for x in dates]
    lo, hi = min(dates) - dt.timedelta(30), max(dates) + dt.timedelta(30)
    all_days = [lo + dt.timedelta(i) for i in range((hi - lo).days + 1)]

    def off(d):
        o = is_off(d, include_minor)
        if christmas_week_off and not o:
            # Dec 26-30 workdays: treat as off (the whole week is a de-facto break)
            if d.month == 12 and 26 <= d.day <= 30:
                o = True
        return o

    offv = np.array([off(d) for d in all_days])
    if bridge:
        # bridge days: a run of <= `bridge` workdays squeezed between a holiday and a weekend
        # is taken off (e.g. Fri Jan 2 after a Thursday New Year)
        hol = np.array([off(d) and d.weekday() < 5 for d in all_days])
        i = 0
        while i < len(all_days):
            if offv[i]:
                i += 1; continue
            j = i
            while j + 1 < len(all_days) and not offv[j + 1]:
                j += 1
            if 0 < i and j + 1 < len(all_days) and j - i + 1 <= bridge and (hol[i - 1] or hol[j + 1]):
                offv[i:j + 1] = True
            i = j + 1
    n = len(all_days)
    run_id = np.zeros(n, int); start = np.zeros(n, int); end = np.zeros(n, int)
    i = 0; rid = 0
    while i < n:
        j = i
        while j + 1 < n and offv[j + 1] == offv[i]:
            j += 1
        run_id[i:j + 1] = rid; start[i:j + 1] = i; end[i:j + 1] = j
        rid += 1; i = j + 1
    rows = {}
    for idx, d in enumerate(all_days):
        L = end[idx] - start[idx] + 1
        if offv[idx]:
            nxt = prv = L
            rows[d] = dict(off=True, brk_len=L, pos=idx - start[idx], to_end=end[idx] - idx,
                           prev_len=L, next_len=L, days_before=0, days_after=0)
        else:
            # adjacent breaks
            nxt_len = (end[end[idx] + 1] - (end[idx] + 1) + 1) if end[idx] + 1 < n else 2
            prv_len = (start[idx] - 1 - start[start[idx] - 1] + 1) if start[idx] - 1 >= 0 else 2
            rows[d] = dict(off=False, brk_len=0, pos=idx - start[idx], to_end=end[idx] - idx,
                           prev_len=prv_len, next_len=nxt_len,
                           days_before=end[idx] - idx + 1, days_after=idx - start[idx] + 1)
    return pd.DataFrame([rows[d] for d in dates], index=pd.Index(dates, name="date"))


def holiday_offsets(dates, window=10):
    """For each date: nearest US holiday id and signed day offset within +-window."""
    out_id, out_off = [], []
    cache = {}
    for x in dates:
        d = pd.Timestamp(x).date()
        best = (None, None)
        for y in (d.year - 1, d.year, d.year + 1):
            if y not in cache:
                cache[y] = us_holidays(y)
            for k, hd in cache[y].items():
                o = (d - hd).days
                if abs(o) <= window and (best[1] is None or abs(o) < abs(best[1])):
                    best = (k, o)
        out_id.append(best[0]); out_off.append(best[1])
    return pd.DataFrame({"hol": out_id, "hol_off": out_off}, index=pd.Index([pd.Timestamp(x).date() for x in dates], name="date"))


# Jewish holidays (Gregorian date of the first full day; the holiday starts the evening before).
# From the Hebrew calendar (convertdate.hebrew), hardcoded to avoid a dependency; tests/test_calendar.py
# fails when the tables are about to run out.
ROSH_HASHANAH = [D(2020, 9, 19), D(2021, 9, 7), D(2022, 9, 26), D(2023, 9, 16), D(2024, 10, 3),
                 D(2025, 9, 23), D(2026, 9, 12), D(2027, 10, 2), D(2028, 9, 21), D(2029, 9, 10),
                 D(2030, 9, 28), D(2031, 9, 18), D(2032, 9, 6), D(2033, 9, 24), D(2034, 9, 14),
                 D(2035, 10, 4), D(2036, 9, 22), D(2037, 9, 10), D(2038, 9, 30), D(2039, 9, 19),
                 D(2040, 9, 8)]
YOM_KIPPUR = [D(2020, 9, 28), D(2021, 9, 16), D(2022, 10, 5), D(2023, 9, 25), D(2024, 10, 12),
              D(2025, 10, 2), D(2026, 9, 21), D(2027, 10, 11), D(2028, 9, 30), D(2029, 9, 19),
              D(2030, 10, 7), D(2031, 9, 27), D(2032, 9, 15), D(2033, 10, 3), D(2034, 9, 23),
              D(2035, 10, 13), D(2036, 10, 1), D(2037, 9, 19), D(2038, 10, 9), D(2039, 9, 28),
              D(2040, 9, 17)]
PASSOVER = [D(2020, 4, 9), D(2021, 3, 28), D(2022, 4, 16), D(2023, 4, 6), D(2024, 4, 23), D(2025, 4, 13),
            D(2026, 4, 2), D(2027, 4, 22), D(2028, 4, 11), D(2029, 3, 31), D(2030, 4, 18), D(2031, 4, 8),
            D(2032, 3, 27), D(2033, 4, 14), D(2034, 4, 4), D(2035, 4, 24), D(2036, 4, 12), D(2037, 3, 31),
            D(2038, 4, 20), D(2039, 4, 9), D(2040, 3, 29)]


@lru_cache(None)
def _jewish_days():
    out = {}
    for d in ROSH_HASHANAH:
        out[d - dt.timedelta(1)] = "erev_rh"; out[d] = "rh1"; out[d + dt.timedelta(1)] = "rh2"
    for d in YOM_KIPPUR:
        out[d - dt.timedelta(1)] = "erev_yk"; out[d] = "yk"
    for d in PASSOVER:
        out[d - dt.timedelta(1)] = "erev_pesach"; out[d] = "pesach1"; out[d + dt.timedelta(1)] = "pesach2"
    return out


def jewish_day(d):
    return _jewish_days().get(d)
