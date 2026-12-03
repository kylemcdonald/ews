#!/usr/bin/env python3

import argparse
import datetime as dt
import json
import pathlib
import sqlite3
import sys

from parse_heatmap import parse_airborne_hexes, parse_latest_heatmap_slice
from db_migrations import migrate_schema
from heatmap_source import fetch_heatmap, heatmap_url_for, slot_index_for


ROOT_DIR = pathlib.Path(__file__).resolve().parents[1]
DATA_DIR = ROOT_DIR / "data"
DB_PATH = DATA_DIR / "ews-main.sqlite"
SCHEMA_PATH = ROOT_DIR / "schema.sql"
LIVE_CACHE_DIR = DATA_DIR / "cache" / "heatmaps_live"
SOURCE = "heatmap"
HEATMAP_STATUS_META_KEY = "heatmap_status"
META_SLOT_KEY = "heatmap_slot_key"
META_SAMPLED_AT = "heatmap_sampled_at"
META_URL = "heatmap_url"
META_CACHE_PATH = "heatmap_cache_path"
# Tracked aircraft airborne anywhere in the live slot's file, for the model breakdown.
META_HALF_HOUR_HEXES = "half_hour_airborne_hexes"
OBSERVATION_RETENTION_HOURS = 72
RECENT_WINDOW_SLOTS = 48


def parse_args():
    parser = argparse.ArgumentParser(description="Fetch and ingest the newest available adsb.fi heatmap.")
    parser.add_argument("--db", default=str(DB_PATH), help="SQLite database path.")
    parser.add_argument(
        "--lookback-slots",
        type=int,
        default=96,
        help="How many 30-minute slots to search backward when the newest heatmap is unavailable.",
    )
    parser.add_argument(
        "--fill-recent-slots",
        action="store_true",
        help="Also ingest any missing slots in the recent window, so skipped scheduled runs leave no gaps.",
    )
    parser.add_argument(
        "--recent-slots",
        type=int,
        default=RECENT_WINDOW_SLOTS,
        help="Number of 30-minute slots, ending at the latest one, that --fill-recent-slots keeps complete.",
    )
    parser.add_argument("--cache-dir", default=str(LIVE_CACHE_DIR), help="Heatmap cache directory.")
    parser.add_argument("--skip-download", action="store_true", help="Use cached heatmaps only.")
    parser.add_argument("--force", action="store_true", help="Re-parse even if the newest cached slot is unchanged.")
    return parser.parse_args()


def ensure_directories():
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def open_db(path):
    pathlib.Path(path).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.executescript(SCHEMA_PATH.read_text("utf8"))
    migrate_schema(connection)
    return connection


def get_meta(connection, key):
    row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(connection, key, value):
    connection.execute(
        """
        INSERT INTO meta (key, value)
        VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET
          value = excluded.value
        """,
        (key, str(value)),
    )


def load_tracking_entries(connection):
    rows = connection.execute(
        """
        SELECT hex, registration, label, source, notes
        FROM tracked_aircraft
        WHERE source != 'demo'
        ORDER BY hex ASC
        """
    ).fetchall()

    return [dict(row) for row in rows]


def floor_to_half_hour(value):
    minute = 30 if value.minute >= 30 else 0
    return value.replace(minute=minute, second=0, microsecond=0)


def slot_key_for(timestamp):
    return f"{timestamp.date().isoformat()}:{slot_index_for(timestamp):02d}"


def cache_path_for(cache_dir, timestamp):
    return (
        pathlib.Path(cache_dir)
        / f"{timestamp.year:04d}"
        / f"{timestamp.month:02d}"
        / f"{timestamp.day:02d}"
        / f"{slot_index_for(timestamp):02d}.bin.ttf"
    )


def download_heatmap(timestamp, destination, skip_download=False, timeout_seconds=120):
    return fetch_heatmap(
        timestamp,
        destination,
        skip_download=skip_download,
        timeout_seconds=timeout_seconds,
    )


def choose_latest_heatmap(now, lookback_slots, cache_dir=LIVE_CACHE_DIR, skip_download=False):
    latest_slot = floor_to_half_hour(now)
    last_error = None

    for offset in range(lookback_slots + 1):
        candidate = latest_slot - dt.timedelta(minutes=30 * offset)
        cache_path = cache_path_for(cache_dir, candidate)
        try:
            result = download_heatmap(candidate, cache_path, skip_download)
        except Exception as error:  # pragma: no cover - defensive network handling
            last_error = error
            continue

        if not result.available:
            continue

        return {
            "slot": candidate,
            "slot_key": slot_key_for(candidate),
            "url": result.url or heatmap_url_for(candidate),
            "cache_path": cache_path,
            "used_cache": result.used_cache,
            "source": result.source,
            "provider_label": result.provider_label,
        }

    if last_error:
        raise last_error

    raise FileNotFoundError("No recent ADS-B heatmap file was available in the requested lookback window.")


def parse_latest_slice(cache_path):
    return parse_latest_heatmap_slice(str(cache_path), return_callsigns=False)


def recent_sample_count(connection, latest_slot, recent_slots=RECENT_WINDOW_SLOTS):
    window_start_iso = (latest_slot - dt.timedelta(minutes=30 * (recent_slots - 1))).isoformat()
    window_end_iso = (latest_slot + dt.timedelta(minutes=30)).isoformat()
    row = connection.execute(
        """
        SELECT COUNT(*) AS sample_count
        FROM concurrent_metrics
        WHERE sampled_at >= ?
          AND sampled_at < ?
        """,
        (window_start_iso, window_end_iso),
    ).fetchone()

    return int(row["sample_count"] or 0)


def slot_already_ingested(connection, slot):
    slot_start_iso = slot.isoformat()
    slot_end_iso = (slot + dt.timedelta(minutes=30)).isoformat()
    row = connection.execute(
        """
        SELECT COUNT(*) AS sample_count
        FROM concurrent_metrics
        WHERE sampled_at >= ?
          AND sampled_at < ?
        """,
        (slot_start_iso, slot_end_iso),
    ).fetchone()

    return int(row["sample_count"] or 0) > 0


def build_recent_slots(latest_slot, recent_slots=RECENT_WINDOW_SLOTS):
    start_slot = latest_slot - dt.timedelta(minutes=30 * (recent_slots - 1))
    return [start_slot + dt.timedelta(minutes=30 * offset) for offset in range(recent_slots)]


def ensure_slot_heatmap(slot, cache_dir=LIVE_CACHE_DIR, skip_download=False):
    cache_path = cache_path_for(cache_dir, slot)
    try:
        result = download_heatmap(slot, cache_path, skip_download)
    except Exception as error:  # pragma: no cover - defensive network handling
        # A slot that cannot be fetched now is retried by the next run instead of failing this one.
        print(f"Could not fetch {heatmap_url_for(slot)}: {error}", file=sys.stderr)
        return None
    if not result.available:
        return None

    return {
        "slot": slot,
        "slot_key": slot_key_for(slot),
        "url": result.url or heatmap_url_for(slot),
        "cache_path": cache_path,
        "used_cache": result.used_cache,
        "source": result.source,
        "provider_label": result.provider_label,
    }


def current_snapshot_summary(connection, sampled_at_iso):
    metrics_row = connection.execute(
        """
        SELECT concurrent_count
        FROM concurrent_metrics
        WHERE sampled_at = ?
        """,
        (sampled_at_iso,),
    ).fetchone()
    snapshot_row = connection.execute(
        """
        SELECT
          COUNT(*) AS matched_count,
          SUM(CASE WHEN is_airborne = 1 THEN 1 ELSE 0 END) AS airborne_count
        FROM live_snapshot
        WHERE source = ?
        """,
        (SOURCE,),
    ).fetchone()

    return {
        "matched_count": int(snapshot_row["matched_count"] or 0),
        "airborne_count": int(snapshot_row["airborne_count"] or 0),
        "concurrent_count": int(metrics_row["concurrent_count"] or 0) if metrics_row else 0,
    }


def normalize_float(value):
    if value is None:
        return None

    return float(value)


def normalize_altitude(value):
    if value is None or value == "ground":
        return None

    return int(value)


def ingest_slot(connection, tracked_by_hex, latest_slice, half_hour_hexes, replace_live_snapshot=False):
    """Store the newest slice as the map snapshot and the whole file's unique airborne count.

    ``half_hour_hexes`` are the tracked aircraft airborne anywhere in the file
    (``parse_airborne_hexes``); that count is the half-hour metric.  The live map and
    the recent observations come from the newest slice only.
    """
    sampled_at_iso = latest_slice.timestamp.isoformat()
    prune_before_iso = (latest_slice.timestamp - dt.timedelta(hours=OBSERVATION_RETENTION_HOURS)).isoformat()
    snapshot_rows = []
    observation_rows = []
    airborne_hexes = set()

    for telemetry in latest_slice.telemetry:
        hex_value = telemetry.hex.lower()
        tracked_entry = tracked_by_hex.get(hex_value)
        if not tracked_entry:
            continue

        is_airborne = telemetry.alt != "ground"
        altitude_ft = normalize_altitude(telemetry.alt)
        latitude = normalize_float(telemetry.lat)
        longitude = normalize_float(telemetry.lon)
        ground_speed_kt = normalize_float(telemetry.gs)
        snapshot_rows.append(
            {
                "hex": hex_value,
                "registration": tracked_entry.get("registration"),
                "label": tracked_entry.get("label") or tracked_entry.get("registration") or hex_value.upper(),
                "observed_at": sampled_at_iso,
                "lat": latitude,
                "lon": longitude,
                "altitude_ft": altitude_ft,
                "ground_speed_kt": ground_speed_kt,
                "track": None,
                "is_airborne": 1 if is_airborne else 0,
                "source": SOURCE,
            }
        )

        if is_airborne:
            airborne_hexes.add(hex_value)
            observation_rows.append(
                {
                    "observed_at": sampled_at_iso,
                    "hex": hex_value,
                    "registration": tracked_entry.get("registration"),
                    "source": SOURCE,
                    "lat": latitude,
                    "lon": longitude,
                    "altitude_ft": altitude_ft,
                    "ground_speed_kt": ground_speed_kt,
                    "is_airborne": 1,
                }
            )

    if replace_live_snapshot:
        connection.execute("DELETE FROM live_snapshot WHERE source != 'demo'")
    connection.execute("DELETE FROM observations WHERE source = ? AND observed_at < ?", (SOURCE, prune_before_iso))
    connection.execute("DELETE FROM observations WHERE source = ? AND observed_at = ?", (SOURCE, sampled_at_iso))

    if replace_live_snapshot and snapshot_rows:
        connection.executemany(
            """
            INSERT INTO live_snapshot (
              hex,
              registration,
              label,
              observed_at,
              lat,
              lon,
              altitude_ft,
              ground_speed_kt,
              track,
              is_airborne,
              source
            ) VALUES (
              :hex,
              :registration,
              :label,
              :observed_at,
              :lat,
              :lon,
              :altitude_ft,
              :ground_speed_kt,
              :track,
              :is_airborne,
              :source
            )
            """,
            snapshot_rows,
        )

    if observation_rows:
        connection.executemany(
            """
            INSERT INTO observations (
              observed_at,
              hex,
              registration,
              source,
              lat,
              lon,
              altitude_ft,
              ground_speed_kt,
              is_airborne
            ) VALUES (
              :observed_at,
              :hex,
              :registration,
              :source,
              :lat,
              :lon,
              :altitude_ft,
              :ground_speed_kt,
              :is_airborne
            )
            """,
            observation_rows,
        )

    connection.execute(
        """
        INSERT INTO concurrent_metrics (sampled_at, concurrent_count)
        VALUES (?, ?)
        ON CONFLICT(sampled_at) DO UPDATE SET
          concurrent_count = excluded.concurrent_count
        """,
        (sampled_at_iso, len(half_hour_hexes)),
    )

    return {
        "sampled_at": sampled_at_iso,
        "matched_count": len(snapshot_rows),
        "airborne_count": len(airborne_hexes),
        "concurrent_count": len(half_hour_hexes),
    }


def main():
    args = parse_args()
    ensure_directories()
    connection = open_db(args.db)

    try:
        tracked_entries = load_tracking_entries(connection)
        if not tracked_entries:
            raise ValueError("No tracked aircraft found. Run `npm run import:faa` first.")

        tracked_by_hex = {entry["hex"]: entry for entry in tracked_entries}
        selected = choose_latest_heatmap(
            dt.datetime.now(dt.timezone.utc),
            args.lookback_slots,
            args.cache_dir,
            args.skip_download,
        )
        current_slot_key = get_meta(connection, META_SLOT_KEY)
        current_window_samples = recent_sample_count(connection, selected["slot"], args.recent_slots)

        latest_slot_already_current = current_slot_key == selected["slot_key"]
        recent_window_already_full = current_window_samples >= args.recent_slots
        if latest_slot_already_current and not args.force and (
            not args.fill_recent_slots or recent_window_already_full
        ):
            sampled_at = get_meta(connection, META_SAMPLED_AT)
            summary = current_snapshot_summary(connection, sampled_at) if sampled_at else {
                "matched_count": 0,
                "airborne_count": 0,
                "concurrent_count": 0,
            }
            print(
                json.dumps(
                    {
                        "ok": True,
                        "skipped": True,
                        "latestSampledAt": sampled_at,
                        "latestSlotKey": current_slot_key,
                        "latestUrl": get_meta(connection, META_URL) or selected["url"],
                        "cachePath": get_meta(connection, META_CACHE_PATH) or str(selected["cache_path"]),
                        "usedCache": True,
                        "matchedCount": summary["matched_count"],
                        "airborneCount": summary["airborne_count"],
                        "concurrentCount": summary["concurrent_count"],
                    }
                )
            )
            return

        latest_result = None
        selected_used_cache = selected["used_cache"]

        filled_slot_count = 0
        slots_to_ingest = (
            build_recent_slots(selected["slot"], args.recent_slots) if args.fill_recent_slots else [selected["slot"]]
        )
        for slot in slots_to_ingest:
            if slot != selected["slot"] and not args.force and slot_already_ingested(connection, slot):
                continue

            slot_info = (
                selected if slot == selected["slot"] else ensure_slot_heatmap(slot, args.cache_dir, args.skip_download)
            )
            if slot_info is None:
                continue

            latest_slice = parse_latest_slice(slot_info["cache_path"])
            if latest_slice is None:
                continue

            _, half_hour_hexes = parse_airborne_hexes(str(slot_info["cache_path"]), tracked_by_hex.keys())
            result = ingest_slot(
                connection,
                tracked_by_hex,
                latest_slice,
                half_hour_hexes,
                replace_live_snapshot=slot == selected["slot"],
            )
            if slot == selected["slot"]:
                latest_result = result
                set_meta(connection, META_HALF_HOUR_HEXES, json.dumps(sorted(half_hour_hexes), separators=(",", ":")))
                selected_used_cache = slot_info["used_cache"]
            else:
                filled_slot_count += 1

        if latest_result is None:
            raise ValueError(f"Could not parse a usable latest heatmap from {selected['cache_path']}")

        set_meta(connection, META_SLOT_KEY, selected["slot_key"])
        set_meta(connection, META_SAMPLED_AT, latest_result["sampled_at"])
        set_meta(connection, META_URL, selected["url"])
        set_meta(connection, META_CACHE_PATH, str(selected["cache_path"]))
        set_meta(
            connection,
            HEATMAP_STATUS_META_KEY,
            json.dumps(
                {
                    "provider": SOURCE,
                    "providerLabel": selected.get("provider_label") or "ADS-B heatmap",
                    "source": selected.get("source"),
                    "cadenceMinutes": 30,
                    "refreshing": False,
                    "nextRefreshAt": None,
                    "lastAttemptAt": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "lastSuccessAt": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "lastError": None,
                    "latestSampledAt": latest_result["sampled_at"],
                    "latestSlotKey": selected["slot_key"],
                    "latestUrl": selected["url"],
                    "cachePath": str(selected["cache_path"]),
                    "usedCache": selected_used_cache,
                    "matchedCount": latest_result["matched_count"],
                    "airborneCount": latest_result["airborne_count"],
                    "concurrentCount": latest_result["concurrent_count"],
                }
            ),
        )
        connection.commit()

        print(
            json.dumps(
                {
                    "ok": True,
                    "skipped": False,
                    "latestSampledAt": latest_result["sampled_at"],
                    "latestSlotKey": selected["slot_key"],
                    "latestUrl": selected["url"],
                    "cachePath": str(selected["cache_path"]),
                    "usedCache": selected_used_cache,
                    "matchedCount": latest_result["matched_count"],
                    "airborneCount": latest_result["airborne_count"],
                    "concurrentCount": latest_result["concurrent_count"],
                    "filledSlotCount": filled_slot_count,
                }
            )
        )
    finally:
        connection.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # pragma: no cover - CLI error path
        print(str(error), file=sys.stderr)
        raise
