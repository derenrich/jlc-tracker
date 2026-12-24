#!/usr/bin/env python3
"""Hybrid full-catalog JLCPCB collector targeting Cloudflare R2 (S3-compatible).

Fetches live in-stock parts directly from JLCPCB's public parts-search API
(no partner credentials required, no stale third-party SQLite dumps):

  - Daily tier (~25k parts): Basic + Preferred Extended, plus all in-stock
    Embedded Processors & Controllers (MCUs), Memory (Flash/EEPROM),
    IoT/Communication Modules (WiFi/BLE), RF & Wireless, and Signal Isolation.
  - Weekly rolling tier (~105k parts/day): All remaining ~600+ in-stock
    subcategories balanced into 7 equal day-of-week buckets, so every in-stock
    part across the ~757k catalog is refreshed at least once every 7 days.

Diffs against `state/latest.csv.gz` in R2, appends `[date, price, stock]` only
when price or stock changed, and syncs only modified shards out of 1,024
deterministic buckets (`lcsc_int % 1024`).

Environment variables (required unless --dry-run):
  R2_ENDPOINT_URL        https://<account-id>.r2.cloudflarestorage.com
  R2_BUCKET              R2 bucket name
  AWS_ACCESS_KEY_ID      R2 API token access key ID
  AWS_SECRET_ACCESS_KEY  R2 API token secret access key

Usage:
  python3 ingest/src/r2-collect.py                    # daily + today's 1/7th weekly bucket
  python3 ingest/src/r2-collect.py --daily-only       # daily tier only (~2-3 min)
  python3 ingest/src/r2-collect.py --dry-run --daily-only --out-dir /tmp/r2-test
"""

import argparse
import csv
import gzip
import json
import os
import random
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

API_URL = (
    "https://jlcpcb.com/api/overseas-pcb-order/v1/"
    "shoppingCart/smtGood/selectSmtComponentList/v2"
)
HEADERS = {
    "accept": "application/json, text/plain, */*",
    "content-type": "application/json",
    "origin": "https://jlcpcb.com",
    "referer": "https://jlcpcb.com/parts/basic_parts",
    "secretkey": "64656661756c744b65794964",
    "user-agent": (
        "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/150.0.0.0 Mobile Safari/537.36"
    ),
}

BASE_QUERY = {
    "searchType": 2,
    "keyword": None,
    "componentLibraryType": None,
    "presaleType": "",
    "preferredComponentFlag": False,
    "stockFlag": True,
    "stockSort": None,
    "firstSortName": None,
    "secondSortName": None,
    "componentBrand": None,
    "componentSpecification": None,
    "componentAttributes": [],
    "searchSource": "search",
    "sortMode": "STOCK_SORT",
    "sortAsc": False,
}

# Top-level categories crawled every single day (~25k in-stock parts total).
DAILY_TOP_CATEGORIES = {
    "Embedded Processors & Controllers",
    "Memory",
    "IoT/Communication Modules",
    "RF and Wireless",
    "Signal Isolation Devices",
}

SHARD_COUNT = 1024
PAGE_SIZE = 100
MAX_PAGES_PER_QUERY = 1000  # JLCPCB website API pagination cap (100k parts/query)


def log(msg: str) -> None:
    print(f"[r2-collect] {msg}", flush=True)


class RateLimiter:
    """Thread-safe global pacing + shared 429 cooldown across all workers."""

    def __init__(self, min_interval_s: float) -> None:
        self._min_interval_s = min_interval_s
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                wait = self._next_allowed - now
                if wait <= 0:
                    self._next_allowed = now + self._min_interval_s
                    return
            time.sleep(wait)

    def penalize(self, delay_s: float) -> None:
        with self._lock:
            target = time.monotonic() + delay_s
            if target > self._next_allowed:
                self._next_allowed = target


def retry_after_seconds(err: urllib.error.HTTPError) -> float | None:
    if not err.headers:
        return None
    val = err.headers.get("Retry-After")
    if not val:
        return None
    try:
        return max(0.0, float(val.strip()))
    except ValueError:
        return None


def fetch_page(
    query: dict,
    page: int,
    page_size: int = PAGE_SIZE,
    retries: int = 7,
    limiter: RateLimiter | None = None,
) -> dict:
    payload = json.dumps({**query, "currentPage": page, "pageSize": page_size}).encode("utf-8")
    for attempt in range(1, retries + 1):
        if limiter is not None:
            limiter.acquire()
        try:
            req = urllib.request.Request(API_URL, data=payload, headers=HEADERS, method="POST")
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.loads(resp.read())
            if body.get("code") != 200 or not (body.get("data") or {}).get("componentPageInfo"):
                raise RuntimeError(f"unexpected response code {body.get('code')}: {body.get('message', '')}")
            return body
        except urllib.error.HTTPError as err:
            fatal = err.code < 500 and err.code != 429
            if fatal or attempt >= retries:
                raise
            ra = retry_after_seconds(err)
            base = ra if ra is not None else min(60.0, 3.0 * (2 ** (attempt - 1)))
            delay = base * (0.75 + 0.5 * random.random())
            if limiter is not None and err.code == 429:
                limiter.penalize(delay)
            log(f"WARN page {page}: HTTP {err.code}; retry {attempt}/{retries - 1} in {delay:.1f}s")
            time.sleep(delay)
        except Exception as err:
            if attempt >= retries:
                raise
            delay = min(60.0, 3.0 * (2 ** (attempt - 1))) * (0.75 + 0.5 * random.random())
            log(f"WARN page {page}: {err}; retry {attempt}/{retries - 1} in {delay:.1f}s")
            time.sleep(delay)
    raise RuntimeError("unreachable")


def fetch_category_tree(limiter: RateLimiter | None = None) -> list[tuple[str, str, int]]:
    """Returns live [(top_name, sub_name, in_stock_count), ...] from JLCPCB."""
    resp = fetch_page({**BASE_QUERY, "searchType": 1}, page=1, page_size=1, limiter=limiter)
    groups = (resp.get("data") or {}).get("sortAndCountVoList") or []
    result: list[tuple[str, str, int]] = []
    for g in groups:
        top = g.get("sortName") or ""
        children = g.get("childSortList") or []
        if children:
            for c in children:
                sub = c.get("sortName") or ""
                cnt = int(c.get("componentCount") or 0)
                if sub and cnt > 0:
                    result.append((top, sub, cnt))
        else:
            cnt = int(g.get("componentCount") or 0)
            if top and cnt > 0:
                result.append((top, "", cnt))
    return result


def balance_into_buckets(items: list[tuple[str, str, int]], n_buckets: int = 7) -> list[list[tuple[str, str, int]]]:
    """Deterministic greedy load-balancing of subcategories into 7 day buckets."""
    # Sort descending by count (tie-break by name for determinism across days).
    ordered = sorted(items, key=lambda x: (-x[2], x[0], x[1]))
    buckets: list[list[tuple[str, str, int]]] = [[] for _ in range(n_buckets)]
    loads = [0] * n_buckets
    for item in ordered:
        idx = min(range(n_buckets), key=lambda i: loads[i])
        buckets[idx].append(item)
        loads[idx] += item[2]
    return buckets


def extract_tiers(item: dict) -> list[list]:
    tiers: list[list] = []
    for t in item.get("componentPrices") or []:
        qty = t.get("startNumber")
        price = t.get("productPrice")
        if qty is None or price is None:
            continue
        try:
            tiers.append([int(qty), float(price)])
        except (ValueError, TypeError):
            continue
    tiers.sort(key=lambda pair: pair[0])
    return tiers


def parse_lcsc_int(code: str | None) -> int | None:
    if not code:
        return None
    s = code.strip().upper()
    if len(s) < 2 or s[0] != "C" or not s[1:].isdigit():
        return None
    return int(s[1:])


def fetch_query_all(
    query: dict,
    *,
    workers: int,
    limiter: RateLimiter,
    max_pages: int = MAX_PAGES_PER_QUERY,
    label: str = "",
) -> list[dict]:
    first = fetch_page(query, page=1, page_size=PAGE_SIZE, limiter=limiter)
    info = first["data"]["componentPageInfo"]
    items = list(info.get("list") or [])
    total_pages = min(int(info.get("pages") or 1), max_pages)
    if total_pages <= 1:
        return items

    lock = threading.Lock()
    failed_pages: list[int] = []

    def worker(p: int) -> list[dict]:
        try:
            resp = fetch_page(query, page=p, page_size=PAGE_SIZE, limiter=limiter)
            return list(resp["data"]["componentPageInfo"].get("list") or [])
        except Exception as err:
            with lock:
                failed_pages.append(p)
            log(f"WARN [{label}] skipping page {p}/{total_pages}: {err}")
            return []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(worker, p) for p in range(2, total_pages + 1)]
        for fut in as_completed(futures):
            items.extend(fut.result())

    if failed_pages:
        log(f"WARN [{label}] {len(failed_pages)}/{total_pages} pages failed")
    return items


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


def load_prev_state(state_path: Path) -> dict[int, tuple[float | None, int]]:
    if not state_path.exists():
        return {}
    state: dict[int, tuple[float | None, int]] = {}
    with gzip.open(state_path, "rt", encoding="utf-8", newline="") as f:
        for row in csv.reader(f):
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


def main() -> int:
    now = datetime.now(timezone.utc)
    parser = argparse.ArgumentParser(description="Hybrid direct JLCPCB -> R2 collector.")
    parser.add_argument("--date", default=now.strftime("%Y-%m-%d"), help="Snapshot date YYYY-MM-DD (UTC)")
    parser.add_argument("--day", type=int, default=now.weekday(), help="Day-of-week bucket 0..6 (default: today UTC)")
    parser.add_argument("--daily-only", action="store_true", help="Only crawl the daily tier (~25k parts)")
    parser.add_argument("--workers", type=int, default=2, help="Concurrent page requests (default: 2)")
    parser.add_argument("--delay-ms", type=int, default=450, help="Global minimum ms between requests (default: 450)")
    parser.add_argument("--max-pages", type=int, default=MAX_PAGES_PER_QUERY, help="Max pages per subcategory query")
    parser.add_argument("--out-dir", type=Path, help="Local working/output directory (default: temp dir)")
    parser.add_argument("--dry-run", action="store_true", help="Skip R2 reads/uploads and write locally")
    args = parser.parse_args()

    endpoint_url = os.environ.get("R2_ENDPOINT_URL", "").strip()
    bucket = os.environ.get("R2_BUCKET", "").strip()
    if not args.dry_run and (not endpoint_url or not bucket):
        log("R2_ENDPOINT_URL or R2_BUCKET not configured; skipping run.")
        return 0

    day_bucket = args.day % 7
    limiter = RateLimiter(args.delay_ms / 1000.0)
    t_start = time.monotonic()

    log(f"starting hybrid collect for {args.date} (day bucket {day_bucket}/6, daily_only={args.daily_only})")
    tree = fetch_category_tree(limiter=limiter)
    daily_cats = [x for x in tree if x[0] in DAILY_TOP_CATEGORIES]
    weekly_all = [x for x in tree if x[0] not in DAILY_TOP_CATEGORIES]
    weekly_buckets = balance_into_buckets(weekly_all, 7)
    weekly_today = [] if args.daily_only else weekly_buckets[day_bucket]

    log(
        f"live tree: {len(tree)} subcategories "
        f"(daily: {len(daily_cats)} cats / ~{sum(x[2] for x in daily_cats):,} parts; "
        f"weekly bucket {day_bucket}: {len(weekly_today)} cats / ~{sum(x[2] for x in weekly_today):,} parts)"
    )

    # Deduplicated parts fetched in this run: lcsc_int -> raw item
    fetched: dict[int, dict] = {}

    def ingest_items(raw_items: list[dict]) -> int:
        added = 0
        for item in raw_items:
            lcsc = parse_lcsc_int(item.get("componentCode"))
            if lcsc is not None and lcsc not in fetched:
                fetched[lcsc] = item
                added += 1
        return added

    # 1. Basic + preferred extended (always daily)
    basic_query = {
        **BASE_QUERY,
        "componentLibraryType": "base",
        "preferredComponentFlag": True,
        "stockFlag": None,
        "sortMode": None,
        "sortAsc": None,
    }
    basic_items = fetch_query_all(
        basic_query, workers=args.workers, limiter=limiter, max_pages=args.max_pages, label="basic+preferred"
    )
    log(f"fetched basic+preferred: {ingest_items(basic_items):,} parts")

    # 2. Daily high-interest categories + today's 1/7th weekly rolling bucket
    targets = daily_cats + weekly_today
    for idx, (top, sub, expected) in enumerate(targets, 1):
        query = {
            **BASE_QUERY,
            "firstSortName": top if not sub else None,
            "secondSortName": sub or None,
        }
        label = sub or top
        items = fetch_query_all(
            query, workers=args.workers, limiter=limiter, max_pages=args.max_pages, label=label
        )
        added = ingest_items(items)
        if idx % 15 == 0 or idx == len(targets) or expected >= 5000:
            log(f"[{idx}/{len(targets)}] {label}: +{added:,} (expected ~{expected:,}; total {len(fetched):,})")

    elapsed = time.monotonic() - t_start
    log(f"crawl complete: {len(fetched):,} unique parts in {elapsed:.1f}s")
    if len(fetched) < 500:
        raise RuntimeError(f"suspiciously few parts fetched ({len(fetched)}); aborting before writing")

    tmp_ctx = tempfile.TemporaryDirectory(prefix="jlc-r2-") if args.out_dir is None else None
    workdir = args.out_dir if args.out_dir is not None else Path(tmp_ctx.name)
    workdir.mkdir(parents=True, exist_ok=True)

    try:
        state_path = workdir / "state" / "latest.csv.gz"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        if not args.dry_run:
            found = s3_download_if_exists(endpoint_url, bucket, "state/latest.csv.gz", state_path)
            log(f"previous state found in R2: {found}")
        prev_state = load_prev_state(state_path)
        log(f"loaded {len(prev_state):,} previous state rows")

        # Preserve state for parts in the other 6/7 weekly buckets not scanned today.
        new_state = dict(prev_state)
        changed_by_shard: dict[int, list[dict]] = {}
        deltas: list[tuple[int, float | None, int]] = []

        for lcsc, item in fetched.items():
            stock = int(item.get("stockCount") or 0)
            tiers = extract_tiers(item)
            unit_price = tiers[0][1] if tiers else None
            new_state[lcsc] = (unit_price, stock)

            prev = prev_state.get(lcsc)
            if prev is not None and prev[0] == unit_price and prev[1] == stock:
                continue

            deltas.append((lcsc, unit_price, stock))
            shard_id = lcsc % SHARD_COUNT
            changed_by_shard.setdefault(shard_id, []).append(
                {
                    "code": f"C{lcsc}",
                    "m": item.get("componentModelEn") or "",
                    "b": item.get("componentBrandEn") or "",
                    "c": item.get("secondSortName") or "",
                    "sc": item.get("firstSortName") or "",
                    "p": item.get("componentSpecificationEn") or "",
                    "l": item.get("componentLibraryType") or "expand",
                    "pr": 1 if item.get("preferredComponentFlag") else 0,
                    "d": item.get("describe") or "",
                    "ds": item.get("dataManualUrl") or "",
                    "t": tiers,
                    "price": unit_price,
                    "stock": stock,
                }
            )

        log(f"diff: {len(deltas):,} changed out of {len(fetched):,} scanned across {len(changed_by_shard):,} shards")

        delta_path = workdir / "deltas" / f"{args.date}.csv.gz"
        delta_path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(delta_path, "wt", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            for lcsc, price, stock in deltas:
                writer.writerow([lcsc, "" if price is None else price, stock])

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
                point = [args.date, item["price"], item["stock"]]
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
                    if hist and hist[-1][0] == args.date:
                        hist[-1] = point
                    else:
                        hist.append(point)
            write_shard(shard_path, shard)
            updated_shard_names.append(name)

        save_state(state_path, new_state)

        status = {
            "date": args.date,
            "updatedAt": datetime.now(timezone.utc).isoformat(),
            "mode": "daily-only" if args.daily_only else "hybrid",
            "dayBucket": day_bucket,
            "scannedParts": len(fetched),
            "trackedParts": len(new_state),
            "changedParts": len(deltas),
            "updatedShards": len(updated_shard_names),
            "shardCount": SHARD_COUNT,
            "crawlSeconds": round(elapsed, 1),
        }
        status_path = workdir / "meta" / "status.json"
        status_path.parent.mkdir(parents=True, exist_ok=True)
        status_path.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")

        if args.dry_run:
            log(f"dry run complete; output written to {workdir}")
            log(f"status: {json.dumps(status)}")
            return 0

        s3_sync_shards_up(endpoint_url, bucket, shards_dir, updated_shard_names)
        s3_upload(
            endpoint_url,
            bucket,
            f"deltas/{args.date}.csv.gz",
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
        log(f"uploaded {len(updated_shard_names)} shards + delta + state + status for {args.date}")
        return 0
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
