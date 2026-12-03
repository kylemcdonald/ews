import datetime as dt
import gzip
import io
import os
import pathlib
import struct
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "ingest"))

from heatmap_source import ARCHIVE_ENV_VAR, archive_path_for, fetch_heatmap, looks_like_heatmap, url_for


MARKER = struct.pack("<I", 0x0E7F7C9D)
SLOT = dt.datetime(2026, 10, 29, 16, 30, tzinfo=dt.timezone.utc)


def sample_heatmap(slices=1):
    return struct.pack("<I", slices) + b"\0" * (slices * 16 - 4) + MARKER + b"\0" * 32


class FakeResponse(io.BytesIO):
    def __init__(self, data, headers=None):
        super().__init__(data)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class HeatmapSourceTests(unittest.TestCase):
    def setUp(self):
        self.previous_archive = os.environ.pop(ARCHIVE_ENV_VAR, None)

    def tearDown(self):
        os.environ.pop(ARCHIVE_ENV_VAR, None)
        if self.previous_archive is not None:
            os.environ[ARCHIVE_ENV_VAR] = self.previous_archive

    def test_url_uses_adsbfi_slot_layout(self):
        self.assertEqual(url_for(SLOT), "https://globe.adsb.fi/globe_history/2026/10/29/heatmap/33.bin.ttf")
        self.assertEqual(url_for(SLOT.date(), 33), url_for(SLOT))

    def test_downloads_and_decompresses_gzip(self):
        def fake_urlopen(request, timeout=0):
            self.assertIn("globe.adsb.fi", request.full_url)
            return FakeResponse(gzip.compress(sample_heatmap()), {"Content-Encoding": "gzip"})

        with tempfile.TemporaryDirectory() as directory:
            destination = pathlib.Path(directory) / "33.bin.ttf"
            with mock.patch("heatmap_source.urllib.request.urlopen", side_effect=fake_urlopen):
                result = fetch_heatmap(SLOT, destination, max_retries=1)
            self.assertTrue(result.available)
            self.assertEqual(result.source, "adsbfi")
            self.assertTrue(looks_like_heatmap(destination))

    def test_missing_slot_is_not_retried(self):
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

        with tempfile.TemporaryDirectory() as directory:
            destination = pathlib.Path(directory) / "33.bin.ttf"
            with mock.patch("heatmap_source.urllib.request.urlopen", side_effect=fake_urlopen):
                result = fetch_heatmap(SLOT, destination, max_retries=3)
            self.assertFalse(result.available)
            self.assertEqual(len(calls), 1)
            self.assertFalse(destination.exists())

    def test_rate_limit_response_is_not_retried(self):
        calls = []

        def fake_urlopen(request, timeout=0):
            calls.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

        with tempfile.TemporaryDirectory() as directory:
            destination = pathlib.Path(directory) / "33.bin.ttf"
            with mock.patch("heatmap_source.urllib.request.urlopen", side_effect=fake_urlopen):
                result = fetch_heatmap(SLOT, destination, max_retries=3)
            self.assertFalse(result.available)
            self.assertEqual(len(calls), 1)

    def test_reads_local_archive_before_network(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = pathlib.Path(directory) / "archive"
            archived = archive_path_for(archive, SLOT)
            archived.parent.mkdir(parents=True)
            archived.write_bytes(sample_heatmap())
            os.environ[ARCHIVE_ENV_VAR] = str(archive)
            destination = pathlib.Path(directory) / "cache" / "33.bin.ttf"
            with mock.patch("heatmap_source.urllib.request.urlopen", side_effect=AssertionError("network used")):
                result = fetch_heatmap(SLOT, destination)
            self.assertTrue(result.available)
            self.assertEqual(result.source, "archive")
            self.assertTrue(looks_like_heatmap(destination))

    def test_rejects_html_error_page(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = pathlib.Path(directory) / "33.bin.ttf"
            with mock.patch(
                "heatmap_source.urllib.request.urlopen",
                side_effect=lambda request, timeout=0: FakeResponse(b"<html>blocked</html>"),
            ):
                result = fetch_heatmap(SLOT, destination, max_retries=1)
            self.assertFalse(result.available)
            self.assertFalse(destination.exists())


if __name__ == "__main__":
    unittest.main()
