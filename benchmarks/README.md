# ZFS clone versus full copy

Each paired trial used the same replica seed for the ZFS clone and the full file copy. Time to first committed write includes provisioning, PostgreSQL startup, promotion and the committed update. Space is charged to the trial dataset after a pool sync.

| Logical seed | Trials per method | Batch updates per trial | First-write median, clone / copy | Evidence |
| --- | ---: | ---: | ---: | --- |
| 25.1 MiB | 5 | — | 169.8 / 244.7 ms | [CSV](zfs-25-mib/results.csv), [context](zfs-25-mib/context.json), [summary](zfs-25-mib/summary.json) |
| 184.8 MiB | 5 | 20,000 | 158.3 / 475.0 ms | [CSV](zfs-185-mib/results.csv), [context](zfs-185-mib/context.json), [summary](zfs-185-mib/summary.json) |
| 1.047 GiB | 10 | 20,000 | 237.8 / 1,730.2 ms | [CSV](zfs-1-gib/results.csv), [context](zfs-1-gib/context.json), [summary](zfs-1-gib/summary.json) |

The CSVs preserve all 40 trial records and their pairing order. Summaries report median, minimum and maximum for each method. The two smaller summaries were calculated from the archived CSVs. The original 1 GiB summary was checked against its CSV. Context paths use repository-relative or placeholder locations for the original host paths.

The smaller runs used kernel `7.0.0-48-generic`. The 1 GiB run used `7.0.0-56-generic` and a larger backing pool. Treat the three runs as local baselines. Their environment differs across sizes.

## 1 GiB trial timings

![First committed write for all 20 trials, with the full-copy timings split by stage](zfs-1-gib/trial-timings.png)

The full-copy times ranged from 1.458 to 4.963 seconds. Provisioning, which includes dataset creation and file copy, ranged from 0.977 to 3.152 seconds. Time from the end of provisioning to the first committed write ranged from 0.208 to 3.036 seconds. The runner measures its explicit pool sync and 20,000-row batch after the timed commit.

| Slowest copy pairs | First committed write | Provisioning | After provisioning | PostgreSQL log start to writable |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 4.963 s | 1.927 s | 3.036 s | 74 ms |
| 5 | 4.775 s | 3.152 s | 1.623 s | 77 ms |
| 1 | 4.567 s | 1.965 s | 2.602 s | 58 ms |

Pair 5 spent most of its time provisioning. Pairs 1 and 2 spent most of their time after provisioning. The [PostgreSQL log intervals](zfs-1-gib/postgres-startup.csv) run from the first `starting PostgreSQL` message to the read-only readiness, promotion request and writable readiness messages in each original trial log. Writable readiness took 58–86 ms across all ten full copies. Those log intervals cover only the part of the post-provisioning stage inside PostgreSQL startup and promotion. The trial CSV groups the mount check, process launch, readiness polling and committed update into one stage. It has no per-trial device, writeback or cache counters, so the cause of the slow copies remains undetermined. A follow-up run can time those operations separately and correlate them with device latency and dirty-page counters.

Regenerate the plot from the archived CSV with `uv run --script benchmarks/plot_zfs_trials.py` from the repository root.
