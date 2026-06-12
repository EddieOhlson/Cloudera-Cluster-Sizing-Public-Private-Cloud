#!/usr/bin/env python3
"""
cm_capacity_planner.py

Forward CAPACITY PLANNING calculator for a new or growing Cloudera cluster.

Takes your data volume, growth rate, replication factor, planning horizon,
and worker-node hardware spec, then computes:

  * Projected raw data at end of horizon
  * Required raw HDFS capacity (replication + temp/overhead + headroom)
  * Worker node count needed for STORAGE
  * Worker node count needed for COMPUTE (vcores + memory at target concurrency)
  * Recommended node count (max of the two, + growth buffer)
  * NameNode heap estimate from projected block count

Pure standard library -- no dependencies, no cluster connection needed.

Usage examples:
    # 100 TB today, 40%/yr growth, plan 24 months out, 12x8TB disks per node
    ./cm_capacity_planner.py --data-tb 100 --growth-pct 40 --months 24 \\
        --disks-per-node 12 --disk-tb 8 --cores-per-node 32 --ram-gb 256

    # Quick run with defaults, just storage math
    ./cm_capacity_planner.py --data-tb 250
"""

import argparse
import math
import sys

# ---------------------------------------------------------------------------
# Defaults / rules of thumb (override via CLI flags)
# ---------------------------------------------------------------------------
DEF_REPLICATION = 3        # HDFS default
DEF_OVERHEAD = 1.25        # temp/intermediate/spill data multiplier
DEF_MAX_FILL = 0.70        # never plan past 70% HDFS fill
DEF_OS_RESERVE = 0.10      # fraction of each disk lost to OS/non-HDFS use
DEF_BLOCK_MB = 128         # HDFS block size
DEF_NN_GB_PER_M_BLOCKS = 1.0   # ~1 GB NameNode heap per million blocks
DEF_YARN_CORE_FRACTION = 0.85  # vcores given to YARN (rest for OS/daemons)
DEF_YARN_RAM_FRACTION = 0.80   # RAM given to YARN
DEF_GROWTH_BUFFER = 0.10       # spare nodes on top of computed need


def project_data_tb(data_tb, annual_growth_pct, months):
    """Compound the data set forward over the planning horizon."""
    years = months / 12.0
    return data_tb * ((1 + annual_growth_pct / 100.0) ** years)


def storage_nodes(projected_tb, replication, overhead, max_fill,
                  disks_per_node, disk_tb, os_reserve):
    required_raw_tb = projected_tb * replication * overhead / max_fill
    usable_per_node_tb = disks_per_node * disk_tb * (1 - os_reserve)
    nodes = math.ceil(required_raw_tb / usable_per_node_tb)
    return required_raw_tb, usable_per_node_tb, nodes


def compute_nodes(peak_vcores, peak_ram_gb, cores_per_node, ram_gb_per_node,
                  yarn_core_fraction, yarn_ram_fraction):
    """Nodes needed to satisfy peak concurrent YARN demand."""
    yarn_cores_per_node = cores_per_node * yarn_core_fraction
    yarn_ram_per_node = ram_gb_per_node * yarn_ram_fraction
    by_cores = math.ceil(peak_vcores / yarn_cores_per_node) if peak_vcores else 0
    by_ram = math.ceil(peak_ram_gb / yarn_ram_per_node) if peak_ram_gb else 0
    return by_cores, by_ram


def namenode_heap_gb(projected_tb, block_mb, gb_per_million_blocks,
                     small_file_factor):
    """Estimate NameNode heap from projected block count.

    small_file_factor > 1 models clusters whose average file is smaller
    than one block (the classic small-files problem).
    """
    blocks = (projected_tb * 1024 * 1024) / block_mb * small_file_factor
    heap = (blocks / 1_000_000) * gb_per_million_blocks
    return blocks, max(heap, 4.0)  # 4 GB practical floor


def build_parser():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    data = p.add_argument_group("data profile")
    data.add_argument("--data-tb", type=float, required=True,
                      help="current raw (pre-replication) data size in TB")
    data.add_argument("--growth-pct", type=float, default=30.0,
                      help="annual data growth %% (default 30)")
    data.add_argument("--months", type=int, default=24,
                      help="planning horizon in months (default 24)")
    data.add_argument("--replication", type=int, default=DEF_REPLICATION)
    data.add_argument("--overhead", type=float, default=DEF_OVERHEAD,
                      help="temp/intermediate data multiplier (default 1.25)")
    data.add_argument("--max-fill", type=float, default=DEF_MAX_FILL,
                      help="max planned HDFS fill fraction (default 0.70)")
    data.add_argument("--small-file-factor", type=float, default=1.0,
                      help=">1 if avg file is smaller than a block (default 1)")

    hw = p.add_argument_group("worker node hardware")
    hw.add_argument("--disks-per-node", type=int, default=12)
    hw.add_argument("--disk-tb", type=float, default=8.0)
    hw.add_argument("--cores-per-node", type=int, default=32)
    hw.add_argument("--ram-gb", type=float, default=256.0)

    wl = p.add_argument_group("workload (optional -- enables compute sizing)")
    wl.add_argument("--peak-vcores", type=float, default=0,
                    help="peak concurrent YARN vcores demanded "
                         "(from utilization audit or estimate)")
    wl.add_argument("--peak-ram-gb", type=float, default=0,
                    help="peak concurrent YARN memory demanded, GB")

    p.add_argument("--buffer-pct", type=float, default=DEF_GROWTH_BUFFER * 100,
                   help="extra node buffer %% on top (default 10)")
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)

    projected_tb = project_data_tb(a.data_tb, a.growth_pct, a.months)

    required_raw_tb, usable_per_node_tb, n_storage = storage_nodes(
        projected_tb, a.replication, a.overhead, a.max_fill,
        a.disks_per_node, a.disk_tb, DEF_OS_RESERVE,
    )

    n_by_cores, n_by_ram = compute_nodes(
        a.peak_vcores, a.peak_ram_gb, a.cores_per_node, a.ram_gb,
        DEF_YARN_CORE_FRACTION, DEF_YARN_RAM_FRACTION,
    )
    n_compute = max(n_by_cores, n_by_ram)

    n_needed = max(n_storage, n_compute)
    n_recommended = math.ceil(n_needed * (1 + a.buffer_pct / 100.0))

    blocks, nn_heap = namenode_heap_gb(
        projected_tb, DEF_BLOCK_MB, DEF_NN_GB_PER_M_BLOCKS, a.small_file_factor
    )

    w = 72
    print("=" * w)
    print("CLOUDERA CLUSTER CAPACITY PLAN")
    print("=" * w)
    print(f"Current data:            {a.data_tb:>12,.1f} TB")
    print(f"Growth:                  {a.growth_pct:>12,.1f} % / year "
          f"over {a.months} months")
    print(f"Projected data:          {projected_tb:>12,.1f} TB")
    print("-" * w)
    print(f"Replication factor:      {a.replication:>12}")
    print(f"Overhead multiplier:     {a.overhead:>12.2f}")
    print(f"Max planned HDFS fill:   {a.max_fill * 100:>11.0f} %")
    print(f"Required RAW capacity:   {required_raw_tb:>12,.1f} TB")
    print("-" * w)
    print(f"Node spec: {a.disks_per_node} x {a.disk_tb:g} TB disks, "
          f"{a.cores_per_node} cores, {a.ram_gb:g} GB RAM")
    print(f"Usable HDFS per node:    {usable_per_node_tb:>12,.1f} TB")
    print(f"Nodes for STORAGE:       {n_storage:>12}")
    if n_compute:
        print(f"Nodes for COMPUTE:       {n_compute:>12} "
              f"(by cores: {n_by_cores}, by RAM: {n_by_ram})")
        binding = "storage" if n_storage >= n_compute else "compute"
        print(f"Binding constraint:      {binding:>12}")
    else:
        print("Nodes for COMPUTE:           (skipped -- pass --peak-vcores / "
              "--peak-ram-gb, ideally from cm_utilization_audit.py)")
    print("-" * w)
    print(f"RECOMMENDED WORKER NODES:{n_recommended:>12}   "
          f"(need {n_needed} + {a.buffer_pct:.0f}% buffer)")
    print("-" * w)
    print(f"Projected HDFS blocks:   {blocks:>12,.0f}")
    print(f"NameNode heap estimate:  {nn_heap:>12,.1f} GB"
          + ("   [small-file factor applied]" if a.small_file_factor > 1 else ""))
    print("=" * w)
    print("Notes: master/utility nodes are sized separately (typically 2-3 "
          "masters + 1 utility for small-mid clusters). Validate compute "
          "inputs against real peaks from cm_utilization_audit.py.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
