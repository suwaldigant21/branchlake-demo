import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import csv
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import shutil
from statistics import median
import subprocess
import sys
from tempfile import mkdtemp
from time import perf_counter_ns

from benchmark import PROJECT, command, postgres_bin, psql_args


EXTENSIONS = PROJECT / ".runtime" / "duckdb-extensions"
COUNTS = (2, 5, 10, 20)
WORKERS = 4
METHODS = ("union", "sequential", "postgres_fanout")
FIELDS = ("branches", "pair", "method", "query_ms", "client_peak_rss_bytes", "postgres_post_query_rss_bytes")
GROUP_QUERY = "SELECT bucket, count(*) AS n, sum(qty) AS total FROM {table} GROUP BY bucket"
POSTGRES_QUERY = GROUP_QUERY.format(table="public.agg_seed")


def merge_groups(groups):
    totals = {}
    for rows in groups:
        for bucket, count, quantity in rows:
            previous_count, previous_quantity = totals.get(bucket, (0, 0))
            totals[bucket] = previous_count + count, previous_quantity + quantity
    return [(bucket, *totals[bucket]) for bucket in sorted(totals)]


def trial_result(start, totals, postmasters):
    elapsed = (perf_counter_ns() - start) / 1e6
    return {"query_ms": round(elapsed, 3), "client_peak_rss_bytes": process_memory("self", "VmHWM"),
            "postgres_post_query_rss_bytes": postgres_rss(postmasters), "totals": totals}


def read_duckdb(socket, ports, method, postmasters):
    import duckdb

    from compare_branches import attach_branch

    with duckdb.connect(config={"extension_directory": str(EXTENSIONS), "threads": WORKERS}) as db:
        db.execute("LOAD postgres")
        queries = []
        for index, port in enumerate(ports):
            alias = f"source_{index}"
            attach_branch(db, socket, alias, port)
            queries.append(GROUP_QUERY.format(table=f"{alias}.public.agg_seed"))
        union = "SELECT bucket, sum(n), sum(total) FROM (" + " UNION ALL ".join(queries) + ") GROUP BY bucket ORDER BY bucket"
        if method == "explain":
            db.execute("SET pg_debug_show_queries = true")
            for name, sql in (("UNION ALL", union), ("Sequential, one branch", queries[0])):
                print(f"\nDuckDB EXPLAIN ANALYZE: {name}\n{sql}", flush=True)
                for _, plan in db.execute(f"EXPLAIN ANALYZE {sql}").fetchall():
                    print(plan, flush=True)
            return
        start = perf_counter_ns()
        if method == "union":
            totals = db.execute(union).fetchall()
        else:
            totals = merge_groups(db.execute(query).fetchall() for query in queries)
        return trial_result(start, totals, postmasters)


def read_postgres(socket, ports, postmasters):
    import psycopg

    def groups(connection):
        with connection.cursor() as cursor:
            return cursor.execute(POSTGRES_QUERY).fetchall()

    with ExitStack() as stack:
        connections = [
            stack.enter_context(psycopg.connect(host=str(socket), port=port, dbname="postgres",
                                               connect_timeout=5, autocommit=True))
            for port in ports
        ]
        with ThreadPoolExecutor(max_workers=min(WORKERS, len(ports))) as executor:
            start = perf_counter_ns()
            totals = merge_groups(executor.map(groups, connections))
            return trial_result(start, totals, postmasters)


def process_tree(pid):
    yield pid
    try:
        children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    except FileNotFoundError:
        return
    for child in children:
        yield from process_tree(int(child))


def process_memory(pid, field):
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except FileNotFoundError:
        return 0  # A branch backend may have exited since the process tree was read.
    match = re.search(rf"^{field}:\s+(\d+)", status, re.MULTILINE)
    return int(match[1]) * 1024 if match else 0


def postgres_rss(postmasters):
    return sum(process_memory(pid, "VmRSS") for root in postmasters for pid in process_tree(root))


def create_branch(cli, pg_bin, socket, name, rows, offset):
    last = cli("create", name).splitlines()[-1]
    _, port, generation = last.split("\t")
    command(*psql_args(pg_bin, socket, int(port)), "-c", f"""
        CREATE TABLE agg_seed AS
        SELECT i % 64 AS bucket, (i + {offset}) % 4096 AS qty
        FROM generate_series(1, {rows}) AS seed(i);
        ANALYZE agg_seed;
    """)
    postmaster = Path(generation) / "pgdata" / "postmaster.pid"
    return int(port), int(postmaster.read_text().splitlines()[0])


def run_worker(socket, ports, postmasters, method, trace=None):
    argv = [sys.executable, __file__, "--worker", method, "--socket", socket,
            "--ports", *map(str, ports), "--postmasters", *map(str, postmasters)]
    return subprocess.run(argv, check=True, stdout=subprocess.PIPE, stderr=trace, text=True).stdout.strip()


def record_plans(out, pg_bin, socket, ports, postmasters):
    with (out / "duckdb-remote-sql.txt").open("w") as trace:
        duckdb_plan = run_worker(socket, ports, postmasters, "explain", trace)
    postgres_plan = command(*psql_args(pg_bin, socket, ports[0]), "-c",
                            f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) {POSTGRES_QUERY}")
    (out / "explain.txt").write_text(
        duckdb_plan + f"\n\nPostgreSQL EXPLAIN ANALYZE: one branch\n{POSTGRES_QUERY}\n{postgres_plan}\n")


def trial_order(pair):
    # Rotate first position, then reverse direction to vary which method follows each.
    rotation = (pair - 1) % len(METHODS)
    methods = METHODS if (pair - 1) // len(METHODS) % 2 == 0 else METHODS[::-1]
    return methods[rotation:] + methods[:rotation]


def summarize(results):
    summary = {}
    for size in COUNTS:
        summary[size] = {}
        for method in METHODS:
            chosen = [row for row in results if row["branches"] == size and row["method"] == method]
            summary[size][method] = {}
            for key in FIELDS[3:]:
                values = [row[key] for row in chosen]
                summary[size][method][key] = {"min": min(values), "median": median(values), "max": max(values)}
    return summary


def run(args):
    import duckdb
    import psycopg

    EXTENSIONS.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(config={"extension_directory": str(EXTENSIONS)}) as db:
        db.execute("INSTALL postgres")
    out = Path(mkdtemp(prefix="duckdb-scale-", dir=PROJECT / ".runtime"))
    print(f"Output directory: {out}", flush=True)
    pg_bin = postgres_bin()
    cpu = re.search(r"^model name\s*:\s*(.+)$", Path("/proc/cpuinfo").read_text(), re.MULTILINE)
    context = {"rows_per_branch": args.rows, "rounds_per_size": args.pairs, "branch_counts": COUNTS,
               "methods": METHODS,
               "duckdb": duckdb.__version__, "duckdb_threads": WORKERS, "kernel": platform.release(),
               "psycopg": psycopg.__version__, "postgres_fanout_workers": WORKERS,
               "postgres": command(pg_bin / "postgres", "--version"), "backend": "full-copy fixture",
               "os": platform.freedesktop_os_release().get("PRETTY_NAME", platform.system()),
               "host_cpu": cpu[1] if cpu else platform.machine(), "logical_cpus_available": len(os.sched_getaffinity(0)),
               "filesystem": command("findmnt", "--first-only", "-n", "-o", "FSTYPE", "-T", PROJECT),
               "method_order": "rotating in both directions, one warmup per method and branch count",
               "latency": "execute, fetch and merge; excludes worker startup, DuckDB attachment and native connection setup",
               "client_memory": "fresh worker process peak RSS, including setup and query",
               "postgres_memory": "sum of branch process RSS after fetch with client open, including shared pages"}
    (out / "context.json").write_text(json.dumps(context, indent=2) + "\n")
    stdout = command(PROJECT / "demo.sh", "copy")
    fixture = Path(re.search(r"^Demo run: (.+) \(copy\)$", stdout, re.MULTILINE)[1])
    socket = fixture / "socket"

    def cli(*arguments):
        return command(sys.executable, PROJECT / "branchlake.py", fixture, *arguments)

    created, ports, postmasters, results = [], [], [], []
    try:
        with (out / "results.csv").open("w", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=FIELDS)
            writer.writeheader()
            for size in COUNTS:
                for index in range(len(created), size):
                    name = f"agg-{index:02d}"
                    created.append(name)
                    port, postmaster = create_branch(cli, pg_bin, socket, name, args.rows, index)
                    ports.append(port)
                    postmasters.append(postmaster)
                if size == COUNTS[0]:
                    record_plans(out, pg_bin, socket, ports, postmasters)
                for method in METHODS:
                    run_worker(socket, ports, postmasters, method)
                for pair in range(1, args.pairs + 1):
                    values = {method: json.loads(run_worker(socket, ports, postmasters, method))
                              for method in trial_order(pair)}
                    totals = values["union"]["totals"]
                    if any(row["totals"] != totals for row in values.values()):
                        raise RuntimeError(f"Aggregation mismatch at {size} branches, pair {pair}")
                    if len(totals) != min(64, args.rows) or sum(count for _, count, _ in totals) != size * args.rows:
                        raise RuntimeError("Aggregate did not include all rows")
                    for method, row in values.items():
                        row.pop("totals")
                        row.update(branches=size, pair=pair, method=method)
                        writer.writerow(row)
                        results.append(row)
                    file.flush()
                    timings = ", ".join(f"{method} {values[method]['query_ms']:.1f} ms" for method in METHODS)
                    print(f"{size} branches, pair {pair}: {timings}", flush=True)
        (out / "summary.json").write_text(json.dumps(summarize(results), indent=2) + "\n")
    finally:
        cleaned = [subprocess.run([sys.executable, PROJECT / "branchlake.py", fixture, "delete", name]).returncode
                   for name in created]
        stopped = subprocess.run([PROJECT / "demo.sh", "stop", fixture]).returncode
        if not any(cleaned) and not stopped:
            shutil.rmtree(fixture)
        else:
            raise RuntimeError(f"Disposable fixture cleanup failed: {fixture}")


def main():
    parser = argparse.ArgumentParser(description="Compare DuckDB and native PostgreSQL aggregation across BranchLake branches.")
    parser.add_argument("--pairs", type=int, default=10)
    parser.add_argument("--rows", type=int, default=25000)
    parser.add_argument("--worker", choices=(*METHODS, "explain"), help=argparse.SUPPRESS)
    parser.add_argument("--socket", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--ports", type=int, nargs="+", help=argparse.SUPPRESS)
    parser.add_argument("--postmasters", type=int, nargs="+", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker == "explain":
        read_duckdb(args.socket, args.ports, args.worker, args.postmasters)
    elif args.worker == "postgres_fanout":
        print(json.dumps(read_postgres(args.socket, args.ports, args.postmasters)))
    elif args.worker:
        print(json.dumps(read_duckdb(args.socket, args.ports, args.worker, args.postmasters)))
    elif min(args.pairs, args.rows) < 1:
        parser.error("Supply a positive pair count and rows per branch")
    else:
        EXTENSIONS.mkdir(parents=True, exist_ok=True)
        with (EXTENSIONS.parent / "paired-benchmark.lock").open("a") as lock:
            print("Waiting for the local benchmark slot.", flush=True)
            fcntl.flock(lock, fcntl.LOCK_EX)
            run(args)


if __name__ == "__main__":
    main()
