import argparse
from pathlib import Path
from time import perf_counter_ns

import duckdb

from branchlake import Branches
from compare_branches import attach_branch


def aggregate(socket, ports):
    extension_dir = Path(__file__).resolve().parent / ".runtime" / "duckdb-extensions"
    extension_dir.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(config={"extension_directory": str(extension_dir)}) as db:
        db.execute("INSTALL postgres")
        db.execute("LOAD postgres")
        aliases = [f"branch_{i}" for i in range(len(ports))]
        for alias, port in zip(aliases, ports):
            attach_branch(db, socket, alias, port)
        statements = [f"SELECT count(*) AS rows, coalesce(sum(quantity), 0) AS qty FROM {alias}.public.inventory"
                      for alias in aliases]
        start = perf_counter_ns()
        combined = db.execute("SELECT sum(rows), sum(qty) FROM (" + " UNION ALL ".join(statements) + ")").fetchone()
        union_ms = (perf_counter_ns() - start) / 1e6
        start = perf_counter_ns()
        per_branch = [db.execute(statement).fetchone() for statement in statements]
        sequential_ms = (perf_counter_ns() - start) / 1e6
    if combined != tuple(map(sum, zip(*per_branch))):
        raise RuntimeError("Combined and sequential aggregates disagree")
    return combined, per_branch, union_ms, sequential_ms


def main():
    parser = argparse.ArgumentParser(description="Aggregate inventory across two or five running PostgreSQL branches.")
    parser.add_argument("run_directory", type=Path)
    parser.add_argument("branches", nargs="+", help="Managed branch names or private socket ports")
    args = parser.parse_args()
    if len(args.branches) not in (2, 5):
        parser.error("Supply two or five branches")
    run = Branches(args.run_directory)
    ports = [int(name) if name.isdecimal() else run.named(name)[1]["port"] for name in args.branches]
    if len(set(ports)) != len(ports):
        parser.error("Supply distinct branch endpoints")
    result, breakdown, union_ms, sequential_ms = aggregate(run.socket, ports)
    for name, (count, quantity) in zip(args.branches, breakdown):
        print(f"{name}: {count} rows, quantity {quantity}")
    print(f"Across {len(ports)} branches: {result[0]} rows, quantity {result[1]}")
    print(f"One run: UNION ALL {union_ms:.1f} ms, sequential {sequential_ms:.1f} ms")


if __name__ == "__main__":
    main()
