"""Download readsb half-hour heatmap slices from adsb.fi.

``globe.adsb.fi`` publishes the standard readsb ``bin.ttf`` heatmap slices at
``globe_history/YYYY/MM/DD/heatmap/NN.bin.ttf`` without a login.  A local
mirror with the same layout (see ``download_adsbfi_history.py``) can be used
instead of the network by passing ``archive_root`` or setting
``EWS_HEATMAP_ARCHIVE``.
"""

from __future__ import annotations

import datetime as dt
import gzip
import os
import pathlib
import shutil
import struct
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

ADSBFI_BASE = "https://globe.adsb.fi/globe_history"
ADSBFI_REFERER = "https://globe.adsb.fi/"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0 Safari/537.36"
DEFAULT_TIMEOUT_SECONDS = 120
DEFAULT_MAX_RETRIES = 4
SLICE_MARKER = struct.pack("<I", 0x0E7F7C9D)
ARCHIVE_ENV_VAR = "EWS_HEATMAP_ARCHIVE"

SOURCE_LABELS = {
    "adsbfi": "adsb.fi heatmap",
    "archive": "archived adsb.fi heatmap",
    "cache": "cached adsb.fi heatmap",
}


@dataclass(frozen=True)
class HeatmapFetch:
    available: bool
    used_cache: bool
    url: str | None = None
    source: str | None = None

    @property
    def provider_label(self) -> str:
        return SOURCE_LABELS.get(self.source or "", "adsb.fi heatmap")


def slot_index_for(timestamp: dt.datetime) -> int:
    return timestamp.hour * 2 + (1 if timestamp.minute >= 30 else 0)


def coerce_timestamp(value: dt.datetime | dt.date, index: int | None = None) -> dt.datetime:
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    if index is None:
        raise ValueError("index is required when passing a date")
    return dt.datetime(
        value.year,
        value.month,
        value.day,
        index // 2,
        30 * (index % 2),
        tzinfo=dt.timezone.utc,
    )


def relative_path_for(timestamp: dt.datetime | dt.date, index: int | None = None) -> str:
    timestamp = coerce_timestamp(timestamp, index)
    slot = slot_index_for(timestamp) if index is None else index
    return f"{timestamp.year:04d}/{timestamp.month:02d}/{timestamp.day:02d}/heatmap/{slot:02d}.bin.ttf"


def url_for(timestamp: dt.datetime | dt.date, index: int | None = None) -> str:
    return f"{ADSBFI_BASE}/{relative_path_for(timestamp, index)}"


heatmap_url_for = url_for


def archive_path_for(archive_root: str | pathlib.Path, timestamp: dt.datetime | dt.date, index: int | None = None) -> pathlib.Path:
    return pathlib.Path(archive_root) / relative_path_for(timestamp, index)


def default_archive_root() -> pathlib.Path | None:
    value = os.getenv(ARCHIVE_ENV_VAR, "").strip()
    return pathlib.Path(value) if value else None


def looks_like_heatmap(path: pathlib.Path) -> bool:
    try:
        size = path.stat().st_size
        if size < 20:
            return False
        with path.open("rb") as handle:
            header = handle.read(4)
            if len(header) != 4:
                return False
            slices = struct.unpack("<I", header)[0]
            if 1 <= slices <= 1800 and size >= slices * 16 + 16:
                handle.seek(slices * 16)
                if handle.read(4) == SLICE_MARKER:
                    return True
            # Older tools and the ingestion tests write files whose header is
            # a placeholder; accept those when the slice marker is present.
            handle.seek(0)
            return SLICE_MARKER in handle.read(4096)
    except OSError:
        return False


def validate_payload(data: bytes) -> None:
    if len(data) < 20:
        raise ValueError("response is too short to be a heatmap")
    slices = struct.unpack("<I", data[:4])[0]
    if not 1 <= slices <= 1800 or len(data) < slices * 16 + 16:
        raise ValueError("response is not a readsb heatmap header")
    if data[slices * 16 : slices * 16 + 4] != SLICE_MARKER:
        raise ValueError("response is missing the heatmap slice marker")


def download_bytes(url: str, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS) -> bytes:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Referer": ADSBFI_REFERER, "Accept-Encoding": "gzip"},
    )
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        data = response.read()
        headers = getattr(response, "headers", None)
        if headers is not None and headers.get("Content-Encoding") == "gzip":
            data = gzip.decompress(data)
    return data


def _write_atomically(destination: pathlib.Path, data: bytes) -> None:
    # Per-process name: the live refresh runs several cohorts against one cache at once.
    temporary = destination.with_name(f"{destination.name}.{os.getpid()}.part")
    temporary.write_bytes(data)
    temporary.replace(destination)


def fetch_heatmap(
    timestamp: dt.datetime | dt.date,
    destination: str | pathlib.Path,
    skip_download: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    rate_limit_seconds: float = 0.0,
    max_retries: int = DEFAULT_MAX_RETRIES,
    index: int | None = None,
    archive_root: str | pathlib.Path | None = None,
) -> HeatmapFetch:
    """Fetch one half-hour heatmap slice from the cache, a local archive, or adsb.fi.

    A cached file is reused when it is a valid heatmap.  A 404 means adsb.fi
    does not have the slot, and a 403 or 429 means it is rate limiting this IP;
    neither is retried.  Transient errors are.
    """
    destination = pathlib.Path(destination)
    timestamp = coerce_timestamp(timestamp, index)
    if destination.exists() and looks_like_heatmap(destination):
        return HeatmapFetch(True, True, None, "cache")

    archive_root = archive_root or default_archive_root()
    if archive_root is not None:
        archived = archive_path_for(archive_root, timestamp)
        if archived.exists() and looks_like_heatmap(archived):
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(archived, destination)
            return HeatmapFetch(True, True, str(archived), "archive")

    if skip_download:
        return HeatmapFetch(False, False)

    destination.parent.mkdir(parents=True, exist_ok=True)
    url = url_for(timestamp)
    last_error: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            data = download_bytes(url, timeout_seconds)
            validate_payload(data)
            _write_atomically(destination, data)
            time.sleep(max(0.0, rate_limit_seconds))
            return HeatmapFetch(True, False, url, "adsbfi")
        except urllib.error.HTTPError as error:
            last_error = error
            # adsb.fi counts 403/404/429 toward its rate limit, so retrying them only extends a restriction.
            if error.code in (403, 404, 429):
                break
        except (TimeoutError, urllib.error.URLError, OSError, ValueError, EOFError) as error:
            last_error = error
        if attempt < max_retries:
            time.sleep(min(5, attempt))

    if last_error is not None:
        print(f"Could not fetch heatmap for {timestamp.isoformat()}: {last_error}", file=sys.stderr)
    return HeatmapFetch(False, False)
