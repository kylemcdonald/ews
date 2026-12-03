"""Extract takeoff/landing endpoints for the ews business-jet cohort from the adsbx-proxy ledger.

usage: uv run python research/extract_adsbx.py [--events PATH] [--cohort PATH] [--out data/adsbx_endpoints.parquet]

Reads the endpoint ledger read-only, from the covering index on (icao_id, ts, is_landing) only:
fetching airport_id too would cost one random read per row on the archive disk.
Writes one row per endpoint: icao (int), ts (UTC seconds), landing (0/1).
"""
import argparse, sqlite3, time, os
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
ap = argparse.ArgumentParser()
ap.add_argument("--events", default=os.environ.get("ADSBX_EVENTS"))
ap.add_argument("--cohort", default=os.environ.get("EWS_MAIN_DB", str(ROOT / "data" / "ews-main.sqlite")))
ap.add_argument("--out", default=str(ROOT / "data" / "adsbx_endpoints.parquet"))
a = ap.parse_args()

hexes = [r[0] for r in sqlite3.connect(f"file:{a.cohort}?mode=ro", uri=True).execute("select hex from tracked_aircraft")]
ids = sorted(int(h, 16) for h in hexes if not h.startswith("~"))
c = sqlite3.connect(f"file:{a.events}?mode=ro", uri=True)
parts, t0 = [], time.time()
for i, ic in enumerate(ids):
    r = c.execute("select ts, is_landing from endpoints where icao_id=? order by ts", (ic,)).fetchall()
    if r:
        arr = np.array(r, dtype=np.int64)
        parts.append(pd.DataFrame({"icao": np.int32(ic), "ts": arr[:, 0], "landing": arr[:, 1].astype(np.int8)}))
    if i % 2000 == 0:
        print(f"{i}/{len(ids)} jets, {sum(map(len, parts))} rows, {time.time() - t0:.0f}s", flush=True)
df = pd.concat(parts, ignore_index=True)
df.to_parquet(a.out)
print("wrote", a.out, len(df), "rows", df.icao.nunique(), "jets")
