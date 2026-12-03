#!/usr/bin/env python3
"""Get or put one Cloudflare R2 object, with nothing but the standard library.

usage: r2.py get <bucket>/<key> <file>
       r2.py put <bucket>/<key> <file> [--content-type T] [--content-encoding E] [--cache-control C]

`get` exits 2 when the object does not exist. Transient failures are retried.

Credentials come from the environment. Preferred: an R2 API token limited to the buckets this
pipeline owns (R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY), used through R2's S3 API.
Fallback: a Cloudflare API token (CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

NOT_FOUND_EXIT = 2
ATTEMPTS = 4
HEADER_FLAGS = {"content_type": "Content-Type", "content_encoding": "Content-Encoding", "cache_control": "Cache-Control"}


def sign_s3(method, url, headers, access_key, secret_key, body=b"", now=None):
    """AWS Signature Version 4 for R2 (region "auto"). Returns the headers to send."""
    now = now or dt.datetime.now(dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    parts = urllib.parse.urlsplit(url)
    payload = hashlib.sha256(body).hexdigest()
    headers = {**headers, "Host": parts.netloc, "x-amz-content-sha256": payload, "x-amz-date": amz_date}
    canonical = {k.lower(): " ".join(v.split()) for k, v in headers.items()}
    signed = ";".join(sorted(canonical))
    query = "&".join(sorted(f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}"
                            for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)))
    request = "\n".join([method, parts.path, query, "".join(f"{k}:{canonical[k]}\n" for k in sorted(canonical)),
                         signed, payload])
    scope = f"{day}/auto/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(request.encode()).hexdigest()])
    key = f"AWS4{secret_key}".encode()
    for part in (day, "auto", "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                                f"SignedHeaders={signed}, Signature={signature}")
    return headers


def build_request(method, bucket, key, headers, body=b"", env=os.environ):
    path = f"{urllib.parse.quote(bucket, safe='')}/{urllib.parse.quote(key, safe='/-_.~')}"
    if env.get("R2_ACCESS_KEY_ID"):
        account = env.get("R2_ACCOUNT_ID") or env["CLOUDFLARE_ACCOUNT_ID"]
        url = f"https://{account}.r2.cloudflarestorage.com/{path}"
        return url, sign_s3(method, url, headers, env["R2_ACCESS_KEY_ID"], env["R2_SECRET_ACCESS_KEY"], body)
    account, token = env.get("CLOUDFLARE_ACCOUNT_ID"), env.get("CLOUDFLARE_API_TOKEN")
    if not (account and token):
        raise SystemExit("Set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY "
                         "(or CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN).")
    bucket_part, _, key_part = path.partition("/")
    url = (f"https://api.cloudflare.com/client/v4/accounts/{account}/r2/buckets/{bucket_part}/objects/"
           f"{urllib.parse.quote(key, safe='')}")
    return url, {**headers, "Authorization": f"Bearer {token}"}


def transfer(method, bucket, key, file, headers):
    data = None
    if method == "PUT":
        with open(file, "rb") as handle:
            data = handle.read()
    for attempt in range(ATTEMPTS):
        url, signed = build_request(method, bucket, key, headers, data or b"")
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=data, method=method, headers=signed),
                                        timeout=120) as response:
                body = response.read()
            if method == "GET":
                partial = f"{file}.part"
                os.makedirs(os.path.dirname(os.path.abspath(file)), exist_ok=True)
                with open(partial, "wb") as handle:
                    handle.write(body)
                os.replace(partial, file)
            return len(data if data is not None else body)
        except urllib.error.HTTPError as error:
            if error.code == 404 and method == "GET":
                print(f"R2 object not found: {bucket}/{key}", file=sys.stderr)
                raise SystemExit(NOT_FOUND_EXIT)
            if error.code < 500 and error.code != 429:
                raise SystemExit(f"R2 {method} {bucket}/{key} failed: HTTP {error.code} {error.read()[:300]!r}")
            failure = f"HTTP {error.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            failure = str(error)
        if attempt + 1 < ATTEMPTS:
            time.sleep(2 ** attempt)
    raise SystemExit(f"R2 {method} {bucket}/{key} failed after {ATTEMPTS} attempts: {failure}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("action", choices=["get", "put"])
    ap.add_argument("object", help="<bucket>/<key>")
    ap.add_argument("file")
    for flag in HEADER_FLAGS:
        ap.add_argument("--" + flag.replace("_", "-"))
    a = ap.parse_args()
    bucket, _, key = a.object.partition("/")
    if not key:
        ap.error("object must be <bucket>/<key>")
    headers = {name: getattr(a, flag) for flag, name in HEADER_FLAGS.items() if a.action == "put" and getattr(a, flag)}
    size = transfer("GET" if a.action == "get" else "PUT", bucket, key, a.file, headers)
    print(f"{a.action} {bucket}/{key}: {size} bytes")


if __name__ == "__main__":
    main()
