#!/usr/bin/env python3
"""Gather Prow job history for all CI jobs sharing an OpenShift CI cluster pool.

Steps:
  1. Search openshift/release for CI configs with matching cluster_claim labels
  2. Parse each config to extract test names that use cluster_claim
  3. Fetch Prow job history for each job
  4. Write structured JSON to stdout (or --output file)

Requirements:
  - gh CLI authenticated
  - PyYAML: pip install pyyaml
  - requests: pip install requests

Usage:
  python gather_data.py > data.json
  python gather_data.py --output data.json
  python gather_data.py --pool-owner obs --pool-version 4.22 --days 3
"""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone

import requests
import yaml


def gh_search_code(query: str, per_page: int = 30) -> list[dict]:
    """Search GitHub code via gh CLI."""
    result = subprocess.run(
        [
            "gh", "api", "--method", "GET", "search/code",
            "-f", f"q={query}",
            "-f", f"per_page={per_page}",
            "--jq", ".items",
        ],
        capture_output=True, text=True, timeout=30,
    )
    if result.returncode != 0:
        print(f"Warning: gh search failed: {result.stderr}", file=sys.stderr)
        return []
    return json.loads(result.stdout) if result.stdout.strip() else []


def find_pool_configs(owner: str, version: str) -> list[str]:
    """Find CI config paths in openshift/release that use a specific cluster pool."""
    query = (
        f'"owner: {owner}" "version: \\"{version}\\"" '
        f"cluster_claim repo:openshift/release path:ci-operator/config"
    )
    items = gh_search_code(query)
    return sorted({item["path"] for item in items})


def fetch_raw_config(config_path: str) -> str:
    """Fetch a raw CI config file from openshift/release."""
    url = f"https://raw.githubusercontent.com/openshift/release/master/{config_path}"
    resp = requests.get(url, timeout=15)
    resp.raise_for_status()
    return resp.text


def extract_cluster_claim_tests(config_yaml: str) -> list[str]:
    """Extract test names that use cluster_claim from a CI config."""
    data = yaml.safe_load(config_yaml)
    tests = []
    for test in data.get("tests", []):
        if "cluster_claim" in test:
            tests.append(test["as"])
    return tests


def config_path_to_job_prefix(config_path: str) -> str:
    """Convert a CI config path to the Prow job name prefix.

    Example:
      ci-operator/config/openshift/lightspeed-service/openshift-lightspeed-service-main.yaml
      -> pull-ci-openshift-lightspeed-service-main
    """
    filename = config_path.rsplit("/", 1)[-1]
    base = filename.replace(".yaml", "")
    return f"pull-ci-{base}"


def fetch_prow_job_history(job_name: str, max_builds: int = 30) -> list[dict]:
    """Fetch recent build history from Prow job-history page."""
    url = (
        f"https://prow.ci.openshift.org/job-history/"
        f"gs/test-platform-results/pr-logs/directory/{job_name}"
    )
    try:
        resp = requests.get(url, timeout=30)
        resp.raise_for_status()
    except requests.RequestException as e:
        print(f"Warning: failed to fetch {job_name}: {e}", file=sys.stderr)
        return []

    match = re.search(r"var allBuilds\s*=\s*(\[.*?\]);", resp.text, re.DOTALL)
    if not match:
        return []

    try:
        builds = json.loads(match.group(1))
    except json.JSONDecodeError:
        return []

    results = []
    for b in builds[:max_builds]:
        duration_ns = int(b.get("Duration", 0))
        duration_sec = duration_ns // 1_000_000_000
        refs = b.get("Refs", {})
        pulls = refs.get("pulls", [])
        pr_number = pulls[0].get("number") if pulls else None
        repo = f"{refs.get('org', '')}/{refs.get('repo', '')}" if refs.get("org") else None

        results.append({
            "started": b.get("Started", ""),
            "duration_sec": duration_sec,
            "result": b.get("Result", "UNKNOWN"),
            "pr_number": pr_number,
            "repo": repo,
            "build_id": b.get("ID", ""),
            "spyglass_link": b.get("SpyglassLink", ""),
        })

    return results


def main():
    parser = argparse.ArgumentParser(description="Gather cluster pool demand data from Prow")
    parser.add_argument("--pool-owner", default="obs", help="ClusterPool owner label (default: obs)")
    parser.add_argument("--pool-version", default="4.22", help="OCP version label (default: 4.22)")
    parser.add_argument("--days", type=int, default=3, help="Only include builds from the last N days (default: 3)")
    parser.add_argument("--max-builds", type=int, default=30, help="Max builds per job to fetch (default: 30)")
    parser.add_argument("--output", "-o", help="Output file (default: stdout)")
    args = parser.parse_args()

    cutoff = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    from datetime import timedelta
    cutoff = cutoff - timedelta(days=args.days)
    cutoff_iso = cutoff.isoformat()

    print(f"Searching for CI configs with owner={args.pool_owner}, version={args.pool_version}...",
          file=sys.stderr)
    config_paths = find_pool_configs(args.pool_owner, args.pool_version)
    print(f"Found {len(config_paths)} CI config files", file=sys.stderr)

    all_jobs = []

    for config_path in config_paths:
        org_repo_parts = config_path.split("/")[3:5]
        org_repo = "/".join(org_repo_parts) if len(org_repo_parts) == 2 else config_path

        print(f"  Parsing {config_path}...", file=sys.stderr)
        try:
            raw = fetch_raw_config(config_path)
            test_names = extract_cluster_claim_tests(raw)
        except Exception as e:
            print(f"    Warning: failed to parse: {e}", file=sys.stderr)
            continue

        if not test_names:
            print(f"    No cluster_claim tests found", file=sys.stderr)
            continue

        job_prefix = config_path_to_job_prefix(config_path)

        for test_name in test_names:
            job_name = f"{job_prefix}-{test_name}"
            print(f"    Fetching history for {job_name}...", file=sys.stderr)
            builds = fetch_prow_job_history(job_name, max_builds=args.max_builds)

            recent_builds = [
                b for b in builds
                if b["started"] >= cutoff_iso
            ]

            all_jobs.append({
                "job_name": job_name,
                "repo": org_repo,
                "config_path": config_path,
                "test_name": test_name,
                "builds": recent_builds,
                "total_builds_fetched": len(builds),
            })
            print(f"      {len(recent_builds)} builds in last {args.days} days "
                  f"({len(builds)} total fetched)", file=sys.stderr)

    output = {
        "metadata": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "pool_owner": args.pool_owner,
            "pool_version": args.pool_version,
            "days": args.days,
            "cutoff": cutoff_iso,
        },
        "jobs": all_jobs,
    }

    json_str = json.dumps(output, indent=2)
    if args.output:
        with open(args.output, "w") as f:
            f.write(json_str)
        print(f"Wrote {args.output}", file=sys.stderr)
    else:
        print(json_str)


if __name__ == "__main__":
    main()
