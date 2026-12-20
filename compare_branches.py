import argparse
from pathlib import Path

import duckdb


def attach_branch(connection, socket_dir: Path, name: str, port: int) -> None:
    # Escape the Unix socket path for libpq, then quote the complete SQL literal.
    host = str(socket_dir).replace("\\", "\\\\").replace("'", "\\'")
    conninfo = f"host='{host}' port={port} dbname=postgres connect_timeout=5"
    literal = "'" + conninfo.replace("'", "''") + "'"
    connection.execute(f"ATTACH {literal} AS {name} (TYPE postgres, READ_ONLY)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare a synthetic inventory item across two PostgreSQL branches.")
    parser.add_argument("run_directory", type=Path)
    args = parser.parse_args()
    socket_dir = args.run_directory.resolve(strict=True) / "socket"
    project_dir = Path(__file__).resolve().parent
    extension_dir = project_dir / ".runtime" / "duckdb-extensions"
    extension_dir.mkdir(parents=True, exist_ok=True)

    with duckdb.connect(config={"extension_directory": str(extension_dir)}) as connection:
        connection.execute("INSTALL postgres")
        connection.execute("LOAD postgres")
        attach_branch(connection, socket_dir, "branch_a", 5542)
        attach_branch(connection, socket_dir, "branch_b", 5543)
        connection.sql("""
            SELECT 'A' AS branch, id, quantity
            FROM branch_a.public.inventory WHERE id = 1
            UNION ALL
            SELECT 'B' AS branch, id, quantity
            FROM branch_b.public.inventory WHERE id = 1
            ORDER BY branch
        """).show()


if __name__ == "__main__":
    main()
