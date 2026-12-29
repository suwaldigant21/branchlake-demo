# BranchLake replica-to-branch demo

The demo starts PostgreSQL 18 primary and standby instances, checkpoints the standby, promotes a separate instance, and verifies that the two histories diverge. It uses a synthetic inventory table and private Unix sockets. Every run gets a fresh directory under `.runs/`, with its own data, socket, and logs.

## Reviewer guide

The default branch contains the managed branch CLI, safety checks, and the ZFS, XFS and DuckDB benchmark harnesses with their run evidence. Git tags identify the versions used for the benchmarks.

| Review area | Where to look |
| --- | --- |
| Lifecycle and isolation | [Architecture](#architecture), [managed branch CLI and integration tests](#manage-branches-and-aggregate-in-duckdb) |
| ZFS clone versus full copy | [Three runs with CSVs, contexts and summaries](benchmarks/), [ten-pair 1 GiB-class baseline](#measured-1-gib-class-baseline) |
| PostgreSQL 18 COPY versus CLONE on XFS | [Run instructions](#try-the-postgresql-18-file-clone-on-xfs) and [ten-pair trial evidence](benchmarks/xfs-150000/) |
| DuckDB scaling from 2 to 20 branches | [Run instructions](#duckdb-scaling-benchmark) and [three-method results and plans](benchmarks/duckdb-25000-fanout/) |
| Frozen benchmark source | [ZFS v1](https://github.com/suwaldigant21/branchlake-demo/tree/benchmark-v1), [ZFS v2](https://github.com/suwaldigant21/branchlake-demo/tree/benchmark-v2), [XFS](https://github.com/suwaldigant21/branchlake-demo/tree/benchmark-xfs-v1), [DuckDB H2](https://github.com/suwaldigant21/branchlake-demo/tree/benchmark-h2-v1) |

The ZFS trials use a separate PostgreSQL instance per branch. The XFS trials copy a database within an existing instance. The DuckDB trials compare equivalent grouped queries against multiple running instances. Each set measures a different part of the system.

## Architecture

```mermaid
flowchart LR
    P[PostgreSQL 18 primary] -->|WAL streaming| R[Read-only replica]
    R -->|Clean stop and snapshot| S[replica@seed]
    S -->|ZFS clone| A[Private writable branch A]
    S -->|ZFS clone| B[Private writable branch B]
    S -->|Full file copy| F[Benchmark baseline on the same pool]
    A -->|Read-only attachment| D[DuckDB aggregation]
    B -->|Read-only attachment| D
```

## Setup

On an Ubuntu system with PostgreSQL 18 packages available, install the server and client tools and OpenZFS, then sync the Python environment with uv. The benchmark uses Bash, GNU coreutils and util-linux commands.

```bash
git clone https://github.com/suwaldigant21/branchlake-demo.git
cd branchlake-demo
sudo apt install postgresql-18 postgresql-client-18 zfsutils-linux
uv sync --locked
```

Use the binaries from PostgreSQL 18 and a Python 3.14 interpreter. Run the demo as a normal user from an interactive Ubuntu terminal. ZFS commands request `sudo` for storage operations. Branch and trial PostgreSQL processes use private Unix sockets.

## Run with ZFS

In your regular Ubuntu terminal, install the ZFS commands and then run the demo under your usual account.

```bash
sudo apt install zfsutils-linux
./demo.sh zfs
```

The script asks `sudo` to load the ZFS module. It creates a uniquely named, 4 GiB sparse file-backed pool using a newly created `pool.img` in the run directory. It snapshots `replica@seed`, clones it into a separate dataset, and prints the clone's origin as a check.

## Run the PostgreSQL sequence with a full copy

```bash
./demo.sh copy
```

Copy mode uses a complete file copy of the cleanly stopped replica as its checkpoint. Both modes exercise the same PostgreSQL startup, promotion, and isolation checks. The script uses the workspace-local PostgreSQL packages under `.runtime/ubuntu` when available, or the system PostgreSQL 18 binaries under `/usr/lib/postgresql/18/bin`.

## Python environment

BranchLake uses uv for Python work. In a fresh checkout, sync the locked environment from the demo directory.

```bash
uv sync --locked --python /usr/bin/python3
source .venv/bin/activate
```

The PostgreSQL demo itself runs with Bash and SQL and needs no Python dependencies.

## Manage branches and aggregate in DuckDB

Set `run_dir` to the directory printed by `demo.sh`. The same CLI works with the ZFS seed or the full-copy mode for local testing. Each managed branch gets a distinct port number within the run's private socket directory. Reset starts a fresh generation from the same seed, switches the endpoint, and preserves the edited generation offline. Delete removes the named managed branch and its managed generations.

```bash
uv run --locked branchlake.py "$run_dir" create alpha
uv run --locked branchlake.py "$run_dir" create bravo
uv run --locked branchlake.py "$run_dir" list
uv run --locked aggregate_branches.py "$run_dir" alpha bravo
uv run --locked branchlake.py "$run_dir" reset bravo
uv run --locked branchlake.py "$run_dir" delete bravo
```

For five branches, create `charlie`, `delta`, and `echo`, then pass all five names to `aggregate_branches.py`. It checks the combined aggregate against the same queries issued sequentially. Its one-pass timing is a smoke measurement. The integration test exercises creation from the seed, independent edits, reset, deletion and equality of aggregation results at two and five branches.

```bash
uv run --locked python -m unittest -v test_branches
```

### DuckDB scaling benchmark

This experiment measures query latency and process memory after the PostgreSQL branches are running.

```bash
uv run --locked --group benchmark bench_duckdb.py --pairs 10 --rows 25000
```

The harness adds disposable full-copy-backed PostgreSQL branches until it reaches 2, 5, 10, and 20 endpoints. At each size it compares three methods over the same data:

- DuckDB `UNION ALL` combines the per-branch grouped results and merges totals in SQL.
- Sequential DuckDB issues one grouped query per attachment and merges the results in Python.
- Native PostgreSQL fan-out runs `GROUP BY` directly on each branch through Psycopg, with up to four concurrent queries, and merges the results in Python.

DuckDB uses up to four threads for both methods. Each round rotates the method order and verifies that all methods return identical groups, counts, and sums. Each size gets a warmup per method and runs with host caches enabled. The timer includes execution, fetching, and merging. DuckDB attachment and native PostgreSQL connection setup happen before the timer, though DuckDB can still do metadata and connection work while the query runs.

At 25,000 rows per branch, DuckDB 2.0.1's `EXPLAIN ANALYZE` shows 64 rows from each remote scan. The captured PostgreSQL `COPY` statements contain `GROUP BY` for both DuckDB query shapes. PostgreSQL does the per-branch aggregation and DuckDB performs the final merge for `UNION ALL`.

The CSV records query latency, fresh client-process peak RSS including setup, and the sum of branch PostgreSQL process RSS after fetching rows, with client connections still open. The server figure counts shared pages in each process that maps them and is a post-query sample. Run outputs include the CSV, context, median/min/max summary, and query plans under `.runtime/duckdb-scale-*`. The benchmark stops and removes its disposable fixture.

The three-method run used ten rounds per branch count on Ubuntu with PostgreSQL 18.7. Every round returned matching results. Median latency and min–max are in milliseconds:

| Branches | DuckDB `UNION ALL` | Sequential DuckDB | Native PostgreSQL fan-out |
| ---: | ---: | ---: | ---: |
| 2 | 30.9 (24.4–42.8) | 29.2 (24.8–38.7) | 4.6 (4.0–5.0) |
| 5 | 75.9 (58.0–111.3) | 90.0 (75.6–105.7) | 7.5 (6.0–8.3) |
| 10 | 131.9 (116.8–188.8) | 164.6 (122.0–196.1) | 15.5 (10.9–19.9) |
| 20 | 273.3 (234.1–335.3) | 347.6 (301.6–387.7) | 26.4 (22.3–38.4) |

Native fan-out had the lowest median latency at every branch count. At 20 branches, median client peak RSS was 110.8 MiB for DuckDB `UNION ALL`, 105.5 MiB for sequential DuckDB, and 39.1 MiB for native fan-out. The fixture measures one local grouped query over synthetic data. [Three-method results and plans](benchmarks/duckdb-25000-fanout/) · [Earlier two-method run](benchmarks/duckdb-25000/)

### Automated checks

[GitHub Actions](.github/workflows/ci.yml) runs Ruff, checks the Bash syntax and exercises the branch lifecycle with a full-copy fixture on Ubuntu and PostgreSQL 18. Locally, with PostgreSQL 18 installed, run:

```bash
uvx --from ruff==0.14.14 ruff check .
bash -n demo.sh
uv run --locked --group benchmark python -m unittest discover -v
```

To run the lifecycle assertions against a mounted ZFS seed, set `BRANCHLAKE_TEST_RUN` to that run directory. The test uses a unique prefix and removes its own branches. It preserves the supplied run and any existing branches.

```bash
BRANCHLAKE_TEST_RUN="$run_dir" uv run --locked python -m unittest -v test_branches
```

## Compare two writable branches and reset B

In your Ubuntu terminal, pass the exact ZFS run path printed by `demo.sh`. `prepare-branch-b` verifies the run's mounted replica and seed snapshot, then uses `sudo` to create B and its reset clone. You can rerun it to finish a partial setup.

```bash
run_dir="$PWD/.runs/run.yVD64wCM"  # Replace with the directory for your run.
./demo.sh prepare-branch-b "$run_dir"
./demo.sh start-branch-b "$run_dir"
```

Connect to branch B through the same private socket directory on port `5543` and change inventory item 1 to `85` in PostgreSQL. A listens on port `5542`. If you use the workspace-local PostgreSQL install, run:

```bash
pg_root="$PWD/.runtime/ubuntu/usr"
LD_LIBRARY_PATH="$pg_root/lib/x86_64-linux-gnu" "$pg_root/lib/postgresql/18/bin/psql" \
    -h "$run_dir/socket" -p 5543 -d postgres -v ON_ERROR_STOP=1 \
    -c 'UPDATE public.inventory SET quantity = 85 WHERE id = 1;'
```

DuckDB attaches both live branches read-only. The first comparison should show A at `120` and B at `85`. The reset switches B's port to the fresh clone from `replica@seed`. The second comparison should show A at `120` and B at `100`. B's original dataset stays offline with its prior data.

```bash
uv run --locked compare_branches.py "$run_dir"
./demo.sh reset-branch-b "$run_dir"
uv run --locked compare_branches.py "$run_dir"
```

## Benchmark ZFS cloning and a full copy

Run the benchmark as your normal Ubuntu user. It prompts for `sudo` before timing so it can create fresh trial datasets in the existing demo pool.

```bash
uv run --locked benchmark.py .runs/run.yVD64wCM --pairs 5
```

Each pair starts both trials from the same `replica@seed` snapshot. The clone uses `zfs clone`; the full copy creates an independent ZFS dataset and copies the snapshot's PostgreSQL data directory with reflinks disabled. The trials use the same ZFS settings and alternate which method goes first. The timer starts before storage provisioning and ends after PostgreSQL returns from a committed update on the promoted branch. The CSV also records provisioning time on its own.

For disk space, `allocated_bytes` reports ZFS `usedbydataset` after the first write and a pool sync. It measures what the branch adds to the pool. `referenced_bytes` also includes the blocks a clone shares with the seed. The script saves results and PostgreSQL logs in a fresh `bench-*` directory within the run, stops each trial database, and retains the trial datasets. These are measurements of the small demo snapshot on the file-backed pool with normal system caching.

### Larger snapshot and batch growth

```bash
./demo.sh benchmark-large
```

This creates a separate file-backed pool, seeds 140,000 synthetic records, verifies the replica, and takes its seed snapshot. It stops the larger run's primary and replica before benchmarking. Any running demo keeps its own private sockets and pool.

Each of five pairs now measures allocation after the first committed write and again after updating the same 20,000 payloads and revision fields in one transaction. `batch_growth_bytes` is the post-batch allocation minus the first-write allocation for that trial. `post_batch_allocated_bytes` is the total allocation after the batch.

### 1 GiB seed and ten paired trials

Choose a writable storage directory on a filesystem with at least 29 GiB free. This example uses the Ubuntu root filesystem when `/var/tmp` has that capacity. A separate 28 GiB sparse file-backed ZFS pool holds the seed and trials. The run checks for at least 25 GiB of usable pool space after seeding and checks the backing filesystem independently. The generated seed uses 920,000 rows. Use the measured logical snapshot size in `context.json` for reporting.

```bash
bench_root="/var/tmp/branchlake-bench-$UID"
sudo install -d -m 0700 -o "$(id -u)" -g "$(id -g)" "$bench_root"
./demo.sh benchmark-1g "$bench_root"
```

After a seed setup failure, `./demo.sh resume-large "$run_dir"` reuses that run. Completed and partial observations remain in their own `bench-*` directories. Benchmark v2 records host and PostgreSQL settings, refreshes the `sudo` session, checks pool and backing disk headroom, and writes medians and ranges to `summary.json`. The frozen v1 source is at `benchmark-v1` and `branchlake-defense-v1`.

For a 10 GiB logical seed and ten retained pairs, the conservative preflight formula requires roughly 220 GiB usable in the pool after seeding. Budget a roughly 240 GiB pool and 260 GiB or more of backing filesystem capacity for the seed, WAL and headroom. Recalculate from the measured logical seed size before running.

### Measured 1 GiB-class baseline

Ten pairs used a 1.047 GiB logical replica snapshot on one Ubuntu host, with ZFS backed by a sparse file on ext4. Times include branch provisioning, PostgreSQL startup and promotion, and the first committed inventory update. Each branch then received the same separate 20,000-row batch.

| Measurement | ZFS clone | Full copy |
| --- | ---: | ---: |
| First committed write, median | 237.8 ms | 1,730.2 ms |
| First committed write, range | 164.4–432.2 ms | 1,457.6–4,962.6 ms |
| Space added by the batch, median | 44.91 MiB | 44.82 MiB |
| Total branch allocation after the batch, median | 45.02 MiB | 943.81 MiB |

These are descriptive measurements for this host and configuration. The CSV, environment manifest and summary are retained under the corresponding local `bench-*` run directory.

## Try the PostgreSQL 18 file clone on XFS

Run this separately from the ZFS timing experiment. It formats a fresh regular file as reflink-enabled XFS, mounts it over a loop device, and starts a private PostgreSQL 18 instance on it. It compares `CREATE DATABASE ... STRATEGY FILE_COPY` with `file_copy_method` set to `copy` and `clone`. `filefrag` checks whether the relation extents are shared and a write to the clone checks isolation. The test unmounts the scratch filesystem when done and saves both extent reports and its JSON results.

```bash
sudo apt install xfsprogs e2fsprogs
uv run --locked xfs_clone.py "$bench_root" --pairs 10
```

The paired benchmark uses one 150,000-row template and alternates which copy method goes first. It records elapsed time to `CREATE DATABASE` returning and to the first committed update. The template stays fixed. Each trial verifies its row count, unchanged source data, and extent sharing on a separate relation, then drops its scratch database. PostgreSQL and host caches run normally. The harness saves raw observations, the run context, medians, ranges, and the `filefrag` evidence before unmounting the scratch volume.

### Observed XFS results

Ten pairs used a 30.84 MiB template on PostgreSQL 18.7 and the same file-backed XFS filesystem. All ten clone trials showed shared extents. The ten copy trials showed independent extents. Every committed trial write left the seed row intact.

| Measurement | COPY, median (range) | CLONE, median (range) |
| --- | ---: | ---: |
| Database creation | 80.0 ms (72.2–97.7) | 71.7 ms (66.5–76.6) |
| First committed write | 94.5 ms (84.6–113.2) | 88.4 ms (79.4–93.1) |

`CLONE` had lower creation time in 10 of 10 pairs and lower first-write time in 9 of 10. These measurements describe PostgreSQL database creation within one running instance. The ZFS benchmark starts a separate PostgreSQL instance from each branch. [XFS CSV, summary and environment](benchmarks/xfs-150000/)

## Verify and stop a run

The script prints the exact `status` and `stop` commands for its run directory. `status` checks the three live instances; expect the primary and replica to show quantity `100` and the branch to show `120`. A row inserted on the primary after the checkpoint should reach the replica and be absent from the promoted branch.

Use the printed `stop` command for a clean PostgreSQL shutdown. For a ZFS run you can then detach that run's pool while preserving its backing file. Set `run_dir` to the exact path printed by the demo.

```bash
sudo zpool export "$(cat "$run_dir/pool-name")"
```

Keep the backing file while the pool is imported. The script preserves logs and files on exit so a failed run can be inspected.
