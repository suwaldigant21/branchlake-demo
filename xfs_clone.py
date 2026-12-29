import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from tempfile import TemporaryDirectory, mkdtemp
from time import perf_counter_ns

from benchmark import GIB, command, postgres_bin, psql_args, stop_trial


def main():
    parser = argparse.ArgumentParser(description="Try PostgreSQL 18 FILE_COPY with CLONE on a fresh file-backed XFS volume.")
    parser.add_argument("backing_directory", type=Path)
    args = parser.parse_args()
    root = args.backing_directory.resolve(strict=True)
    if os.geteuid() == 0 or not root.is_dir() or shutil.disk_usage(root).free < 2 * GIB:
        parser.error("Use a normal account and a writable directory with at least 2 GiB free")
    if not shutil.which("mkfs.xfs") or not shutil.which("filefrag"):
        parser.error("Install xfsprogs and e2fsprogs first")
    subprocess.run(["sudo", "-v"], check=True)
    pg_bin = postgres_bin()
    if not command(pg_bin / "postgres", "--version").startswith("postgres (PostgreSQL) 18."):
        parser.error("PostgreSQL 18 is required")

    run = Path(mkdtemp(prefix="branchlake-xfs-", dir=root))
    image = run / "xfs.img"
    mount = run / "volume"
    mount.mkdir()
    with image.open("xb") as backing:
        backing.truncate(GIB)
    command("mkfs.xfs", "-m", "reflink=1", image)
    command("sudo", "mount", "-o", "loop", image, mount)
    data = mount / "pgdata"
    result = {}
    try:
        command("sudo", "chown", f"{os.getuid()}:{os.getgid()}", mount)
        if command("findmnt", "-n", "-o", "FSTYPE", "-T", mount) != "xfs":
            raise RuntimeError("The scratch volume is not XFS")
        command(pg_bin / "initdb", "-D", data, "--locale=C", "--auth-local=peer")
        with TemporaryDirectory(prefix="branchlake-xfs-") as temp:
            socket = Path(temp)
            options = f"-p 5552 -k {shlex.quote(temp)} -c listen_addresses='' -c archive_mode=off"
            command(pg_bin / "pg_ctl", "-D", data, "-l", run / "postgres.log", "-w", "start", "-o", options)
            sql = psql_args(pg_bin, socket, 5552)
            try:
                command(*sql, "-c", "CREATE DATABASE seed")
                command(*sql, "-d", "seed", "-c", "CREATE TABLE sample AS SELECT i AS id, md5(i::text) AS payload FROM generate_series(1,150000) AS r(i)")
                command(*sql, "-c", "CHECKPOINT")
                for method in ("copy", "clone"):
                    started = perf_counter_ns()
                    command("env", f"PGOPTIONS=-c file_copy_method={method}", *sql, "-c",
                            f"CREATE DATABASE {method}_sample TEMPLATE seed STRATEGY FILE_COPY")
                    elapsed = (perf_counter_ns() - started) / 1e6
                    relation = command(*sql, "-d", f"{method}_sample", "-c", "SELECT pg_relation_filepath('sample')")
                    layout = command("filefrag", "-v", data / relation)
                    (run / f"{method}-extents.txt").write_text(layout + "\n")
                    result[method] = {"elapsed_ms": round(elapsed, 3), "shared_extents": bool(re.search(r"\bshared\b", layout))}
                command(*sql, "-d", "clone_sample", "-c", "UPDATE sample SET payload='clone edit' WHERE id=1")
                if command(*sql, "-d", "seed", "-c", "SELECT payload=md5(id::text) FROM sample WHERE id=1") != "t":
                    raise RuntimeError("The source database row changed")
            finally:
                stop_trial(pg_bin, data)
        result["clone_edit_isolated"] = True
        (run / "results.json").write_text(json.dumps(result, indent=2) + "\n")
        print(f"Results: {run / 'results.json'}\n{json.dumps(result, indent=2)}")
        if not result["clone"]["shared_extents"] or result["copy"]["shared_extents"]:
            raise RuntimeError("The extent check did not establish sharing for CLONE only")
    finally:
        stop_trial(pg_bin, data)
        command("sudo", "umount", mount)


if __name__ == "__main__":
    main()
