import argparse
import csv
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
from statistics import median
from tempfile import TemporaryDirectory, mkdtemp
from time import perf_counter_ns

from benchmark import GIB, PROJECT, command, keep_sudo_alive, postgres_bin, psql_args, stop_trial


ROWS = 150_000
FIELDS = ("pair", "method", "create_ms", "first_write_ms", "shared_extents")


def copy_trial(sql, data, run, method, pair):
    name = f"trial_{pair:02d}_{method}"
    started = perf_counter_ns()
    command("env", f"PGOPTIONS=-c file_copy_method={method}", *sql, "-c",
            f"CREATE DATABASE {name} TEMPLATE seed STRATEGY FILE_COPY")
    created = perf_counter_ns()
    try:
        saved = command(*sql, "-d", name, "-c",
                        "UPDATE sample SET payload='trial edit' WHERE id=1 AND payload=md5(id::text) RETURNING id")
        written = perf_counter_ns()
        if saved != "1":
            raise RuntimeError(f"The first write did not update the expected seed row in {name}")
        # Check a separate relation so the measured write cannot change its extents.
        relation = command(*sql, "-d", name, "-c", "SELECT pg_relation_filepath('extent_probe')")
        layout = command("filefrag", "-v", data / relation)
        (run / f"{name}-extents.txt").write_text(layout + "\n")
        shared = bool(re.search(r"\bshared\b", layout))
        if shared != (method == "clone"):
            raise RuntimeError(f"Unexpected extent sharing for {name}")
        if command(*sql, "-d", name, "-c", "SELECT count(*) FROM sample") != str(ROWS):
            raise RuntimeError(f"Unexpected row count in {name}")
        if command(*sql, "-d", "seed", "-c", "SELECT payload=md5(id::text) FROM sample WHERE id=1") != "t":
            raise RuntimeError("The source database row changed")
        return {"pair": pair, "method": method, "create_ms": round((created - started) / 1e6, 3),
                "first_write_ms": round((written - started) / 1e6, 3), "shared_extents": shared}
    finally:
        command(*sql, "-c", f"DROP DATABASE {name}")


def run_pairs(sql, data, run, pairs, version, mount):
    command(*sql, "-c", "CREATE DATABASE seed")
    command(*sql, "-d", "seed", "-c", f"""
        CREATE TABLE sample AS SELECT i AS id, md5(i::text) AS payload FROM generate_series(1,{ROWS}) AS r(i);
        CREATE UNIQUE INDEX sample_id_idx ON sample (id);
        CREATE TABLE extent_probe AS SELECT * FROM sample;
    """)
    command(*sql, "-c", "CHECKPOINT")
    context = {"pairs": pairs, "seed_rows": ROWS, "postgres": version, "kernel": os.uname().release,
               "mount": command("findmnt", "-n", "-o", "FSTYPE,OPTIONS", "-T", mount),
               "seed_bytes": int(command(*sql, "-c", "SELECT pg_database_size('seed')")),
               "file_copy_strategy": "FILE_COPY", "cache_policy": "ordinary host caching, alternating method order"}
    (run / "context.json").write_text(json.dumps(context, indent=2) + "\n")
    results = []
    with (run / "results.csv").open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=FIELDS)
        writer.writeheader()
        for pair in range(1, pairs + 1):
            methods = ("copy", "clone") if pair % 2 else ("clone", "copy")
            for method in methods:
                row = copy_trial(sql, data, run, method, pair)
                results.append(row)
                writer.writerow(row)
                file.flush()
                print(f"Pair {pair:02d} {method}: create {row['create_ms']:.1f} ms, first write {row['first_write_ms']:.1f} ms", flush=True)
    summary = {}
    for method in ("copy", "clone"):
        summary[method] = {}
        for key in ("create_ms", "first_write_ms"):
            values = [row[key] for row in results if row["method"] == method]
            summary[method][key] = {"min": min(values), "median": median(values), "max": max(values)}
    (run / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


def main():
    parser = argparse.ArgumentParser(description="Try PostgreSQL 18 FILE_COPY with CLONE on a fresh file-backed XFS volume.")
    parser.add_argument("backing_directory", type=Path)
    parser.add_argument("--pairs", type=int, default=1)
    args = parser.parse_args()
    root = args.backing_directory.resolve(strict=True)
    if os.geteuid() == 0 or not root.is_dir() or shutil.disk_usage(root).free < 2 * GIB:
        parser.error("Use a normal account and a writable directory with at least 2 GiB free")
    if not shutil.which("mkfs.xfs") or not shutil.which("filefrag"):
        parser.error("Install xfsprogs and e2fsprogs first")
    if args.pairs < 1:
        parser.error("Run at least one pair")
    pg_bin = postgres_bin()
    version = command(pg_bin / "postgres", "--version")
    if not version.startswith("postgres (PostgreSQL) 18."):
        parser.error("PostgreSQL 18 is required")

    runtime = PROJECT / ".runtime"
    runtime.mkdir(exist_ok=True)
    with (runtime / "paired-benchmark.lock").open("a") as lock, keep_sudo_alive():
        print("Waiting for the local benchmark slot.", flush=True)
        fcntl.flock(lock, fcntl.LOCK_EX)
        run_on_volume(root, pg_bin, args.pairs, version)


def run_on_volume(root, pg_bin, pairs, version):
    run = Path(mkdtemp(prefix="branchlake-xfs-", dir=root))
    image = run / "xfs.img"
    mount = run / "volume"
    mount.mkdir()
    with image.open("xb") as backing:
        backing.truncate(GIB)
    command("mkfs.xfs", "-m", "reflink=1", image)
    command("sudo", "-n", "mount", "-o", "loop", image, mount)
    data = mount / "pgdata"
    try:
        command("sudo", "-n", "chown", f"{os.getuid()}:{os.getgid()}", mount)
        if command("findmnt", "-n", "-o", "FSTYPE", "-T", mount) != "xfs":
            raise RuntimeError("The scratch volume is not XFS")
        command(pg_bin / "initdb", "-D", data, "--locale=C", "--auth-local=peer")
        with TemporaryDirectory(prefix="branchlake-xfs-") as temp:
            socket = Path(temp)
            options = f"-p 5552 -k {shlex.quote(temp)} -c listen_addresses='' -c archive_mode=off -c fsync=on -c synchronous_commit=on"
            command(pg_bin / "pg_ctl", "-D", data, "-l", run / "postgres.log", "-w", "start", "-o", options)
            sql = psql_args(pg_bin, socket, 5552)
            try:
                print(f"Results directory: {run}", flush=True)
                run_pairs(sql, data, run, pairs, version, mount)
            finally:
                stop_trial(pg_bin, data)
    finally:
        stop_trial(pg_bin, data)
        command("sudo", "-n", "umount", mount)


if __name__ == "__main__":
    main()
