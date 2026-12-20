# BranchLake demo checkpoint

The active run is `.runs/run.yVD64wCM`. Its ZFS pool is `branchlake_yVD64wCM`, backed by `pool.img` inside that run directory. The pool was `ONLINE` when the two-branch comparison and reset were verified.

| Instance | Private socket port | State at the checkpoint | Inventory item 1 |
|---|---:|---|---:|
| Primary | 5540 | Running | 100 |
| Original replica | 5541 | Running and streaming WAL from the primary | 100 |
| Branch A | 5542 | Running and writable | 120 |
| Branch B | 5543 | Running and promoted on dataset `branch-b-reset` | 100 |
| Original branch B | — | Offline and preserved on dataset `branch-b` | 85 |

The datasets `branch`, `branch-b`, and `branch-b-reset` are all clones of `branchlake_yVD64wCM/replica@seed`. The item inserted on the primary after the snapshot is visible on the running replica and absent from both live branches.

## Verified DuckDB comparison

| Inventory item 1 | Branch A | Branch B |
|---|---:|---:|
| Before B reset | 120 | 85 |
| After B reset | 120 | 100 |

The reset switched B's private socket to the fresh seed clone and preserved the original B dataset offline. PostgreSQL confirmed that branch A still held `120` and the original replica continued streaming. DuckDB 2.0.1 read both branches from the locked uv environment.

## Check the running demo

```bash
cd /home/digant/Projects/branchlake-demo
./demo.sh status .runs/run.yVD64wCM
uv run --locked compare_branches.py .runs/run.yVD64wCM
```

The primary, replica, and both live branches were left running. If Ubuntu has rebooted or the processes have stopped, recover the existing run before continuing. This demo uses manually started PostgreSQL instances and a file-backed ZFS pool with no boot-time import configured.
