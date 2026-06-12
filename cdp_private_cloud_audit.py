#!/usr/bin/env python3
"""
cdp_private_cloud_audit.py

Utilization audit for CDP PRIVATE CLOUD BASE (and legacy CDH 5/6) clusters.

Connects DIRECTLY to Cloudera Manager (host:port, HTTP Basic Auth), pulls
the key sizing metrics over a long window (default 30 days), computes
average / p95 / peak for each, and prints a sizing summary with red flags
oriented toward ON-PREM decisions: storage expansion, node purchases,
container right-sizing.

Requirements:
    pip install requests

Usage:
    ./cdp_private_cloud_audit.py --host cm.example.com --user admin --password 'secret'
    ./cdp_private_cloud_audit.py --host cm.example.com --port 7183 --tls --days 60

    Environment variables: CM_HOST, CM_PORT, CM_USER, CM_PASSWORD
"""

import argparse
import logging
import os
import statistics
import sys
from datetime import datetime, timedelta

try:
    import requests
except ImportError:
    sys.exit("This script requires the 'requests' package: pip install requests")

LOG = logging.getLogger("cdp_private_cloud_audit")

SIZING_QUERIES = {
    "hdfs_capacity_used_pct": (
        "select 100 * dfs_capacity_used / dfs_capacity where category = SERVICE",
        "HDFS capacity used (%)",
    ),
    "hdfs_capacity_used_bytes": (
        "select dfs_capacity_used where category = SERVICE",
        "HDFS capacity used (bytes)",
    ),
    "host_cpu_pct": (
        "select cpu_percent_across_hosts",
        "Cluster-wide host CPU (%)",
    ),
    "yarn_vcores_allocated": (
        "select allocated_vcores_cumulative where category = SERVICE",
        "YARN vcores allocated",
    ),
    "yarn_vcores_available": (
        "select available_vcores where category = SERVICE",
        "YARN vcores available",
    ),
    "yarn_memory_allocated_mb": (
        "select allocated_memory_mb_cumulative where category = SERVICE",
        "YARN memory allocated (MB)",
    ),
    "yarn_memory_available_mb": (
        "select available_memory_mb where category = SERVICE",
        "YARN memory available (MB)",
    ),
    "yarn_pending_containers": (
        "select pending_containers_cumulative where category = SERVICE",
        "YARN pending containers (queuing!)",
    ),
    "host_mem_used_pct": (
        "select 100 * physical_memory_used / physical_memory_total",
        "Host physical memory used (%)",
    ),
    "host_swap_used": (
        "select swap_used",
        "Host swap used (bytes) -- any sustained value is a red flag",
    ),
}

HDFS_PCT_WARN = 70.0
CPU_P95_HOT = 80.0
CPU_P95_COLD = 30.0
MEM_PCT_WARN = 90.0


class CmDirectClient:
    """Direct Cloudera Manager REST client (CDP Private Cloud Base / CDH)."""

    def __init__(self, host, port, user, password, use_tls, verify_tls):
        scheme = "https" if use_tls else "http"
        self.base = f"{scheme}://{host}:{port}/api"
        self.session = requests.Session()
        self.session.auth = (user, password)
        self.session.verify = verify_tls
        self.version = self._detect_version()
        LOG.info("Using CM API v%s at %s", self.version, self.base)

    def _detect_version(self):
        resp = self.session.get(f"{self.base}/version", timeout=30)
        resp.raise_for_status()
        return resp.text.strip().lstrip("v")

    def query_timeseries(self, tsquery, from_time, to_time):
        url = f"{self.base}/v{self.version}/timeseries"
        params = {
            "query": tsquery,
            "from": from_time.isoformat(),
            "to": to_time.isoformat(),
        }
        resp = self.session.get(url, params=params, timeout=120)
        resp.raise_for_status()
        series = []
        for item in resp.json().get("items", []):
            series.extend(item.get("timeSeries", []))
        return series


def summarize(values):
    if not values:
        return None
    values = sorted(values)
    p95_idx = max(0, int(round(0.95 * len(values))) - 1)
    return (statistics.fmean(values), values[p95_idx], values[-1])


def collect(client, from_time, to_time):
    results = {}
    for key, (tsquery, _desc) in SIZING_QUERIES.items():
        LOG.info("Querying: %s", tsquery)
        try:
            series_list = client.query_timeseries(tsquery, from_time, to_time)
        except requests.RequestException as exc:
            LOG.warning("Query failed (%s): %s", key, exc)
            results[key] = {}
            continue
        per_entity = {}
        for series in series_list:
            entity = series.get("metadata", {}).get("entityName", "unknown")
            points = [d["value"] for d in series.get("data", [])
                      if d.get("value") is not None]
            stats = summarize(points)
            if stats:
                per_entity[entity] = stats
        results[key] = per_entity
    return results


def fmt(stats):
    avg, p95, peak = stats
    return f"avg {avg:,.1f} | p95 {p95:,.1f} | peak {peak:,.1f}"


def report(results, days):
    flags = []
    print("=" * 72)
    print(f"CDP PRIVATE CLOUD UTILIZATION AUDIT  (last {days} days)")
    print(f"Generated: {datetime.now():%Y-%m-%d %H:%M}")
    print("=" * 72)

    for key, (_tsquery, desc) in SIZING_QUERIES.items():
        per_entity = results.get(key, {})
        print(f"\n{desc}")
        if not per_entity:
            print("  (no data returned)")
            continue
        for entity, stats in sorted(per_entity.items()):
            print(f"  {entity:<30} {fmt(stats)}")

    # On-prem oriented red flags ------------------------------------------
    for entity, (avg, p95, peak) in results.get("hdfs_capacity_used_pct", {}).items():
        if p95 >= HDFS_PCT_WARN:
            flags.append(
                f"HDFS ({entity}) p95 usage {p95:.0f}% >= {HDFS_PCT_WARN:.0f}%: "
                "plan storage expansion now (target <70-75%). Hardware lead "
                "times mean starting procurement early."
            )
    for entity, (avg, p95, peak) in results.get("host_cpu_pct", {}).items():
        if p95 >= CPU_P95_HOT:
            flags.append(
                f"CPU p95 {p95:.0f}%: compute-bound; add worker nodes or "
                "rebalance workloads across queues."
            )
        elif p95 <= CPU_P95_COLD:
            flags.append(
                f"CPU p95 only {p95:.0f}%: likely over-provisioned OR YARN "
                "containers over-sized -- fix container sizing before buying "
                "hardware."
            )
    for entity, (avg, p95, peak) in results.get("yarn_pending_containers", {}).items():
        if avg > 0:
            flags.append(
                f"YARN ({entity}) averages {avg:.0f} pending containers: jobs "
                "are queuing; effectively at compute capacity."
            )
    for entity, (avg, p95, peak) in results.get("host_mem_used_pct", {}).items():
        if p95 >= MEM_PCT_WARN:
            flags.append(f"Host memory p95 {p95:.0f}% on {entity}: memory pressure.")
    for entity, (avg, p95, peak) in results.get("host_swap_used", {}).items():
        if avg > 0:
            flags.append(f"Swap in use on {entity}: hosts are memory-starved.")

    print("\n" + "=" * 72)
    print("RED FLAGS (on-prem actions)")
    print("=" * 72)
    if flags:
        for f in flags:
            print(f"  [!] {f}")
    else:
        print("  None detected at current thresholds.")
    print("\nNext step: feed peak YARN vcores/memory into cm_capacity_planner.py")
    print()


def build_parser():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--host", default=os.environ.get("CM_HOST", "localhost"))
    p.add_argument("--port", type=int,
                   default=int(os.environ.get("CM_PORT", "7180")),
                   help="7180 (http) or 7183 (https)")
    p.add_argument("--user", default=os.environ.get("CM_USER", "admin"))
    p.add_argument("--password", default=os.environ.get("CM_PASSWORD", "admin"))
    p.add_argument("--tls", action="store_true", help="use https")
    p.add_argument("--no-verify", action="store_true",
                   help="skip TLS certificate verification")
    p.add_argument("--days", type=int, default=30,
                   help="lookback window in days (default 30)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(message)s",
    )
    to_time = datetime.now()
    from_time = to_time - timedelta(days=args.days)
    try:
        client = CmDirectClient(
            args.host, args.port, args.user, args.password,
            use_tls=args.tls, verify_tls=not args.no_verify,
        )
        results = collect(client, from_time, to_time)
    except requests.RequestException as exc:
        LOG.error("Could not reach Cloudera Manager: %s", exc)
        return 1
    report(results, args.days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
