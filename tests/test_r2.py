"""The R2 client signs requests the way AWS Signature Version 4 specifies."""
import datetime as dt
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "ingest"))
import r2  # noqa: E402

NOW = dt.datetime(2026, 12, 2, 10, 0, 0, tzinfo=dt.timezone.utc)
# Expected signatures were produced by botocore's S3SigV4Auth for the same requests.
CASES = [
    ("GET", "https://acct123.r2.cloudflarestorage.com/ews-state/ews-main.sqlite", {}, b"", "d2101e96d10d7f96ee4a44e19569eeb0b126bb75c8ac538140a6a8712a528d33"),
    ("PUT", "https://acct123.r2.cloudflarestorage.com/ews-public/dashboard.json",
     {"Content-Type": "application/json", "Content-Encoding": "gzip", "Cache-Control": "public, max-age=300"}, b"x", "6489c77e84eb2885ee742131e3697a4f8c7a0cf3f720f1d5721bf77060fc2491"),
]


class SignatureTest(unittest.TestCase):
    def test_matches_reference_signatures(self):
        for method, url, headers, body, expected in CASES:
            signed = r2.sign_s3(method, url, headers, "AKIDEXAMPLE", "secretKEY/abc", body, now=NOW)
            self.assertEqual(signed["Authorization"].rsplit("Signature=", 1)[1], expected)

    def test_rest_fallback_uses_bearer_token(self):
        url, headers = r2.build_request("GET", "bucket", "a/b.json", {}, env={"CLOUDFLARE_ACCOUNT_ID": "acct", "CLOUDFLARE_API_TOKEN": "tok"})
        self.assertEqual(url, "https://api.cloudflare.com/client/v4/accounts/acct/r2/buckets/bucket/objects/a%2Fb.json")
        self.assertEqual(headers["Authorization"], "Bearer tok")


if __name__ == "__main__":
    unittest.main()
