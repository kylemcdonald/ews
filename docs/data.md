# adsb.fi heatmap data

All flight data comes from the public adsb.fi readsb heatmaps:

```text
https://globe.adsb.fi/globe_history/YYYY/MM/DD/heatmap/NN.bin.ttf
```

`NN` is the half-hour slot of the UTC day (`00`–`47`). Each file holds about 60
slices, one every 30 seconds, and needs no login. Requests ask for gzip, which
cuts the transfer by about a sixth; files are stored decompressed.

`ingest/heatmap_source.py` builds the URLs, validates payloads (slice table
plus the `0x0E7F7C9D` marker), and checks the local cache, then an optional
local mirror (`EWS_HEATMAP_ARCHIVE`), before downloading.

## What a half-hour sample measures

Every cohort is measured the same way for live refreshes and for rebuilt
history, so the baseline and the current reading are comparable:

| Cohort | Count stored in `concurrent_metrics` |
| --- | --- |
| main (business jets) | unique tracked aircraft airborne anywhere in the file |
| military | unique tracked aircraft airborne anywhere in the file |
| untracked (non-ICAO `~hex`) | unique airborne addresses anywhere in the file |

This is the count the model forecasts and every point of the published archive.
The live aircraft list still gives each aircraft's position in the newest slice.
A single slice is not used for the count: readsb does not write every aircraft
into every slice, so one slice undercounts by an amount that depends on the
slice length (about a third of the jets were missing from ADS-B Exchange's
10-second slices; adsb.fi's 30-second slices miss few). The whole-file count is
also barely affected when adsb.fi loses feeders for a minute or two.

The sample timestamp is that of the newest slice (`HH:29:30` or `HH:59:30`).

## Cohorts

`ingest/import_global_cohort.py` classifies aircraft from
[wiedehopf/tar1090-db](https://github.com/wiedehopf/tar1090-db):
`aircraft.csv.gz` (registration, ICAO type, readsb `dbFlags` for military / PIA
/ LADD, description, year, owner) and `db/icao_aircraft_types2.js` (type
description and short type such as `L2J`). The FAA cohort comes from the FAA
releasable registry.

## Rebuilding history

1. Mirror the archive (resumable; 404 slots are listed in `missing.tsv`):

   ```bash
   python3 ingest/download_adsbfi_history.py --root /path/to/adsbfi/globe_history --start-date 2023-10-30
   ```

   Three years is about 52,600 files and 490 GB. adsb.fi allows one request per
   second and temporarily blocks an IP that makes too many invalid requests
   (`403`, `404` and `429` all count), so the downloader starts at most one
   request per second across its workers, and stops on a `403` or `429`
   instead of retrying. At that rate three years takes about 15 hours. A
   40-worker burst gets an IP blocked site-wide within seconds.

2. Import cohorts into fresh DBs:

   ```bash
   python3 ingest/import_faa_cohort.py --db new/ews-main.sqlite
   python3 ingest/import_global_cohort.py --db new/ews-main.sqlite --refresh
   python3 ingest/import_global_cohort.py --db new/ews-military.sqlite --tracked-category military --tracked-source global_military_aircraft
   ```

3. Rebuild all three cohorts in one pass over the files:

   ```bash
   python3 ingest/rebuild_history.py --heatmap-root /path/to/adsbfi/globe_history --start-date 2023-10-30 \
     --main-db new/ews-main.sqlite --military-db new/ews-military.sqlite --untracked-db new/ews-untracked.sqlite
   ```

4. Run a refresh against the new DBs without touching R2
   (`RESTORE=0 PUBLISH=0 MAIN_DB_PATH=new/ews-main.sqlite ... ingest/refresh.sh`)
   to fill the live snapshot and status metadata and to fit the model.

`backfill_history.py --heatmap-root ... --workers N` does the same for a single
tracked-cohort DB.

Upload the rebuilt DBs as the R2 state (`ews-state/ews-{main,military,untracked}.sqlite`)
only as a deliberate production cutover. After that, each scheduled refresh downloads
the newest heatmap and appends one sample; no archive or heatmap cache is kept.
