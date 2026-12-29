# ZFS clone versus full copy

Each paired trial used the same replica seed for the ZFS clone and the full file copy. Time to first committed write includes provisioning, PostgreSQL startup, promotion and the committed update. Space is charged to the trial dataset after a pool sync.

| Logical seed | Trials per method | Batch updates per trial | First-write median, clone / copy | Evidence |
| --- | ---: | ---: | ---: | --- |
| 25.1 MiB | 5 | — | 169.8 / 244.7 ms | [CSV](zfs-25-mib/results.csv), [context](zfs-25-mib/context.json), [summary](zfs-25-mib/summary.json) |
| 184.8 MiB | 5 | 20,000 | 158.3 / 475.0 ms | [CSV](zfs-185-mib/results.csv), [context](zfs-185-mib/context.json), [summary](zfs-185-mib/summary.json) |
| 1.047 GiB | 10 | 20,000 | 237.8 / 1,730.2 ms | [CSV](zfs-1-gib/results.csv), [context](zfs-1-gib/context.json), [summary](zfs-1-gib/summary.json) |

The CSVs preserve all 40 trial records and their pairing order. Summaries report median, minimum and maximum for each method. The two smaller summaries were calculated from the archived CSVs. The original 1 GiB summary was checked against its CSV. Context paths use repository-relative or placeholder locations for the original host paths.

The smaller runs used kernel `7.0.0-48-generic`. The 1 GiB run used `7.0.0-56-generic` and a larger backing pool. Treat the three runs as local baselines. Their environment differs across sizes.
