# BranchLake release v1

The demo starts PostgreSQL 18 primary and standby instances, checkpoints the standby, promotes a separate instance, and verifies that the two histories diverge. It uses a synthetic inventory table and private Unix sockets. Every run gets a fresh directory under `.runs/`, with its own data, socket, and logs.

This is the maintenance branch for the original demo and benchmark harness. The immutable [benchmark-v1 tag](https://github.com/suwaldigant21/branchlake-demo/tree/benchmark-v1) identifies the source checkpoint at `8512351`. Go to the [reviewer guide on main](https://github.com/suwaldigant21/branchlake-demo#reviewer-guide) for the subsequent CLI and experiments.

## Setup

```bash
git clone --branch release/v1 https://github.com/suwaldigant21/branchlake-demo.git
cd branchlake-demo
sudo apt install postgresql-18 postgresql-client-18 zfsutils-linux
uv sync --locked
```

The locked Python environment requires Python 3.14. Use a regular Ubuntu terminal for ZFS operations that require `sudo`.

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

## Verify and stop a run

The script prints the exact `status` and `stop` commands for its run directory. `status` checks the three live instances; expect the primary and replica to show quantity `100` and the branch to show `120`. A row inserted on the primary after the checkpoint should reach the replica and be absent from the promoted branch.

Use the printed `stop` command for a clean PostgreSQL shutdown. For a ZFS run you can then detach that run's pool while preserving its backing file. Set `run_dir` to the exact path printed by the demo.

```bash
sudo zpool export "$(cat "$run_dir/pool-name")"
```

Keep the backing file while the pool is imported. The script preserves logs and files on exit so a failed run can be inspected.
