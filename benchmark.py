import argparse
import csv
import json
import os
from pathlib import Path
import platform
import pwd
import shlex
from statistics import median
import subprocess
from tempfile import TemporaryDirectory, mkdtemp
from time import perf_counter_ns, sleep


PROJECT = Path(__file__).resolve().parent
PORT = 5550
PROPERTIES = "compression,recordsize,dedup,copies,sync"
FIELDS = ("pair", "method", "dataset", "provision_ms", "first_write_ms", "allocated_bytes", "referenced_bytes")
BATCH_FIELDS = ("batch_rows", "post_batch_allocated_bytes", "batch_growth_bytes")


def command(*args):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True).stdout.strip()


def zfs_properties(dataset, names):
    lines = command("zfs", "get", "-Hp", "-o", "property,value", names, dataset)
    return dict(line.split("\t", 1) for line in lines.splitlines())


def postgres_bin():
    runtime = PROJECT / ".runtime" / "ubuntu" / "usr"
    bundled = runtime / "lib" / "postgresql" / "18" / "bin"
    if (bundled / "postgres").is_file():
        lib_dirs = [str(runtime / "lib" / "x86_64-linux-gnu")]
        if os.environ.get("LD_LIBRARY_PATH"):
            lib_dirs.append(os.environ["LD_LIBRARY_PATH"])
        os.environ["LD_LIBRARY_PATH"] = ":".join(lib_dirs)
        return bundled
    return Path("/usr/lib/postgresql/18/bin")


def wait_for_postgres(psql, expected_recovery):
    deadline = perf_counter_ns() + 30_000_000_000
    while perf_counter_ns() < deadline:
        result = subprocess.run(
            [*psql, "-c", "SELECT pg_is_in_recovery()"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip() == expected_recovery:
            return
        sleep(0.01)
    raise RuntimeError(f"PostgreSQL did not reach recovery state {expected_recovery!r} within 30 seconds")


def psql_args(pg_bin, socket):
    username = pwd.getpwuid(os.getuid()).pw_name
    return [pg_bin / "psql", "-X", "-Atq", "-v", "ON_ERROR_STOP=1", "-h", socket,
            "-p", str(PORT), "-U", username, "-d", "postgres"]


def first_write(pg_bin, data, socket, log):
    if not (data / "standby.signal").is_file():
        raise RuntimeError(f"Expected an unpromoted replica copy at {data}")
    if any((data / "pg_replslot").iterdir()):
        raise RuntimeError(f"Refusing to start {data} with copied replication-slot state")
    # The demo's saved auto.conf contains upstream streaming configuration.
    (data / "postgresql.auto.conf").write_text("")
    options = f"-p {PORT} -k {shlex.quote(str(socket))} -c listen_addresses='' "
    options += "-c unix_socket_permissions=0700 -c fsync=on -c synchronous_commit=on"
    options += " -c archive_mode=off -c archive_command= -c archive_library= -c restore_command="
    options += " -c archive_cleanup_command= -c recovery_end_command= -c primary_conninfo= -c primary_slot_name="
    options += " -c sync_replication_slots=off -c synchronized_standby_slots="
    command(pg_bin / "pg_ctl", "-D", data, "-l", log, "-W", "start", "-o", options)
    psql = psql_args(pg_bin, socket)
    wait_for_postgres(psql, "t")
    command(pg_bin / "pg_ctl", "-D", data, "-W", "promote")
    wait_for_postgres(psql, "f")
    quantity = command(*psql, "-c", "UPDATE public.inventory SET quantity = quantity + 1 WHERE id = 1 RETURNING quantity")
    end = perf_counter_ns()
    if quantity != "101":
        raise RuntimeError(f"Expected the first committed write to return 101, got {quantity!r}")
    return end


def write_batch(pg_bin, socket, rows):
    result = command(*psql_args(pg_bin, socket), "-c", f"""
        WITH updated AS (
            UPDATE public.bench_records
            SET revision = revision + 1, payload = reverse(payload)
            WHERE id BETWEEN 1 AND {rows}
            RETURNING revision
        )
        SELECT count(*), min(revision), max(revision) FROM updated
    """)
    if result != f"{rows}|1|1":
        raise RuntimeError(f"Expected {rows} seed rows at revision 1 after the write batch, got {result!r}")


def stop_trial(pg_bin, data):
    status = subprocess.run([pg_bin / "pg_ctl", "-D", data, "status"], capture_output=True)
    if status.returncode == 0:
        command(pg_bin / "pg_ctl", "-D", data, "-m", "fast", "-t", "30", "-w", "stop")


def trial(method, pair, bench_dir, pool, scratch, snapshot, source, properties, pg_bin, socket, batch_rows):
    name = f"{method}-{pair:02d}"
    dataset = f"{scratch}/{name}"
    mountpoint = bench_dir / name
    data = mountpoint / "pgdata"
    options = ["-o", f"mountpoint={mountpoint}"]
    for key, value in properties.items():
        options.extend(("-o", f"{key}={value}"))

    start = perf_counter_ns()
    if method == "clone":
        command("sudo", "-n", "zfs", "clone", *options, snapshot, dataset)
    else:
        command("sudo", "-n", "zfs", "create", *options, dataset)
        command("sudo", "-n", "cp", "-a", "--reflink=never", "--", source, data)
    provisioned = perf_counter_ns()

    if command("findmnt", "--first-only", "-n", "-o", "SOURCE", "-T", data) != dataset:
        raise RuntimeError(f"Expected the newly created dataset {dataset} at {data}")
    try:
        written = first_write(pg_bin, data, socket, bench_dir / f"{name}.log")
        # Flush pending space accounting outside the elapsed-time measurement.
        command("sudo", "-n", "zpool", "sync", pool)
        space = zfs_properties(dataset, "origin,usedbydataset,referenced")
        if space["origin"] != (snapshot if method == "clone" else "-"):
            raise RuntimeError(f"Unexpected ZFS origin for {dataset}: {space['origin']}")
        result = {
            "pair": pair,
            "method": method,
            "dataset": dataset,
            "provision_ms": round((provisioned - start) / 1_000_000, 3),
            "first_write_ms": round((written - start) / 1_000_000, 3),
            "allocated_bytes": int(space["usedbydataset"]),
            "referenced_bytes": int(space["referenced"]),
        }
        if batch_rows:
            write_batch(pg_bin, socket, batch_rows)
            command("sudo", "-n", "zpool", "sync", pool)
            after = int(zfs_properties(dataset, "usedbydataset")["usedbydataset"])
            result.update(batch_rows=batch_rows, post_batch_allocated_bytes=after,
                          batch_growth_bytes=after - result["allocated_bytes"])
        return result
    finally:
        stop_trial(pg_bin, data)


def main():
    parser = argparse.ArgumentParser(description="Benchmark clone and full copy from a BranchLake replica snapshot.")
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("--pairs", type=int, default=5)
    parser.add_argument("--batch-rows", type=int, default=0, help="Update this many synthetic bench_records rows after the first write")
    args = parser.parse_args()
    run = args.run_directory.resolve(strict=True)
    if os.geteuid() == 0:
        parser.error("Run as the demo owner. The script uses sudo only for storage setup and sync.")
    if run.parent != PROJECT / ".runs" or not run.name.startswith("run."):
        parser.error("Pass a saved run directory under this project's .runs directory.")
    pool = (run / "pool-name").read_text().strip()
    if (run / "mode").read_text().strip() != "zfs" or pool != f"branchlake_{run.suffix[1:]}":
        parser.error("The saved pool name must match the ZFS run.")
    if args.pairs < 1:
        parser.error("Use at least one pair.")
    if args.batch_rows < 0:
        parser.error("Batch rows must be nonnegative.")

    replica = f"{pool}/replica"
    snapshot = f"{replica}@seed"
    source = run / "replica" / ".zfs" / "snapshot" / "seed" / "pgdata"
    if command("findmnt", "--first-only", "-n", "-o", "SOURCE", "-T", run / "replica" / "pgdata") != replica:
        parser.error("The saved replica dataset is not mounted at this run's replica path.")
    if not (source / "standby.signal").is_file():
        parser.error("The read-only seed snapshot is unavailable or is not a replica.")
    properties = zfs_properties(replica, PROPERTIES)
    seed = zfs_properties(snapshot, "logicalreferenced,referenced")
    available = int(zfs_properties(pool, "available")["available"])
    if (args.pairs + 1) * int(seed["logicalreferenced"]) * 2 > available:
        parser.error("The pool lacks headroom for the retained trials. Use fewer pairs.")
    pg_bin = postgres_bin()
    version = command(pg_bin / "postgres", "--version")
    if not version.startswith("postgres (PostgreSQL) 18."):
        parser.error("The benchmark needs PostgreSQL 18.")

    subprocess.run(["sudo", "-v"], check=True)
    bench_dir = Path(mkdtemp(prefix="bench-", dir=run))
    scratch = f"{pool}/{bench_dir.name}"
    command("sudo", "-n", "zfs", "create", "-o", "mountpoint=none", scratch)
    context = {"snapshot": snapshot, "source": str(source), "pool": pool, "postgres": version,
               "kernel": platform.release(), "pairs": args.pairs, "batch_rows": args.batch_rows,
               "seed_bytes": seed, "zfs_properties": properties}
    (bench_dir / "context.json").write_text(json.dumps(context, indent=2) + "\n")
    print(f"Benchmark outputs: {bench_dir}", flush=True)
    results = []
    with TemporaryDirectory(prefix="branchlake-bench-", dir="/tmp") as socket_dir:
        with (bench_dir / "results.csv").open("w", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=FIELDS + BATCH_FIELDS if args.batch_rows else FIELDS)
            writer.writeheader()
            for pair in range(1, args.pairs + 1):
                order = ("clone", "copy") if pair % 2 else ("copy", "clone")
                for method in order:
                    row = trial(method, pair, bench_dir, pool, scratch, snapshot, source, properties,
                                pg_bin, Path(socket_dir), args.batch_rows)
                    writer.writerow(row)
                    file.flush()
                    results.append(row)
                    print(f"Pair {pair} {method}: {row['first_write_ms']:.1f} ms to write; "
                          f"{row['allocated_bytes']:,} bytes allocated", flush=True)
                    if args.batch_rows:
                        print(f"  After {args.batch_rows:,} updates: {row['post_batch_allocated_bytes']:,} bytes "
                              f"({row['batch_growth_bytes']:+,} bytes from the batch)", flush=True)

    for method in ("clone", "copy"):
        rows = [row for row in results if row["method"] == method]
        timing = [row["first_write_ms"] for row in rows]
        space = median(row["allocated_bytes"] for row in rows)
        provision = median(row["provision_ms"] for row in rows)
        print(f"{method}: {provision:.1f} ms median provisioning, {median(timing):.1f} ms median to write "
              f"(range {min(timing):.1f}–{max(timing):.1f} ms), {space:,.0f} bytes median allocated")
        if args.batch_rows:
            final_space = median(row["post_batch_allocated_bytes"] for row in rows)
            growth = median(row["batch_growth_bytes"] for row in rows)
            print(f"  After batch: {final_space:,.0f} bytes median allocated, {growth:+,.0f} bytes median growth")


if __name__ == "__main__":
    main()
