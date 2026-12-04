# Early Warning System: data and model

This is the public half of the [Apocalypse Early Warning System](https://ews.kylemcdonald.net/). It counts
business jets in the air every half hour, forecasts how many there should be, and publishes how far the
count is above the forecast. When the wealthy leave in unusual numbers, the count runs ahead of the forecast.

Everything that decides the emergency level is here: where the data comes from, how aircraft are counted, the
forecast model with its full evaluation, and the rule that turns an excess into a level from 1 to 5. The
website, its subscriber list and the code that sends alerts live elsewhere and are not needed to check any
number this repository publishes.

## What runs

Every half hour a GitHub Actions workflow runs [`ingest/refresh.sh`](ingest/refresh.sh):

1. **Ingest.** Download the newest [adsb.fi](https://adsb.fi/) heatmap file and count the aircraft of each
   cohort airborne anywhere in it: business jets, military aircraft, and aircraft without an ICAO address.
   See [docs/data.md](docs/data.md).
2. **Forecast.** Compare each count with the model's forecast for that half hour
   ([`model/live.py`](model/live.py)). See [docs/model.md](docs/model.md).
3. **Publish.** Write the results as JSON files to a public bucket.

The forecast is a product of calendar effects:

```
jets = weekly profile × growth × season × (season × clock) × holiday effect
```

It depends only on the date and time, never on the last few days of counts, so a surge cannot pull the
forecast up after it. Each UTC month is forecast by a fit made at the start of that month from earlier data
only, which is also how the model is evaluated: over the two years to October 2026 the forecast was off by
38 jets per half hour on average (4.7% of traffic).

## The emergency level

The excess is the count minus the forecast. Level 5 starts at a threshold set from the 365 days before
today: the largest excess of that year, so only the day that set it reached level 5. (It is never less than
four times the median absolute error, which only matters for a history with no outlier.) Levels 1 to 4 divide the range from no excess to the threshold. The level never exceeds 5.

## Published files

| File | Contents |
| --- | --- |
| `dashboard.json` | business jets: current reading, a year of counts and forecasts, live aircraft |
| `military-dashboard.json`, `untracked-dashboard.json` | the same for the other cohorts |
| `signal.json` | the current business-jet reading alone |

`signal.json` is what an alerting system should read:

```json
{"v": 1, "cohort": "global_business_jet", "generatedAt": "2026-12-02T09:47:48.000Z",
 "sampledAt": "2026-12-02T09:29:30+00:00", "ready": true,
 "count": 273, "expected": 268.89, "excess": 4.11, "threshold": 281, "level": 1, "levelScore": 1.058,
 "model": {"name": "break-calendar-ridge", "key": "4308c6c41d9297df", "commit": "…", "fitOrigin": "2026-12-01T00:00:00.000Z"}}
```

`model.key` changes whenever the model code or spec changes, and `model.commit` is the commit that produced
the file. This pipeline only publishes: it holds storage credentials and nothing else, and it never contacts
the website. Whoever reads `signal.json` should check that `sampledAt` is fresh and decide for themselves
whether to act.

## Run it

```bash
uv sync
uv run python -m unittest discover -s tests -p "test_*.py"   # ~10 s
uv run python research/benchmark.py                           # time a cold start and an ordinary run
```

A full refresh without credentials, into `data/` and `tmp/` (the first run imports the aircraft registries and
fits every month, a few minutes; later runs take seconds):

```bash
PATH="$PWD/.venv/bin:$PATH" RESTORE=0 PUBLISH=0 ingest/refresh.sh
```

To reproduce the model evaluation and the explainer pages, see [docs/model.md](docs/model.md).

## Layout

- `ingest/`: adsb.fi heatmap download and parsing, aircraft cohorts, state DBs, R2 upload
- `model/`: calendar features, the fit, the production spec, the live forecast and level
- `research/`: the evaluation ladder, sweeps, series builders and the benchmark
- `series/`: the half-hourly series the model was developed on
- `explainer/`: interactive walk through the model and a zoomable actual-versus-forecast timeline
- `docs/`: [data](docs/data.md), [model](docs/model.md), [operations](docs/operations.md)
