#!/usr/bin/env python3
"""
cdp_public_cloud_audit.py

Utilization audit for CDP PUBLIC CLOUD **Data Hub** clusters.

Data Hub clusters run their own Cloudera Manager behind the Knox gateway.
This script connects through Knox using your CDP WORKLOAD username and
password, pulls the key sizing metrics over a long window, and prints a
summary with CLOUD-oriented recommendations: autoscaling ranges, instance
group resizing, and object-storage notes -- not "buy more nodes."

Finding your CM API base URL:
    CDP Management Console -> Data Hub Clusters -> <your cluster>
    -> Endpoints tab -> "CM-API" endpoint. It looks like:
    https://<cluster>.<env>.<id>.cloudera.site/<cluster>/cdp-proxy-api/cm-api

Credentials:
    Your CDP *workload* username and *workload* password
    (set under your CDP user profile -> Set Workload Password),
    NOT your SSO login and NOT a CM admin account.

Scope / limitations:
    * Covers Data Hub clusters only. CDW / CDE / DataFlow do not expose CM;
      size those via Cloudera Observability and the control plane API.
    * Run once per Data Hub cluster (each has its own CM).

Requirements:
    pip install requests

Usage:
    ./cdp_public_cloud_audit.py \\
        --cm-api-url https://mycluster.myenv.a1b2.cloudera.site/mycluster/cdp-proxy-api/cm-api \\
        --user my_workload_user --password 'workload-pass' --days 30

    Environment variables: CDP_CM_API_URL, CDP_WORKLOAD_USER, CDP_WORKLOAD_PASSWORD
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

LOG = logging.getLogger("cdp_public_cloud_audit")

SIZING_QUERIES = {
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
        "YARN pending containers (autoscale lag / ceiling)",
    ),
    "host_mem_used_pct": (
        "select 100 * physical_memory_used / physical_memory_total",
        "Host physical memory used (%)",
    ),
    # HDFS on Data Hub is typically only temp/working space; primary data
    # lives in S3/ADLS/GCS. Still worth watching -- filling local HDFS
    # breaks jobs even when object storage is fine.
    "hdfs_capacity_used_pct": (
        "select 100 * dfs_capacity_used / dfs_capacity where category = SERVICE",
        "Local HDFS used (%) -- temp/working space, primary data is in object storage",
    ),
}

CPU_P95_HOT = 80.0
CPU_P95_COLD = 25.0
MEM_PCT_WARN = 90.0
HDFS_PCT_WARN = 70.0


class KnoxCmClient:
    """Cloudera Manager REST client proxied through the Knox gateway."""

    def __init__(self, cm_api_url, user, password, verify_tls):
        # e.g. https://cluster.env.id.cloudera.site/cluster/cdp-proxy-api/cm-api
        self.base = cm_api_url.rstrip("/")
        self.session = requests.Session()
        self.session.auth = (user, password)
        self.session.verify = verify_tls
        self.version = self._detect_version()
        LOG.info("Using CM API v%s via Knox at %s", self.version, self.base)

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


def report(results, days, cluster_label):
    flags = []
    print("=" * 72)
    print(f"CDP PUBLIC CLOUD (DATA HUB) UTILIZATION AUDIT  (last {days} days)")
    print(f"Cluster:   {cluster_label}")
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

    # Cloud-oriented red flags --------------------------------------------
    for entity, (avg, p95, peak) in results.get("host_cpu_pct", {}).items():
        if p95 >= CPU_P95_HOT:
            flags.append(
                f"CPU p95 {p95:.0f}%: raise the autoscale MAX on your worker "
                "instance group, or move to a larger instance type "
                "(vertical scale) if already at max."
            )
        elif p95 <= CPU_P95_COLD:
            flags.append(
                f"CPU p95 only {p95:.0f}%: you are paying for idle compute. "
                "Lower the autoscale MIN, downsize the instance type, or "
                "enable/verify autoscaling and scheduled stop for off-hours."
            )
    for entity, (avg, p95, peak) in results.get("yarn_pending_containers", {}).items():
        if avg > 0:
            flags.append(
                f"YARN ({entity}) averages {avg:.0f} pending containers: "
                "autoscaling is lagging demand or capped -- raise the max "
                "node count or pre-scale before known batch windows."
            )
    for entity, (avg, p95, peak) in results.get("host_mem_used_pct", {}).items():
        if p95 >= MEM_PCT_WARN:
            flags.append(
                f"Host memory p95 {p95:.0f}% on {entity}: switch the worker "
                "instance group to a memory-optimized instance family."
            )
    for entity, (avg, p95, peak) in results.get("hdfs_capacity_used_pct", {}).items():
        if p95 >= HDFS_PCT_WARN:
            flags.append(
                f"Local HDFS ({entity}) p95 {p95:.0f}%: temp/working space is "
                "filling. Add/expand attached volumes on the instance group "
                "or clean up intermediate data -- this breaks jobs even "
                "though primary data is safe in object storage."
            )

    print("\n" + "=" * 72)
    print("RED FLAGS (cloud actions: autoscale / resize, not hardware)")
    print("=" * 72)
    if flags:
        for f in flags:
            print(f"  [!] {f}")
    else:
        print("  None detected at current thresholds.")

    print("\nCost reminders:")
    print("  * Primary data is in object storage: storage cost = GB x $/GB/mo,")
    print("    independent of node count. No 3x replication to provision.")
    print("  * Compute cost scales with node-hours: the cheapest capacity fix")
    print("    is usually a tighter autoscale range, not a bigger cluster.")
    print("  * CDW / CDE / DataFlow are not covered here -- use Cloudera")
    print("    Observability and the control plane API for those.")
    print()


def build_parser():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--cm-api-url",
                   default=os.environ.get("CDP_CM_API_URL"),
                   help="Knox-proxied CM-API endpoint from the Data Hub "
                        "cluster's Endpoints tab")
    p.add_argument("--user",
                   default=os.environ.get("CDP_WORKLOAD_USER"),
                   help="CDP workload username")
    p.add_argument("--password",
                   default=os.environ.get("CDP_WORKLOAD_PASSWORD"),
                   help="CDP workload password")
    p.add_argument("--no-verify", action="store_true",
                   help="skip TLS certificate verification (self-signed CA)")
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
    missing = [n for n, v in
               [("--cm-api-url", args.cm_api_url),
                ("--user", args.user),
                ("--password", args.password)] if not v]
    if missing:
        LOG.error("Missing required arguments: %s "
                  "(or set CDP_CM_API_URL / CDP_WORKLOAD_USER / "
                  "CDP_WORKLOAD_PASSWORD)", ", ".join(missing))
        return 2

    to_time = datetime.now()
    from_time = to_time - timedelta(days=args.days)
    try:
        client = KnoxCmClient(
            args.cm_api_url, args.user, args.password,
            verify_tls=not args.no_verify,
        )
        results = collect(client, from_time, to_time)
    except requests.RequestException as exc:
        LOG.error("Could not reach CM via Knox: %s", exc)
        LOG.error("Check the CM-API endpoint URL, your workload password, "
                  "and that your IP is allowed by the environment's "
                  "security group / network rules.")
        return 1

    cluster_label = args.cm_api_url.split("//")[-1].split(".")[0]
    report(results, args.days, cluster_label)
    return 0


if __name__ == "__main__":
    sys.exit(main())
