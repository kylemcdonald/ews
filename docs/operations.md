# Operations

## Workflows

| Workflow | Trigger | Does |
| --- | --- | --- |
| `refresh-live-data.yml` | dispatched every half hour | ingest, forecast, publish |
| `refresh-daily-history.yml` | dispatched once a day | the same, after re-importing the aircraft registries |
| `test.yml` | pushes and pull requests | unit tests |
| `benchmark.yml` | manual | times the forecast on a runner |

The refresh workflows run only when dispatched. GitHub's own cron is too irregular for a half-hourly job, so
an external scheduler calls `POST /repos/{owner}/{repo}/actions/workflows/{file}/dispatches` with a token
limited to Actions on this repository. Both refreshes share one concurrency group: they queue instead of
overlapping, and a running refresh is never cancelled.

## Credentials

The refresh needs three repository secrets and nothing else:

| Secret | Value |
| --- | --- |
| `R2_ACCOUNT_ID` | Cloudflare account id |
| `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` | an R2 API token with Object Read & Write on the state and public buckets only |

The token cannot deploy the website, read its database, or call its API. Pull requests from forks never
receive secrets, and the refresh workflows do not run on pull requests at all. Actions are pinned to commits.

Two optional repository variables, `STATE_PREFIX` and `PUBLIC_PREFIX`, make a refresh read and write under a
prefix (for example `staging/`), so a change can run beside production before it replaces it.

## State

Each cohort keeps one SQLite file in the state bucket (`ews-{main,military,untracked}.sqlite`), downloaded at
the start of a refresh and uploaded at the end. It holds the half-hourly counts, the tracked aircraft, the
newest positions, and the saved monthly fits (`model_fits`, about 60 KB per month).

A fit is saved under a key derived from the model code and spec. After any change to `model/cal.py`,
`model/model.py`, `model/joint.py` or `model/spec.py` the next refresh refits the trailing year (see the
benchmark for how long that takes) and later refreshes are fast again. `model/live.py --refit` forces it.

## Speed

Measured with `benchmark.yml` on a 2-core GitHub runner (December 2026), per cohort:

| | Business jets (joint fit) | Other cohorts |
| --- | --- | --- |
| Ordinary refresh: read counts, compare, write the snapshot | 0.6 s | 0.6 s |
| First refresh of a month: one fit | 9 s | 5 s |
| After a model change: 13 monthly fits | 80 s | 42 s |

Installing the three dependencies (numpy, pandas, scipy) takes about 2 s with uv. The cohorts run in
parallel, so the forecast adds under a second to an ordinary refresh; the rest is downloading the heatmap
and moving the state DBs.

## Cost

A public repository's Actions minutes are free, and the buckets hold about 100 MB, inside R2's free 10 GB.
