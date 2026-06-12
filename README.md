# Cloudera Cluster Sizing Toolkit

Python 3 scripts for sizing Cloudera clusters across deployment models:

| Script | Target | Purpose |
|---|---|---|
| `cdp_private_cloud_audit.py` | CDP Private Cloud Base / CDH 5-6 (on-prem) | Right-size from real utilization; on-prem actions (storage expansion, node purchases, container tuning) |
| `cdp_public_cloud_audit.py` | CDP Public Cloud **Data Hub** (AWS/Azure/GCP) | Right-size from real utilization; cloud actions (autoscale ranges, instance resizing, cost) |
| `cm_capacity_planner.py` | New / growing on-prem clusters | Offline capacity calculator (storage + compute math, NameNode heap) |

## Requirements

- Python 3.8+
- `requests` (audit scripts only): `pip install -r requirements.txt`

Both audit scripts use the Cloudera Manager REST API directly -- no
dependency on the deprecated Python 2-only `cm_api` library.

## 1. Private Cloud / on-prem audit

Connects directly to Cloudera Manager with HTTP Basic Auth.

```bash
./cdp_private_cloud_audit.py --host cm.example.com --user admin --password 'secret' --days 30
./cdp_private_cloud_audit.py --host cm.example.com --port 7183 --tls --no-verify --days 60
```

Environment variables: `CM_HOST`, `CM_PORT`, `CM_USER`, `CM_PASSWORD`
(recommended -- keeps passwords out of shell history).

Reports avg / p95 / peak over the window for: HDFS fill %, host CPU,
YARN vcore/memory allocation vs availability, pending containers, host
memory, swap. Red flags:

- HDFS p95 >= 70% -> start storage expansion (hardware lead times!)
- Sustained YARN pending containers -> compute-bound
- CPU p95 <= 30% -> over-provisioned or over-sized containers -- fix
  container sizing **before** buying hardware
- Memory p95 >= 90% or any swap -> memory pressure

## 2. Public Cloud (Data Hub) audit

Data Hub clusters run their own CM behind the **Knox gateway**. Connect
with your CDP **workload** username/password (set in your CDP user
profile), not your SSO login.

Find the endpoint: Management Console -> Data Hub Clusters -> your
cluster -> **Endpoints** tab -> `CM-API`.

```bash
./cdp_public_cloud_audit.py \
    --cm-api-url https://mycluster.myenv.a1b2.cloudera.site/mycluster/cdp-proxy-api/cm-api \
    --user my_workload_user --password 'workload-pass' --days 30
```

Environment variables: `CDP_CM_API_URL`, `CDP_WORKLOAD_USER`,
`CDP_WORKLOAD_PASSWORD`. Run once per Data Hub cluster (each has its
own CM).

Red flags are **cloud actions**, not hardware:

- CPU p95 >= 80% -> raise autoscale max or move to larger instances
- CPU p95 <= 25% -> paying for idle compute: lower autoscale min,
  downsize instances, schedule off-hours stop
- Pending containers -> autoscaling lagging or capped
- Local HDFS filling -> expand attached volumes (temp space only;
  primary data lives in S3/ADLS/GCS)

**Scope:** Data Hub only. CDW / CDE / DataFlow do not expose CM -- size
those with Cloudera Observability and the CDP control plane API.

## 3. Capacity planner (on-prem)

Pure standard library, no cluster connection.

```bash
./cm_capacity_planner.py --data-tb 100 --growth-pct 40 --months 24 \
    --disks-per-node 12 --disk-tb 8 --cores-per-node 32 --ram-gb 256 \
    --peak-vcores 400 --peak-ram-gb 3000
```

Math applied:

- **Storage:** projected data x replication (3) x overhead (1.25)
  / max fill (70%), divided by usable disk per node (10% OS reserve)
- **Compute:** peak concurrent YARN vcores / memory over per-node YARN
  capacity (85% cores, 80% RAM)
- **NameNode heap:** ~1 GB per million blocks, `--small-file-factor`
  for small-files clusters

> **Cloud note:** this planner's storage math does NOT apply to CDP
> Public Cloud -- data lives in object storage (pay per GB, no 3x
> replication, decoupled from compute). In the cloud, use the audit's
> peak vcores/RAM to set instance counts and autoscale ceilings instead.

Run `./cm_capacity_planner.py -h` for every tunable assumption.

## Recommended workflow

1. Run the matching audit script over 30-90 days to capture real peaks
   (month-end batch jobs, seasonality).
2. On-prem: feed peak `allocated_vcores` / `allocated_memory_mb` into
   `cm_capacity_planner.py` via `--peak-vcores` / `--peak-ram-gb`.
3. Cloud: use the same peaks to set instance group sizes and autoscale
   min/max instead.
4. If CPU p95 was low while YARN allocation was high, fix container
   sizing before adding capacity -- that fix is free.

> tsquery metric names vary slightly between CM versions. If a query
> returns "(no data returned)", paste it into CM's Charts page to find
> your version's equivalent and edit `SIZING_QUERIES`.

## License

Apache License 2.0 -- see [LICENSE](LICENSE).
