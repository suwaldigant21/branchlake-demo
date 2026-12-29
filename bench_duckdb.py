import argparse
import csv
import fcntl
import json
from pathlib import Path
import platform
import re
import resource
import shutil
from statistics import median
import subprocess
import sys
from tempfile import mkdtemp
from time import perf_counter_ns

import duckdb

from benchmark import PROJECT, command, postgres_bin, psql_args
from compare_branches import attach_branch


EXTENSIONS = PROJECT / ".runtime" / "duckdb-extensions"
COUNTS = (2, 5, 10, 20)
METHODS = ("union", "sequential")
FIELDS = ("branches", "pair", "method", "query_ms", "client_peak_rss_bytes", "postgres_rss_bytes")


def read_branches(socket, ports, method):
    with duckdb.connect(config={"extension_directory": str(EXTENSIONS), "threads": 4}) as db:
        db.execute("LOAD postgres")
        queries = []
        for index, port in enumerate(ports):
            alias = f"source_{index}"
            attach_branch(db, socket, alias, port)
            queries.append(f"SELECT bucket, count(*) AS n, sum(qty) AS total FROM {alias}.public.agg_seed GROUP BY bucket")
        start = perf_counter_ns()
        if method == "union":
            sql = "SELECT bucket, sum(n), sum(total) FROM (" + " UNION ALL ".join(queries) + ") GROUP BY bucket ORDER BY bucket"
            totals = db.execute(sql).fetchall()
        else:
            counts, sums = {}, {}
            for query in queries:
                for bucket, count, total in db.execute(query).fetchall():
                    counts[bucket] = counts.get(bucket, 0) + count
                    sums[bucket] = sums.get(bucket, 0) + total
            totals = [(bucket, counts[bucket], sums[bucket]) for bucket in sorted(counts)]
        elapsed = (perf_counter_ns() - start) / 1e6
        # Linux reports the process high-water resident set in KiB.
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    return {"query_ms": round(elapsed, 3), "client_peak_rss_bytes": rss, "totals": totals}


def process_tree(pid):
    yield pid
    try:
        children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
    except FileNotFoundError:
        return
    for child in children:
        yield from process_tree(int(child))


def postgres_rss(generations):
    pids = set()
    for generation in generations:
        pid = int((generation / "pgdata" / "postmaster.pid").read_text().splitlines()[0])
        pids.update(process_tree(pid))
    rss = 0
    for pid in pids:
        try:
            status = Path(f"/proc/{pid}/status").read_text()
        except FileNotFoundError:
            continue
        match = re.search(r"^VmRSS:\s+(\d+)", status, re.MULTILINE)
        if match:
            rss += int(match[1]) * 1024
    return rss


def create_branch(cli, pg_bin, socket, name, rows, offset):
    last = cli("create", name).splitlines()[-1]
    _, port, generation = last.split("\t")
    command(*psql_args(pg_bin, socket, int(port)), "-c", f"""
        CREATE TABLE agg_seed AS
        SELECT i % 64 AS bucket, (i + {offset}) % 4096 AS qty
        FROM generate_series(1, {rows}) AS seed(i);
        ANALYZE agg_seed;
    """)
    return int(port), Path(generation)


def sample(socket, ports, generations, method):
    values = json.loads(command(sys.executable, __file__, "--worker", method, "--socket", socket,
                                "--ports", *map(str, ports)))
    values["postgres_rss_bytes"] = postgres_rss(generations)
    return values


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
    EXTENSIONS.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(config={"extension_directory": str(EXTENSIONS)}) as db:
        db.execute("INSTALL postgres")
    out = Path(mkdtemp(prefix="duckdb-scale-", dir=PROJECT / ".runtime"))
    print(f"Output directory: {out}", flush=True)
    pg_bin = postgres_bin()
    context = {"rows_per_branch": args.rows, "pairs_per_size": args.pairs, "branch_counts": COUNTS,
               "duckdb": duckdb.__version__, "duckdb_threads": 4, "kernel": platform.release(),
               "postgres": command(pg_bin / "postgres", "--version"), "backend": "full-copy fixture",
               "client_memory": "fresh worker process peak RSS, including setup and query",
               "postgres_memory": "sum of branch process RSS after each trial, including shared pages"}
    (out / "context.json").write_text(json.dumps(context, indent=2) + "\n")
    stdout = command(PROJECT / "demo.sh", "copy")
    fixture = Path(re.search(r"^Demo run: (.+) \(copy\)$", stdout, re.MULTILINE)[1])
    socket = fixture / "socket"

    def cli(*arguments):
        return command(sys.executable, PROJECT / "branchlake.py", fixture, *arguments)

    created, ports, generations, results = [], [], [], []
    try:
        with (out / "results.csv").open("w", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=FIELDS)
            writer.writeheader()
            for size in COUNTS:
                for index in range(len(created), size):
                    name = f"agg-{index:02d}"
                    created.append(name)
                    port, generation = create_branch(cli, pg_bin, socket, name, args.rows, index)
                    ports.append(port)
                    generations.append(generation)
                for method in METHODS:
                    sample(socket, ports, generations, method)
                for pair in range(1, args.pairs + 1):
                    order = METHODS if pair % 2 else reversed(METHODS)
                    values = {method: sample(socket, ports, generations, method) for method in order}
                    if values["union"]["totals"] != values["sequential"]["totals"]:
                        raise RuntimeError(f"Aggregation mismatch at {size} branches, pair {pair}")
                    if sum(count for _, count, _ in values["union"]["totals"]) != size * args.rows:
                        raise RuntimeError("Aggregate did not include all rows")
                    for method, row in values.items():
                        row.pop("totals")
                        row.update(branches=size, pair=pair, method=method)
                        writer.writerow(row)
                        results.append(row)
                    file.flush()
                    print(f"{size} branches, pair {pair}: union {values['union']['query_ms']:.1f} ms, "
                          f"sequential {values['sequential']['query_ms']:.1f} ms", flush=True)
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
    parser = argparse.ArgumentParser(description="Measure DuckDB aggregation latency and process memory across PostgreSQL branches.")
    parser.add_argument("--pairs", type=int, default=10)
    parser.add_argument("--rows", type=int, default=25000)
    parser.add_argument("--worker", choices=METHODS, help=argparse.SUPPRESS)
    parser.add_argument("--socket", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--ports", type=int, nargs="+", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(read_branches(args.socket, args.ports, args.worker)))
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
