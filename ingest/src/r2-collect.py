#!/usr/bin/env python3
"""Daily full-catalog JLCPCB collector targeting Cloudflare R2 (S3-compatible).

Downloads CDFER's daily in-stock SQLite dump (~1 GB, updated 06:00 UTC), diffs
against the previous state snapshot stored in R2, appends compact delta entries
only for parts whose price or stock changed, and updates only the touched shards
out of 1,024 deterministic buckets (`lcsc_int % 1024`).

Uses only the Python standard library + the `aws` CLI for S3/R2 uploads.

Environment variables (required unless --dry-run):
  R2_ENDPOINT_URL        https://<account-id>.r2.cloudflarestorage.com
  R2_BUCKET              R2 bucket name
  AWS_ACCESS_KEY_ID      R2 API token access key ID
  AWS_SECRET_ACCESS_KEY  R2 API token secret access key

Usage:
  python3 ingest/src/r2-collect.py                          # download + diff + upload to R2
  python3 ingest/src/r2-collect.py --dry-run --db path.db   # local test, no R2 calls
"""

import argparse
import csv
import gzip
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

DB_URL = "https://cdfer.github.io/jlcpcb-parts-database/jlcpcb-components.sqlite3"
SHARD_COUNT = 1024
USER_AGENT = "jlc-tracker-r2-collect/1.0"


def log(msg: str) -> None:
    print(f"[r2-collect] {msg}", flush=True)


def download_db(dest: Path) -> dict[str, str]:
    log(f"downloading {DB_URL} -> {dest}")
    req = urllib.request.Request(DB_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=300) as resp, open(dest, "wb") as out:
        shutil.copyfileobj(resp, out, length=1024 * 1024)
        meta = {
            "lastModified": resp.headers.get("Last-Modified", ""),
            "etag": resp.headers.get("ETag", ""),
        }
    size_mb = dest.stat().st_size / (1024 * 1024)
    log(f"downloaded {size_mb:.1f} MiB (Last-Modified: {meta['lastModified'] or 'unknown'})")
    return meta


def s3_cmd_base(endpoint_url: str) -> list[str]:
    return ["aws", "s3", "--endpoint-url", endpoint_url]


def s3_upload(
    endpoint_url: str,
    bucket: str,
    key: str,
    src: Path,
    *,
    content_type: str,
    content_encoding: str | None = None,
    cache_control: str = "public, max-age=3600",
) -> None:
    cmd = s3_cmd_base(endpoint_url) + [
        "cp",
        str(src),
        f"s3://{bucket}/{key}",
        "--content-type",
        content_type,
        "--cache-control",
        cache_control,
        "--only-show-errors",
    ]
    if content_encoding:
        cmd += ["--content-encoding", content_encoding]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"failed to upload s3://{bucket}/{key}: {(res.stderr or res.stdout).strip()}")


def s3_download_if_exists(endpoint_url: str, bucket: str, key: str, dest: Path) -> bool:
    cmd = s3_cmd_base(endpoint_url) + ["cp", f"s3://{bucket}/{key}", str(dest), "--only-show-errors"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode == 0:
        return True
    err = (res.stderr or "") + (res.stdout or "")
    if "404" in err or "NoSuchKey" in err or "does not exist" in err:
        return False
    raise RuntimeError(f"failed to download s3://{bucket}/{key}: {err.strip()}")


def s3_sync_down(endpoint_url: str, bucket: str, prefix: str, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    cmd = s3_cmd_base(endpoint_url) + [
        "sync",
        f"s3://{bucket}/{prefix}",
        str(dest),
        "--only-show-errors",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"failed to sync down s3://{bucket}/{prefix}: {(res.stderr or res.stdout).strip()}")


def s3_sync_shards_up(endpoint_url: str, bucket: str, src: Path, only_names: list[str]) -> None:
    if not only_names:
        return
    # Upload only the modified shard files in parallel using aws s3 sync.
    cmd = s3_cmd_base(endpoint_url) + [
        "sync",
        str(src),
        f"s3://{bucket}/shards/",
        "--content-type",
        "application/json",
        "--content-encoding",
        "gzip",
        "--cache-control",
        "public, max-age=3600",
        "--only-show-errors",
        "--exclude",
        "*",
    ]
    for name in only_names:
        cmd += ["--include", name]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"failed to sync shards up: {(res.stderr or res.stdout).strip()}")


def parse_tiers(raw_price: str | None) -> list[list]:
    """Parses jlcparts JSON price column into sorted [[qty, price], ...]."""
    if not raw_price:
        return []
    try:
        items = json.loads(raw_price)
    except (ValueError, TypeError):
        return []
    tiers: list[list] = []
    if isinstance(items, list):
        for t in items:
            if not isinstance(t, dict):
                continue
            qty = t.get("qFrom")
            if qty is None:
                qty = t.get("startNumber")
            price = t.get("price")
            if price is None:
                price = t.get("productPrice")
            if qty is None or price is None:
                continue
            try:
                tiers.append([int(qty), float(price)])
            except (ValueError, TypeError):
                continue
    tiers.sort(key=lambda pair: pair[0])
    return tiers


def extract_description(desc: str | None, extra_raw: str | None) -> str:
    if isinstance(extra_raw, str) and extra_raw:
        try:
            extra = json.loads(extra_raw)
            if isinstance(extra, dict) and isinstance(extra.get("description"), str) and extra["description"]:
                return extra["description"]
        except (ValueError, TypeError):
            pass
    return desc if isinstance(desc, str) else ""


def load_prev_state(state_path: Path) -> dict[int, tuple[float | None, int]]:
    if not state_path.exists():
        return {}
    state: dict[int, tuple[float | None, int]] = {}
    with gzip.open(state_path, "rt", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        for row in reader:
            if len(row) < 3:
                continue
            lcsc = int(row[0])
            price = float(row[1]) if row[1] != "" else None
            stock = int(row[2])
            state[lcsc] = (price, stock)
    return state


def save_state(state_path: Path, state: dict[int, tuple[float | None, int]]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(state_path, "wt", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        for lcsc, (price, stock) in state.items():
            writer.writerow([lcsc, "" if price is None else price, stock])


def read_shard(path: Path) -> dict:
    if not path.exists():
        return {}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def write_shard(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    with gzip.open(path, "wb", compresslevel=6) as f:
        f.write(raw)


def date_from_last_modified(last_modified: str) -> str | None:
    if not last_modified:
        return None
    try:
        return parsedate_to_datetime(last_modified).astimezone(timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, TypeError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Collect full JLCPCB in-stock catalog deltas into R2.")
    parser.add_argument("--date", help="Snapshot date YYYY-MM-DD (default: upstream Last-Modified UTC date, or today UTC)")
    parser.add_argument("--db", type=Path, help="Use an existing jlcpcb-components.sqlite3 instead of downloading")
    parser.add_argument("--out-dir", type=Path, help="Local working/output directory (default: temp dir)")
    parser.add_argument("--dry-run", action="store_true", help="Do not read from or upload to R2")
    args = parser.parse_args()

    endpoint_url = os.environ.get("R2_ENDPOINT_URL", "").strip()
    bucket = os.environ.get("R2_BUCKET", "").strip()
    if not args.dry_run and (not endpoint_url or not bucket):
        log("R2_ENDPOINT_URL or R2_BUCKET not configured; skipping run.")
        return 0

    tmp_ctx = tempfile.TemporaryDirectory(prefix="jlc-r2-") if args.out_dir is None else None
    workdir = args.out_dir if args.out_dir is not None else Path(tmp_ctx.name)
    workdir.mkdir(parents=True, exist_ok=True)

    try:
        db_path = args.db if args.db is not None else workdir / "jlcpcb-components.sqlite3"
        source_meta = {"lastModified": "", "etag": ""}
        if args.db is None:
            source_meta = download_db(db_path)

        # Always stamp entries with the actual upstream build date so a stale
        # dump is never recorded under the wrong day.
        snapshot_date = args.date or date_from_last_modified(source_meta["lastModified"]) or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        log(f"snapshot date: {snapshot_date}")

        status_path = workdir / "meta" / "status.json"
        status_path.parent.mkdir(parents=True, exist_ok=True)
        prev_status: dict = {}
        if not args.dry_run and s3_download_if_exists(endpoint_url, bucket, "meta/status.json", status_path):
            try:
                prev_status = json.loads(status_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                prev_status = {}
        if (
            prev_status
            and source_meta["lastModified"]
            and prev_status.get("sourceLastModified") == source_meta["lastModified"]
            and (not source_meta["etag"] or prev_status.get("sourceEtag") == source_meta["etag"])
        ):
            log(f"upstream unchanged (Last-Modified: {source_meta['lastModified']}); skipping run.")
            return 0

        state_path = workdir / "state" / "latest.csv.gz"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        if not args.dry_run:
            found = s3_download_if_exists(endpoint_url, bucket, "state/latest.csv.gz", state_path)
            log(f"previous state found in R2: {found}")
        prev_state = load_prev_state(state_path)
        log(f"loaded {len(prev_state):,} previous state rows")

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute("PRAGMA table_info(jlc_components)")
        cols = {row["name"] for row in cur.fetchall()}

        def col_or_null(name: str) -> str:
            return name if name in cols else f"NULL AS {name}"

        select_sql = f"""
            SELECT
                lcsc,
                {col_or_null('mfr')},
                {col_or_null('manufacturer')},
                {col_or_null('category')},
                {col_or_null('subcategory')},
                {col_or_null('package')},
                {col_or_null('library_type')},
                {col_or_null('basic')},
                {col_or_null('preferred')},
                {col_or_null('description')},
                {col_or_null('extra')},
                {col_or_null('datasheet')},
                {col_or_null('price')},
                stock
            FROM jlc_components
            WHERE stock >= 5
        """

        cur.execute(select_sql)
        new_state: dict[int, tuple[float | None, int]] = {}
        changed_by_shard: dict[int, list[dict]] = {}
        deltas: list[tuple[int, float | None, int]] = []
        total_parts = 0

        for row in cur:
            lcsc = int(row["lcsc"])
            stock = int(row["stock"] or 0)
            tiers = parse_tiers(row["price"])
            unit_price = tiers[0][1] if tiers else None
            total_parts += 1
            new_state[lcsc] = (unit_price, stock)

            prev = prev_state.get(lcsc)
            if prev is not None and prev[0] == unit_price and prev[1] == stock:
                continue

            deltas.append((lcsc, unit_price, stock))
            shard_id = lcsc % SHARD_COUNT
            changed_by_shard.setdefault(shard_id, []).append(
                {
                    "code": f"C{lcsc}",
                    "m": row["mfr"] or "",
                    "b": row["manufacturer"] or "",
                    "c": row["category"] or "",
                    "sc": row["subcategory"] or "",
                    "p": row["package"] or "",
                    "l": "base" if row["library_type"] == "base" or (row["basic"] or 0) > 0 else "expand",
                    "pr": 1 if (row["preferred"] or 0) > 0 else 0,
                    "d": extract_description(row["description"], row["extra"]),
                    "ds": row["datasheet"] or "",
                    "t": tiers,
                    "price": unit_price,
                    "stock": stock,
                }
            )
        conn.close()

        log(
            f"scanned {total_parts:,} in-stock parts: "
            f"{len(deltas):,} changed across {len(changed_by_shard):,} shards"
        )

        # If upstream served a stale file and nothing changed at all, skip
        # writing an empty delta or bumping shard/status timestamps.
        if prev_state and len(deltas) == 0:
            log(
                f"WARNING: 0 parts changed vs previous state (upstream Last-Modified: "
                f"{source_meta['lastModified'] or 'unknown'}); skipping upload to avoid recording a stale snapshot."
            )
            return 0

        # Write compact daily delta file
        delta_path = workdir / "deltas" / f"{snapshot_date}.csv.gz"
        delta_path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(delta_path, "wt", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            for lcsc, price, stock in deltas:
                writer.writerow([lcsc, "" if price is None else price, stock])

        # Write updated shards (only touched ones)
        shards_dir = workdir / "shards"
        shards_dir.mkdir(parents=True, exist_ok=True)
        if not args.dry_run and changed_by_shard:
            log("syncing existing shards from R2...")
            s3_sync_down(endpoint_url, bucket, "shards/", shards_dir)
        updated_shard_names: list[str] = []
        for shard_id, items in sorted(changed_by_shard.items()):
            name = f"{shard_id:04d}.json.gz"
            shard_path = shards_dir / name
            shard = read_shard(shard_path)
            for item in items:
                code = item["code"]
                entry = shard.get(code)
                point = [snapshot_date, item["price"], item["stock"]]
                if entry is None:
                    shard[code] = {
                        "m": item["m"],
                        "b": item["b"],
                        "c": item["c"],
                        "sc": item["sc"],
                        "p": item["p"],
                        "l": item["l"],
                        "pr": item["pr"],
                        "d": item["d"],
                        "ds": item["ds"],
                        "t": item["t"],
                        "h": [point],
                    }
                else:
                    entry["m"] = item["m"]
                    entry["b"] = item["b"]
                    entry["c"] = item["c"]
                    entry["sc"] = item["sc"]
                    entry["p"] = item["p"]
                    entry["l"] = item["l"]
                    entry["pr"] = item["pr"]
                    entry["d"] = item["d"]
                    entry["ds"] = item["ds"]
                    entry["t"] = item["t"]
                    hist = entry.setdefault("h", [])
                    if hist and hist[-1][0] == snapshot_date:
                        hist[-1] = point
                    else:
                        hist.append(point)
            write_shard(shard_path, shard)
            updated_shard_names.append(name)

        # Write updated state snapshot
        save_state(state_path, new_state)

        # Write status metadata
        status = {
            "date": snapshot_date,
            "updatedAt": datetime.now(timezone.utc).isoformat(),
            "source": DB_URL,
            "sourceLastModified": source_meta["lastModified"],
            "sourceEtag": source_meta["etag"],
            "totalParts": total_parts,
            "changedParts": len(deltas),
            "updatedShards": len(updated_shard_names),
            "shardCount": SHARD_COUNT,
        }
        status_path.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")

        if args.dry_run:
            log(f"dry run complete; output written to {workdir}")
            log(f"status: {json.dumps(status)}")
            return 0

        # Upload updated shards, delta, state, and status to R2
        s3_sync_shards_up(endpoint_url, bucket, shards_dir, updated_shard_names)
        s3_upload(
            endpoint_url,
            bucket,
            f"deltas/{snapshot_date}.csv.gz",
            delta_path,
            content_type="text/csv",
            content_encoding="gzip",
            cache_control="public, max-age=86400",
        )
        s3_upload(
            endpoint_url,
            bucket,
            "state/latest.csv.gz",
            state_path,
            content_type="text/csv",
            content_encoding="gzip",
            cache_control="no-store",
        )
        s3_upload(
            endpoint_url,
            bucket,
            "meta/status.json",
            status_path,
            content_type="application/json",
            cache_control="public, max-age=300",
        )
        log(f"uploaded {len(updated_shard_names)} shards + delta + state + status for {snapshot_date}")
        return 0
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
