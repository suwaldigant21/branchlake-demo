from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest

from aggregate_branches import aggregate
from benchmark import PROJECT, command, postgres_bin, psql_args


class BranchLifecycleTest(unittest.TestCase):
    def test_seed_isolation_aggregation_and_reset(self):
        output = command(PROJECT / "demo.sh", "copy")
        run = Path(re.search(r"^Demo run: (.+) \(copy\)$", output, re.MULTILINE)[1])
        pg_bin = postgres_bin()
        names = ("alpha", "bravo", "charlie", "delta", "echo")
        created = []

        def cli(*args):
            return command(sys.executable, PROJECT / "branchlake.py", run, *args)

        def sql(port, query):
            return command(*psql_args(pg_bin, run / "socket", port), "-c", query)

        try:
            ports = []
            for name in names:
                created.append(name)
                line = cli("create", name).splitlines()[-1]
                ports.append(int(line.split("\t")[1]))
            self.assertEqual(len(set(ports)), 5)
            for name, port in zip(names, ports):
                self.assertIn(f"{name}\t{port}\trunning", cli("list"))
                self.assertEqual(sql(port, "SELECT id, quantity FROM public.inventory"), "1|100")
            sql(ports[0], "UPDATE public.inventory SET quantity=120 WHERE id=1")
            sql(ports[1], "UPDATE public.inventory SET quantity=85 WHERE id=1")
            self.assertEqual(sql(ports[0], "SELECT quantity FROM public.inventory"), "120")
            self.assertEqual(sql(ports[1], "SELECT quantity FROM public.inventory"), "85")
            self.assertEqual(sql(ports[2], "SELECT quantity FROM public.inventory"), "100")
            self.assertEqual(aggregate(run / "socket", ports[:2])[0], (2, 205))
            self.assertEqual(aggregate(run / "socket", ports)[0], (5, 505))
            cli("reset", "bravo")
            self.assertEqual(sql(ports[0], "SELECT quantity FROM public.inventory"), "120")
            self.assertEqual(sql(ports[1], "SELECT id, quantity FROM public.inventory"), "1|100")
            cli("delete", "bravo")
            created.remove("bravo")
            self.assertNotIn("bravo", cli("list"))
        finally:
            clean = True
            for name in created:
                result = subprocess.run([sys.executable, PROJECT / "branchlake.py", run, "delete", name])
                clean &= result.returncode == 0
            result = subprocess.run([PROJECT / "demo.sh", "stop", run])
            if clean and result.returncode == 0:
                shutil.rmtree(run)


if __name__ == "__main__":
    unittest.main()
