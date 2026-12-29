import argparse
import fcntl
import json
from pathlib import Path
import re
import shutil
import subprocess
from uuid import uuid4

from benchmark import PROJECT, command, postgres_bin, psql_args, start_isolated, stop_trial, wait_for_postgres, zfs_properties


NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")
VERSION = re.compile(r"gen-[0-9a-f]{12}")


class Branches:
    def __init__(self, run):
        self.run = run.resolve(strict=True)
        if self.run.parent != PROJECT / ".runs" or not self.run.name.startswith("run."):
            raise ValueError("Use a BranchLake run under this checkout's .runs directory")
        self.mode = (self.run / "mode").read_text().strip()
        self.registry = self.run / "managed-branches"
        self.socket = self.run / "socket"
        self.pg_bin = postgres_bin()
        if self.mode == "zfs":
            self.pool = (self.run / "pool-name").read_text().strip()
            if self.pool != f"branchlake_{self.run.suffix[1:]}":
                raise ValueError("Pool does not match this run")
            self.snapshot = f"{self.pool}/replica@seed"
            self.seed = self.run / "replica" / ".zfs" / "snapshot" / "seed" / "pgdata"
        elif self.mode == "copy":
            self.seed = self.run / "snapshot" / "pgdata"
        else:
            raise ValueError(f"Unsupported run mode: {self.mode}")

    def entries(self):
        for path in sorted(self.registry.iterdir()):
            if NAME.fullmatch(path.name) and (path / "state.json").is_file():
                yield path, json.loads((path / "state.json").read_text())

    def save(self, path, state):
        pending = path / "state.pending"
        pending.write_text(json.dumps(state) + "\n")
        pending.replace(path / "state.json")

    def dataset(self, generation):
        if not VERSION.fullmatch(generation.name):
            raise ValueError("Invalid managed branch generation")
        return f"{self.pool}/cli-{generation.name}"

    def check_mount(self, generation):
        dataset = self.dataset(generation)
        expected = {"origin": self.snapshot, "mountpoint": str(generation)}
        if zfs_properties(dataset, "origin,mountpoint") != expected:
            raise ValueError(f"Unexpected clone or mountpoint for {dataset}")
        if command("findmnt", "--first-only", "-n", "-o", "SOURCE", "-T", generation) != dataset:
            raise ValueError(f"Clone is not mounted at {generation}")

    def new_generation(self, branch):
        if not (self.seed / "standby.signal").is_file():
            raise ValueError("Replica seed is not available")
        path = branch / f"gen-{uuid4().hex[:12]}"
        if self.mode == "zfs":
            command("sudo", "zfs", "clone", "-o", f"mountpoint={path}", self.snapshot, self.dataset(path))
            self.check_mount(path)
        else:
            path.mkdir()
            command("cp", "-a", "--reflink=never", "--", self.seed, path / "pgdata")
        return path

    def start(self, generation, port):
        if self.mode == "zfs":
            self.check_mount(generation)
        data = generation / "pgdata"
        standby = (data / "standby.signal").is_file()
        psql = psql_args(self.pg_bin, self.socket, port)
        start_isolated(self.pg_bin, data, self.socket, port, generation.parent / f"{generation.name}.log")
        wait_for_postgres(psql, "t" if standby else "f")
        observed_data = command(*psql, "-c", "SHOW data_directory")
        if Path(observed_data).resolve() != data.resolve():
            raise RuntimeError(f"Port {port} belongs to a different PostgreSQL instance")
        if standby:
            command(self.pg_bin / "pg_ctl", "-D", data, "-w", "-t", "30", "promote")
        wait_for_postgres(psql, "f")
        safe = command(*psql, "-c", """
            SELECT current_setting('archive_mode') = 'off'
                AND current_setting('archive_command') IN ('', '(disabled)')
                AND current_setting('primary_conninfo') = ''
                AND current_setting('primary_slot_name') = ''
                AND current_setting('listen_addresses') = ''
                AND NOT EXISTS (SELECT FROM pg_replication_slots)
        """)
        if safe != "t":
            raise RuntimeError("PostgreSQL did not pass the branch isolation checks")

    def replace(self, branch, state):
        if state["active"] and not VERSION.fullmatch(state["active"]):
            raise ValueError("The branch registry contains an invalid active generation")
        fresh = self.new_generation(branch)
        previous = branch / state["active"] if state["active"] else None
        if previous:
            stop_trial(self.pg_bin, previous / "pgdata")
        try:
            self.start(fresh, state["port"])
            self.save(branch, dict(port=state["port"], active=fresh.name))
        except (Exception, KeyboardInterrupt):
            stop_trial(self.pg_bin, fresh / "pgdata")
            if previous:
                self.start(previous, state["port"])
            raise
        print(f"{branch.name}\t{state['port']}\t{fresh}")

    def create(self, name):
        known = {path: state for path, state in self.entries()}
        branch = self.registry / name
        if branch in known:
            state = known[branch]
            if state["active"]:
                raise ValueError(f"Branch {name} already exists")
        else:
            reserved = {state["port"] for state in known.values()}
            port = next((p for p in range(5560, 5660) if p not in reserved
                         and not (self.socket / f".s.PGSQL.{p}").exists()), None)
            if port is None:
                raise ValueError("Managed branch ports 5560–5659 are all reserved")
            branch.mkdir(exist_ok=True)
            state = {"port": port, "active": None}
            self.save(branch, state)
        self.replace(branch, state)

    def reset(self, name):
        branch, state = self.named(name)
        self.replace(branch, state)

    def named(self, name):
        for branch, state in self.entries():
            if branch.name == name:
                return branch, state
        raise ValueError(f"Unknown managed branch: {name}")

    def delete(self, name):
        branch, state = self.named(name)
        self.save(branch, dict(port=state["port"], active=None))
        for generation in sorted(branch.iterdir()):
            if not VERSION.fullmatch(generation.name) or not generation.is_dir() or generation.is_symlink():
                continue
            if self.mode == "zfs":
                self.check_mount(generation)
            stop_trial(self.pg_bin, generation / "pgdata")
            if self.mode == "zfs":
                command("sudo", "zfs", "destroy", self.dataset(generation))
                if generation.exists():
                    generation.rmdir()
            else:
                shutil.rmtree(generation)
        for log in branch.glob("gen-*.log"):
            if VERSION.fullmatch(log.stem):
                log.unlink()
        (branch / "state.json").unlink()
        branch.rmdir()
        print(f"Deleted {name}")

    def list(self):
        print("name\tport\tstate")
        for path, state in self.entries():
            active = state["active"]
            running = active and subprocess.run(
                [self.pg_bin / "pg_ctl", "-D", path / active / "pgdata", "status"], capture_output=True,
            ).returncode == 0
            print(f"{path.name}\t{state['port']}\t{'running' if running else 'offline'}")


def main():
    parser = argparse.ArgumentParser(description="Manage writable branches from a saved BranchLake replica seed.")
    parser.add_argument("run_directory", type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    for operation in ("create", "reset", "delete"):
        actions.add_parser(operation).add_argument("name")
    args = parser.parse_args()
    if args.action != "list" and not NAME.fullmatch(args.name):
        parser.error("Use a lowercase name, 1–32 characters, with letters, numbers or hyphens")
    try:
        branches = Branches(args.run_directory)
        branches.registry.mkdir(mode=0o700, exist_ok=True)
        with (branches.registry / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if args.action == "list":
                branches.list()
            else:
                getattr(branches, args.action)(args.name)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"branchlake: {exc}\n")


if __name__ == "__main__":
    main()
