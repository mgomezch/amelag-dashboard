#!/usr/bin/env python3
"""
check_upstream.py
Monitors and synchronizes data from the upstream AMELAG wastewater repository:
https://github.com/robert-koch-institut/Abwassersurveillance_AMELAG

Commands:
  --check           : Check if new commits exist upstream (exit code 2 if new commit, 0 if up to date).
  --sync            : Download new data, rebuild site if data changed, and record commit hash.
  --force           : Force full download and rebuild even if commit hash or TSV data matches.
  --check-freshness : Exit 0 if fresh data was synced within --max-age-days (default 14), else exit 1.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request

UPSTREAM_REPO = "https://github.com/robert-koch-institut/Abwassersurveillance_AMELAG.git"
UPSTREAM_BRANCH = "refs/heads/main"
RAW_BASE_URL = "https://raw.githubusercontent.com/robert-koch-institut/Abwassersurveillance_AMELAG/main"
DEFAULT_MAX_AGE_DAYS = 14


def file_sha256(path):
    """Return the hex SHA-256 digest of a file, or None if it does not exist."""
    if not os.path.exists(path):
        return None
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def download_file(url, target_path, retries=3, timeout=120):
    """Download a file with a User-Agent header, timeout, and automatic retry."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "amelag-dashboard-updater/1.0 (https://github.com/mgomezch/amelag-dashboard)"}
    )
    for attempt in range(1, retries + 1):
        try:
            temp_path = f"{target_path}.tmp"
            with urllib.request.urlopen(req, timeout=timeout) as response, open(temp_path, "wb") as out_file:
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    out_file.write(chunk)
            os.replace(temp_path, target_path)
            return True
        except Exception as e:
            print(f"  Attempt {attempt}/{retries} failed downloading {url}: {e}", file=sys.stderr)
            if attempt < retries:
                time.sleep(2 * attempt)
            else:
                raise


def get_remote_head():
    cmd = ["git", "ls-remote", UPSTREAM_REPO, UPSTREAM_BRANCH]
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.PIPE, text=True, timeout=30)
        parts = out.strip().split()
        if parts:
            return parts[0].strip()
    except Exception as e:
        print(f"Error querying remote head: {e}", file=sys.stderr)
    return None


def get_recorded_head(commit_file):
    if os.path.exists(commit_file):
        try:
            with open(commit_file, "r", encoding="utf-8") as f:
                return f.read().strip()
        except Exception as e:
            print(f"Warning: could not read {commit_file}: {e}", file=sys.stderr)
    return None


def parse_utc_timestamp(raw):
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_last_fresh_timestamp(root_dir):
    """Read the UTC timestamp of the last fresh data sync from data/last_fresh_data.txt.

    Falls back to data/national.json meta.generated_at if the timestamp file is absent.
    """
    fresh_file = os.path.join(root_dir, "data", "last_fresh_data.txt")
    if os.path.exists(fresh_file):
        try:
            with open(fresh_file, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            if raw:
                return parse_utc_timestamp(raw)
        except Exception as e:
            print(f"Warning: could not parse {fresh_file}: {e}", file=sys.stderr)

    national_file = os.path.join(root_dir, "data", "national.json")
    if os.path.exists(national_file):
        try:
            with open(national_file, "r", encoding="utf-8") as f:
                meta = json.load(f).get("meta", {})
            if meta.get("generated_at"):
                return parse_utc_timestamp(meta["generated_at"])
        except Exception as e:
            print(f"Warning: could not read {national_file}: {e}", file=sys.stderr)

    return None


def record_last_fresh_timestamp(root_dir, dt=None):
    """Write the UTC ISO-8601 timestamp of the latest fresh data sync."""
    if dt is None:
        dt = datetime.now(timezone.utc)
    fresh_file = os.path.join(root_dir, "data", "last_fresh_data.txt")
    os.makedirs(os.path.dirname(fresh_file), exist_ok=True)
    formatted = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(fresh_file, "w", encoding="utf-8") as f:
        f.write(f"{formatted}\n")
    return formatted


def check_freshness(root_dir, max_age_days=DEFAULT_MAX_AGE_DAYS, now=None):
    """Return (is_fresh, age_days, last_fresh_dt) against max_age_days."""
    if now is None:
        now = datetime.now(timezone.utc)
    last_fresh = get_last_fresh_timestamp(root_dir)
    if last_fresh is None:
        return False, None, None
    age_days = (now - last_fresh).total_seconds() / 86400.0
    return age_days < max_age_days, age_days, last_fresh


def write_github_outputs(output_path, values):
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as f:
        for key, val in values.items():
            f.write(f"{key}={val}\n")


def sync_data(root_dir, remote_sha, commit_file, force=False):
    agg_file = os.path.join(root_dir, "amelag_aggregierte_kurve.tsv")
    sites_file = os.path.join(root_dir, "amelag_einzelstandorte.tsv")

    print(f"Fetching latest dataset from RKI AMELAG (upstream commit {remote_sha[:7]})...")

    old_agg_hash = file_sha256(agg_file)
    url_agg = f"{RAW_BASE_URL}/amelag_aggregierte_kurve.tsv"
    print(f"  Downloading {url_agg}...")
    download_file(url_agg, agg_file)
    new_agg_hash = file_sha256(agg_file)

    data_changed = (new_agg_hash != old_agg_hash)
    site_rebuilt = False

    if data_changed or force:
        url_sites = f"{RAW_BASE_URL}/amelag_einzelstandorte.tsv"
        print(f"  Downloading {url_sites}...")
        download_file(url_sites, sites_file)

        print("Rebuilding dashboard static pages and data structures...")
        import build
        build.build_all(root_dir)
        site_rebuilt = True

        if data_changed:
            ts = record_last_fresh_timestamp(root_dir)
            print(f"Fresh data detected; recorded {ts} in data/last_fresh_data.txt.")
        else:
            print("Forced rebuild completed with unchanged TSV data; preserving existing data/last_fresh_data.txt.")
    else:
        print("Upstream commit did not change amelag_aggregierte_kurve.tsv; skipping site download and rebuild.")

    print(f"Recording upstream commit {remote_sha} into {commit_file}...")
    os.makedirs(os.path.dirname(commit_file), exist_ok=True)
    with open(commit_file, "w", encoding="utf-8") as f:
        f.write(f"{remote_sha}\n")

    print("Data synchronization complete!")
    return {"data_changed": data_changed, "site_rebuilt": site_rebuilt}


def main():
    parser = argparse.ArgumentParser(description="Check and sync AMELAG data from RKI repository")
    parser.add_argument("--check", action="store_true", help="Check if upstream has new commits")
    parser.add_argument("--sync", action="store_true", help="Sync data if new upstream commits are detected")
    parser.add_argument("--force", action="store_true", help="Force sync even if up to date")
    parser.add_argument("--check-freshness", action="store_true", help="Verify fresh data was synced within --max-age-days")
    parser.add_argument("--max-age-days", type=float, default=DEFAULT_MAX_AGE_DAYS, help="Maximum allowed age in days before alerting (default: 14)")
    parser.add_argument("--github-output", default=None, help="Optional path to GitHub Actions GITHUB_OUTPUT file")
    parser.add_argument("--dir", default=".", help="Root directory of amelag-dashboard project")

    args = parser.parse_args()
    root_dir = os.path.abspath(args.dir)
    sys.path.insert(0, os.path.join(root_dir, "scripts"))
    commit_file = os.path.join(root_dir, "data", "upstream_commit.txt")

    if args.check_freshness:
        is_fresh, age_days, last_fresh = check_freshness(root_dir, max_age_days=args.max_age_days)
        if last_fresh is None:
            print("STALE: Could not determine last fresh data timestamp.", file=sys.stderr)
            sys.exit(1)
        ts_str = last_fresh.strftime("%Y-%m-%dT%H:%M:%SZ")
        if is_fresh:
            print(f"FRESH: Last fresh data was synced at {ts_str} ({age_days:.1f} days ago; alert threshold: {args.max_age_days:g} days).")
            sys.exit(0)
        else:
            print(
                f"STALE: No fresh data in {age_days:.1f} days (last fresh data: {ts_str}; alert threshold: {args.max_age_days:g} days).",
                file=sys.stderr,
            )
            sys.exit(1)

    remote_sha = get_remote_head()
    if not remote_sha:
        print("Failed to resolve upstream repository HEAD.", file=sys.stderr)
        sys.exit(1)

    recorded_sha = get_recorded_head(commit_file)
    print(f"Upstream HEAD SHA : {remote_sha}")
    print(f"Recorded local SHA: {recorded_sha or '(none)'}")

    has_new_commit = (remote_sha != recorded_sha)

    if args.check:
        if has_new_commit:
            print("STATUS: New upstream commits available.")
            sys.exit(2)
        else:
            print("STATUS: Up to date.")
            sys.exit(0)

    if args.sync:
        if has_new_commit or args.force:
            result = sync_data(root_dir, remote_sha, commit_file, force=args.force)
            write_github_outputs(args.github_output, {
                "synced": "true",
                "data_changed": "true" if result["data_changed"] else "false",
                "site_rebuilt": "true" if result["site_rebuilt"] else "false",
            })
            sys.exit(0)
        else:
            print("No updates needed. Upstream is identical to recorded SHA.")
            write_github_outputs(args.github_output, {
                "synced": "false",
                "data_changed": "false",
                "site_rebuilt": "false",
            })
            sys.exit(0)

    # Default action if neither --check nor --sync is specified
    if has_new_commit:
        print("New commits detected. Run with --sync to fetch and rebuild.")
        sys.exit(2)
    else:
        print("Up to date.")
        sys.exit(0)


if __name__ == "__main__":
    main()
