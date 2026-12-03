#!/usr/bin/env bash
# One refresh of the three cohorts: restore state from R2, ingest the newest adsb.fi heatmaps,
# forecast, and publish the snapshots. Run by .github/workflows/refresh-*.yml.
#
#   REFRESH_METADATA=1  also re-import the aircraft registries (the daily run)
#   PUBLISH=0           stop before uploading anything (local dry run)
#   PUBLIC_PREFIX=x/    publish snapshots under a prefix of the public bucket (staging)
#
# This script only ever talks to adsb.fi, the registries and R2. It holds no credentials for,
# and never calls, the website that reads what it publishes.
set -euo pipefail

: "${STATE_BUCKET:=ews-state}" "${PUBLIC_BUCKET:=ews-public}" "${PUBLIC_PREFIX:=}" "${STATE_PREFIX:=}"
: "${MAIN_DB_PATH:=data/ews-main.sqlite}" "${MILITARY_DB_PATH:=data/ews-military.sqlite}" "${UNTRACKED_DB_PATH:=data/ews-untracked.sqlite}"
: "${REFRESH_METADATA:=0}" "${PUBLISH:=1}" "${RESTORE:=1}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${HERE}/.."
mkdir -p data tmp
rm -f tmp/heatmaps-ready

# Returns 1 when the object does not exist; exits the cohort's subshell on any other failure, so a
# state DB is seeded only when R2 says there is none.
restore() {
  [ "${RESTORE}" = 1 ] || { [ -e "$2" ]; return; }
  local status=0
  python3 ingest/r2.py get "${STATE_BUCKET}/${STATE_PREFIX}$1" "$2" || status=$?
  case "$status" in
    0) return 0 ;;
    2) return 1 ;;
    *) echo "Could not restore $1 from R2."; exit "$status" ;;
  esac
}

# Main fetches the new heatmaps into the shared cache; the other cohorts wait for it so adsb.fi
# serves each file once. They still fetch on their own if main fails.
wait_for_heatmaps() {
  for _ in $(seq 600); do
    [ -e tmp/heatmaps-ready ] && return 0
    sleep 0.1
  done
}

refresh_main() (
  set -euo pipefail
  trap 'touch tmp/heatmaps-ready' EXIT
  if ! restore ews-main.sqlite "${MAIN_DB_PATH}"; then
    echo "No main state in R2; seeding a new DB."
    python3 ingest/import_faa_cohort.py --db "${MAIN_DB_PATH}"
    python3 ingest/import_global_cohort.py --db "${MAIN_DB_PATH}"
  elif [ "${REFRESH_METADATA}" = 1 ]; then
    python3 ingest/import_faa_cohort.py --db "${MAIN_DB_PATH}"
    python3 ingest/import_global_cohort.py --db "${MAIN_DB_PATH}" --refresh
  fi
  python3 ingest/update_latest_heatmap.py --db "${MAIN_DB_PATH}" --fill-recent-slots
  touch tmp/heatmaps-ready
  python3 model/live.py --db "${MAIN_DB_PATH}" --output tmp/dashboard.json --signal tmp/signal.json --endpoint main --cohort global_business_jet
)

refresh_military() (
  set -euo pipefail
  if ! restore ews-military.sqlite "${MILITARY_DB_PATH}"; then
    echo "No military state in R2; seeding a new DB."
    python3 ingest/import_global_cohort.py --db "${MILITARY_DB_PATH}" --tracked-category military --tracked-source global_military_aircraft
  elif [ "${REFRESH_METADATA}" = 1 ]; then
    python3 ingest/import_global_cohort.py --db "${MILITARY_DB_PATH}" --tracked-category military --tracked-source global_military_aircraft --refresh
  fi
  wait_for_heatmaps
  python3 ingest/update_latest_heatmap.py --db "${MILITARY_DB_PATH}" --fill-recent-slots
  python3 model/live.py --db "${MILITARY_DB_PATH}" --output tmp/military-dashboard.json --endpoint military --cohort global_military_aircraft
)

refresh_untracked() (
  set -euo pipefail
  # A missing untracked DB is created by the refresh itself.
  restore ews-untracked.sqlite "${UNTRACKED_DB_PATH}" || echo "No untracked state in R2; starting a new DB."
  wait_for_heatmaps
  python3 ingest/track_non_icao_hex.py --db "${UNTRACKED_DB_PATH}" --latest-live --cache-dir data/cache/heatmaps_live --replace-live-snapshot --fill-recent-slots
  python3 model/live.py --db "${UNTRACKED_DB_PATH}" --output tmp/untracked-dashboard.json --endpoint untracked --cohort non_icao_untracked
)

# The three cohorts use separate DBs, so they run in parallel.
declare -A PIDS
for cohort in main military untracked; do
  "refresh_${cohort}" > "tmp/refresh-${cohort}.log" 2>&1 &
  PIDS[$cohort]=$!
done
FAILED=0
for cohort in main military untracked; do
  STATUS=0
  wait "${PIDS[$cohort]}" || STATUS=$?
  echo "::group::${cohort} (exit ${STATUS})"
  cat "tmp/refresh-${cohort}.log"
  echo "::endgroup::"
  [ "$STATUS" -eq 0 ] || { echo "::error::${cohort} refresh failed with exit ${STATUS}"; FAILED=1; }
done
[ "$FAILED" -eq 0 ] || exit 1

if [ "${PUBLISH}" = 1 ]; then
  put() {
    python3 ingest/r2.py put "$@" > "tmp/put-$(basename "$2").log" 2>&1
  }
  JSON=(--content-type application/json --content-encoding gzip --cache-control "public, max-age=300")
  UPLOADS=()
  put "${STATE_BUCKET}/${STATE_PREFIX}ews-main.sqlite" "${MAIN_DB_PATH}" & UPLOADS+=($!)
  put "${STATE_BUCKET}/${STATE_PREFIX}ews-military.sqlite" "${MILITARY_DB_PATH}" & UPLOADS+=($!)
  put "${STATE_BUCKET}/${STATE_PREFIX}ews-untracked.sqlite" "${UNTRACKED_DB_PATH}" & UPLOADS+=($!)
  for name in dashboard military-dashboard untracked-dashboard signal; do
    gzip -cn "tmp/${name}.json" > "tmp/${name}.json.gz"
    put "${PUBLIC_BUCKET}/${PUBLIC_PREFIX}${name}.json" "tmp/${name}.json.gz" "${JSON[@]}" & UPLOADS+=($!)
  done
  for pid in "${UPLOADS[@]}"; do
    wait "$pid" || FAILED=1
  done
  cat tmp/put-*.log
  [ "$FAILED" -eq 0 ] || exit 1
fi

# Last, so a gap never blocks publishing but still fails the run.
python3 ingest/audit_recent_history_coverage.py \
  --db "${MAIN_DB_PATH}" --db "${MILITARY_DB_PATH}" --db "${UNTRACKED_DB_PATH}" \
  --slots 48 --max-missing 2
