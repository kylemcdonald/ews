# The forecast model

A heuristic baseline for the number of business jets airborne in each 30-minute window
(`series/business-jets-half-hourly.csv`: unique jets seen by adsb.fi, Jan 2023 – Nov 2026; the model uses rows from
Oct 30, 2023 on, the range the live pipeline covers, and `research/build_adsbfi_series.py` adds the earlier 2023 rows).
It also learns from a longer, denser record: `series/adsbx-business-jets-half-hourly.csv`, business jets in the air
according to ADS-B Exchange takeoffs and landings, May 2020 – Oct 2026 (built from a private ledger of ADS-B Exchange flights; its archive closed to automated access in October 2026, so this record is fixed).
`series/regions-half-hourly.csv` splits every adsb.fi half-hour by region (US East, US Central, US West, Europe, other)
into business jets, airliners and all other aircraft; it backs the diagnostics below.

The forecast is `exp(Xβ)`, so in counts it is a product of multipliers:

```
jets = weekly profile × growth × season × (season × clock) × holiday effect
```

The final fit minimizes the absolute error in aircraft, `Σ w·|y − exp(Xβ)|` (Huber with a 5-aircraft corner),
plus ridge penalties, by damped Gauss-Newton. A 10% miss at the afternoon peak now costs several times a 10% miss
at 3am; under squared log error they cost the same. `Spec(loss="log")` still gives the earlier log-space fit.

## Main ideas

- **Local-clock weekly profile.** 336 half-hour slots in New York local time. Using local time instead of UTC
  is worth ~2 points of WAPE, because US and European flying both follow their own DST clocks.
- **Bending, recency-weighted growth.** A linear trend plus quarterly hinge knots, with a 1-year half-life on the
  training weights. Feeder growth was faster in 2025 than in 2026.
- **Holidays as long weekends.** Every date gets a *break role*: getaway day, first/middle/last day off,
  back-to-work, plus the length of the break. Each role learns one effect, shared across all holidays, with
  its own daily shape. Named days (Thanksgiving, Christmas Eve, NYE, Easter, Mother's Day, Super Bowl,
  Halloween…) and a heavily shrunk per-holiday ±5-day offset term go on top. The Friday 6 days before
  Thanksgiving, when weeklong trips start, is a named day too: it runs 8–13% above a normal Friday every year
  since 2020, mostly from 3–9pm, and sits just outside the offset window. Rosh Hashanah, Yom Kippur and the first days of Passover get two
  shared effects (the holiday and its eve), on workdays only: on a weekday they cut flying 6–12%, on a weekend
  they do nothing. Between Dec 17 and Jan 6
  the weekday pattern gets its own terms (Saturdays become travel days). Bridge days (≤2 workdays between
  a holiday and a weekend, e.g. Fri Jan 2 after a Thursday New Year) count as days off. That makes the
  Sunday after New Year's the fly-home day of a long break, not an ordinary Sunday.
- **Holiday travel happens in US hours.** When a day is busier or quieter than usual, overnight New York
  (European daytime) barely moves, and the US afternoon and evening move about 1.3× as much as the day as a whole.
  All holiday level effects follow one shared sensitivity curve s(t), estimated from the first year,
  so busy return days get a longer evening tail instead of just a taller peak.
- **A finer calendar.** Each weekday has its own yearly cycle (8 harmonics), the first week of every month
  runs 2–4% low, and the weeks around Easter get their own levels. See "What the finer calendar (L13) adds".
- **Season × clock interactions.** The daily curve and the weekday mix shift through the year. Overnight New
  York hours, which are European morning, run 10–15% high in summer. There is also a DST-mismatch block for the weeks when
  US and EU clocks disagree.

- **A second network as a teacher.** The model's adsb.fi rows start in Oct 2023, so the adsb.fi-only model has seen each
  holiday two or three times. The `adsbx-proxy` ledger has every takeoff and landing from ADS-B Exchange
  heatmaps since May 2020. Counting each business jet as airborne from takeoff to landing (unpaired endpoints
  get the median 89-minute flight) also counts jets over oceans or outside coverage. The final model stacks
  both series in one regression. Holidays, season and clock effects are shared. ADS-B Exchange gets its own
  growth trend and weekly-profile offset, which is the translation between the networks: adsb.fi sees
  about 81% as many jets as ADS-B Exchange has airborne, 85% in the US afternoon but only 65–73% overnight
  New York time. Only adsb.fi rows are scored or forecast; ADS-B Exchange's archive closed to automated
  access on 2026-10-28, and the ledger switched to the adsb.fi mirror at 14:00 UTC that day.

## Evaluation

Rolling-origin backtest: refit on the 1st of every month using only earlier data, then predict that whole month.
The main metric is mean absolute error (MAE) in jets per half-hour. WAPE is the same error as a share of the
actual count.

| step | idea | Y1 jets (Nov 24–Oct 25) | Y2 jets (Nov 25–Oct 26) | Y2 WAPE |
|---|---|---|---|---|
| L0 | time of day only | 130.1 | 153.6 | 18.8% |
| L2 | weekly profile (local time) | 97.6 | 124.5 | 15.2% |
| L3 | + linear growth | 77.7 | 83.0 | 10.1% |
| L5 | + bending growth + annual season | 76.5 | 81.3 | 9.9% |
| L6 | + per-holiday day multipliers (ews-like) | 66.6 | 68.0 | 8.3% |
| L7 | + break roles (with bridge days), named days, holiday daily shapes | 58.7 | 55.9 | 6.8% |
| L8 | + Christmas-break weekdays | 56.8 | 52.8 | 6.5% |
| L9 | + season × clock interactions (best adsb.fi-only model) | 50.0 | 44.1 | 5.4% |
| L10 | + learn jointly from ADS-B Exchange history, Huber-robust log fit | 40.9 | 41.7 | 5.1% |
| L11 | + minimize absolute error, retuned | 40.6 | 41.4 | 5.1% |
| L12 | + Jewish holidays on workdays | 40.1 | 41.4 | 5.1% |
| L13 | + finer calendar: weekday yearly cycles, start of month, Easter weeks (**final**) | 37.6 | 38.7 | 4.7% |

**What the finer calendar (L13) adds.** L13 minus L12 is about −2.6 jets in both years, and the error of the
daily total drops from 3.4% to 3.0% in year 2. Against the model before this round (40.8 / 41.8, without the
event days below) the gain is −3.1 jets [−4.4, −1.9] (paired bootstrap over weeks), with 22 of 24 months better.
A cold fit on all the data takes about 15% longer (8.9 s against 7.4 s on one core; 84 more columns).
Nearly all of the gain is on normal days; holiday days don't change. The parts, each removed from the final model
(Y1 / Y2 jets, final 37.6 / 38.7):

- **Each weekday's own yearly cycle, 8 harmonics instead of 3** (its time-of-day part stays at 3): 39.6 / 40.5
  without. With 5 harmonics 38.8 / 39.4; with 12, 38.2 / 38.4 but holiday days get worse. These terms contain
  the plain yearly cycle, so its own harmonic count no longer matters.
- **Start of the month.** The first week of every month runs low, whatever the weekday: the 2nd by 4.3%, then
  3.6%, 3.1%, 2.1%, 1.7% through the 6th. It shows on both networks and in 2020–2022 as well as 2023–2026;
  the cause is unknown. One level for each of days 1–7: 37.9 / 39.4 without.
- **Weeks around Easter.** Spring break moves with Easter and the yearly cycle can't follow it, so March 2025 and
  April 2026 were over-predicted by 3–4%. One level for each week from 4 before to 2 after Easter week
  (Easter week itself is +8%, two weeks before +5%): 37.6 / 39.1 without.
- **Four event days**, named like the holidays: Masters week Tuesday–Saturday (+4%) and the Monday after (+9%),
  the Sunday after the Kentucky Derby (+10%), the Monday after Monterey Car Week (+6%), and the Sunday that ends
  Presidents' Day week (+15%). 38.3 / 39.1 without. They were picked by scanning six years of daily residuals for
  days that repeat, then tested one at a time in the backtest. Rejected because they didn't help in both years:
  Valentine's Day, Super Bowl Saturday, and the third Friday and Saturday of December (school lets out; it made
  December 2024 worse because the Christmas offsets already cover it that year).

Retuning the holiday shrinkage, both half-lives, the trend stiffness and the ADS-B Exchange row weight for the
new model moved nothing by more than 0.1 jets.

**What the absolute-error fit changed.** MAE barely moved: L11 minus L10 was −0.27 jets over both years, with a
95% interval of −1.04 to +0.47 (paired bootstrap over weeks), so that gain can't be told from zero. The clear
change is bias. Year 2 over-prediction drops from +9 jets (1.1%) to about +3 (0.4%), which matters for a
baseline meant to reveal unusual traffic. Holiday days improve in year 1 (57.8 → 54.8 jets) and get slightly
worse in year 2 (45.8 → 46.8).

The numbers in this and the next three paragraphs are from before L13 and its event days, when L11 scored
41.1 / 41.8 and L12 40.8 / 41.8.

The joint model helps most where adsb.fi history is thinnest: holiday days in year 1 go from 84.4 jets (11.8%)
at L9 to 54.8 (7.6%) at L11. Sharing holidays is the key part. With holidays learned from adsb.fi alone, the
joint model scores 47.7 / 43.4 jets. With the true daily level known in hindsight, 32.1 jets (3.9%) of error
would still remain in year 2, so most of what's left lives within days (see "What's left in the error"). The full ladder and 47
alternative hypotheses are in the explainer.

The named pre-Thanksgiving Friday is learned from ADS-B Exchange's 2020–2023 Thanksgivings before it is ever
scored, so its gain is out of sample. On that Friday the error drops from 101 to 20 jets per half-hour in 2024 and from 128
to 35 in 2025. Over both years that is −0.14 jets [−0.50, +0.14], too small to resolve, since it is 2 days out of 730.

The Jewish holidays work the same way: ADS-B Exchange supplies the 2020–2023 occurrences. Yom Kippur 2025
(a Thursday) drops from 115 to 86 jets of error, the Rosh Hashanah days that September from about 55 to 38, and
Passover 2026 (Wed–Fri) from about 60 to 34; the eve of Rosh Hashanah 2026, a Friday, gets worse (36 → 67).
Over both years L12 minus L11 is −0.19 jets [−0.50, +0.07]. A first version with a separate effect per day and
weekday/weekend made things worse (Y2 42.2): with one or two instances each, effects like "eve of Passover on a
Saturday" learned wild values.

Tried for the absolute-error model, with no useful gain:

- **The 9 extra months of 2023 adsb.fi data.** 41.1 / 41.9 jets, against 41.1 / 41.8 for the final model.
  adsb.fi's share of ADS-B Exchange's count also swung that year (70% to 86%, then 79%). The rows stay in the
  CSV, but `FI_START` starts the model at 2023-10-30.
- **Weekly re-leveling from recent residuals.** No useful gain in either year. Dropping it also means nothing
  in the forecast can absorb a 1–2 day surge between monthly refits.
- **Refitting weekly instead of monthly.** 40.6 / 42.0 jets, so it helps year 1 a little and year 2 not at all
  (with L13: 37.4 / 38.6 against 37.6 / 38.7).

## What's left in the error

The year-2 error is 38.7 jets per half-hour; 31.9 would remain even if each day's true level were known, and
the model fitted in-sample to all the data still misses by 4.1%. Very little of that is counting noise. The
half-hour-to-half-hour jitter of the residual is only about 9.5 jets; a miss persists (correlation 0.93 with the
miss 30 minutes later, 0.51 four hours later, 0.25 a day later). Split by region, the half-hourly residuals
of US East, US Central, US West and Europe are nearly unrelated (correlations 0.03–0.27), while their daily
residuals move together (0.57–0.77 across the US). So the remaining error is the shape of the day bending
for hours at a time in each region, on top of national day-to-day swings. The biggest single days are
storms (Jan 25, 2026: −36%) and one-off events: the inauguration, the national day of mourning on Jan 9, 2025,
and the FAA-ordered airline cuts during the November 2025 shutdown (+8–10% for five days). Those are the
kind of excess a baseline should leave visible.

Tried in the round before L13, with no useful gain (all scores Y1 / Y2 jets, against 40.8 / 41.8 for L12 then):

- **Regional bottom-up.** Each region modeled on its own local clock, forecasts summed (adsb.fi-only L9
  spec): 52.2 / 43.8 against 50.7 / 44.4 for the same spec on the total. All on the New York clock: 52.3 / 43.9.
  The season × clock terms already capture the regional mix, and regional errors largely cancel in the sum.
- **Same-half-hour traffic as a covariate.** Airliner and other-aircraft counts per region against their own
  level at the same local half-hour in the previous four weeks, times the region's share of jets: 40.6 / 41.6,
  −0.38 jets [−0.83, +0.04]. Modeled the same way as the jets, airliner and general-aviation residuals
  correlate only 0.0–0.3 with the jets' residuals, so coverage gaps and airspace disruptions explain little of
  the error. Even the Jan 25 storm, when US East airliners ran 61% below normal, moves the forecast only from
  754 to 722 (actual 483): the absolute loss gives little weight to a handful of extreme half-hours. Counting
  all aircraft instead looks better (40.2 / 41.4) only because that count includes the jets themselves.
- **Growth that differs by time of day** (US vs European hours): 41.3 / 41.6.
- **European holidays, ski week, extra London/UTC clock curves:** within ±0.05.
- **Averaging the absolute-error and log fits:** 40.4 / 41.7, −0.44 [−0.86, −0.05] against L11. A real but
  small gain, and it doubles year-2 bias (+3 → +6 jets), so the final model stays a single absolute-error fit.

## Run

```bash
uv sync
# optional: rebuild the ADS-B Exchange series (needs the flight ledger, ADSBX_EVENTS=path/to/events.sqlite, ~1 min)
uv run python research/extract_adsbx.py        # -> data/adsbx_endpoints.parquet
uv run python research/build_adsbx_series.py   # -> series/adsbx-business-jets-half-hourly.csv
# optional: add adsb.fi rows from a local heatmap mirror (fetch it with ingest/download_adsbfi_history.py)
uv run python research/build_adsbfi_series.py --start 2023-01-29 --end 2023-10-30 --root DIR
# optional: rebuild series/regions-half-hourly.csv from the adsb.fi heatmap mirror (~10 min, 490 GB read once)
uv run python research/extract_heatmaps.py      # -> data/heatmaps/ (per-jet positions, coverage counts)
uv run python research/regions.py               # -> series/regions-half-hourly.csv
OMP_NUM_THREADS=1 WORKERS=8 uv run python research/evaluate.py   # ~12 min on 8 processes, writes explainer/data.json
OMP_NUM_THREADS=1 uv run python research/export_timeline.py         # ~2 min, writes explainer/timeline.json
cd explainer && python3 -m http.server 8782 --bind ::
```

- `model/model.py`: features, log and absolute-error fits, backtest
- `model/cal.py`: US holidays and break structure
- `model/joint.py`: the joint adsb.fi + ADS-B Exchange model
- `model/spec.py`: the spec that runs in production
- `model/live.py`: the live forecast, emergency level and published snapshot (see the README)
- `research/extract_adsbx.py`, `research/build_adsbx_series.py`: ADS-B Exchange endpoints → airborne series
- `research/build_adsbfi_series.py`: adsb.fi heatmaps → rows of the half-hourly CSV
- `research/extract_heatmaps.py`, `research/regions.py`: adsb.fi heatmaps → per-jet positions and regional jet,
  airliner and other-aircraft counts; same-half-hour traffic covariates
- `research/regional.py`: the regional bottom-up experiment
- `research/evaluate.py`: hypothesis ladder, alternatives, export
- `research/export_timeline.py`: actual vs predicted for the whole history (monthly out-of-sample refits from Jan 2024,
  plus an in-sample fit) for `explainer/timeline.html`, a zoomable timeline with a deviation row
- `research/tune_abs.py`: settings sweeps for the final model
