# /// script
# requires-python = ">=3.14"
# dependencies = ["matplotlib==3.10.8"]
# ///
"""Plot the archived 1 GiB run from its raw observations."""

import csv
from pathlib import Path

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure


def main():
    run = Path(__file__).resolve().parent / "zfs-1-gib"
    with (run / "results.csv").open(newline="") as file:
        rows = list(csv.DictReader(file))
    figure = Figure(figsize=(11, 4.6), layout="constrained")
    FigureCanvasAgg(figure)
    totals, stages = figure.subplots(1, 2, sharey=True)
    figure.suptitle("1.047 GiB ZFS snapshot · ten trial pairs", fontsize=15, fontweight="bold")

    for method, label, color, marker in (
        ("clone", "ZFS clone", "#007C74", "o"),
        ("copy", "Full copy", "#3949AB", "s"),
    ):
        trials = [row for row in rows if row["method"] == method]
        pairs = [int(row["pair"]) for row in trials]
        elapsed = [float(row["first_write_ms"]) / 1000 for row in trials]
        totals.plot(pairs, elapsed, color=color, marker=marker, linewidth=1.4, label=label)

    copies = [row for row in rows if row["method"] == "copy"]
    pairs = [int(row["pair"]) for row in copies]
    provision = [float(row["provision_ms"]) / 1000 for row in copies]
    after_provision = [float(row["first_write_ms"]) / 1000 - time for row, time in zip(copies, provision)]
    stages.bar(pairs, provision, color="#3949AB", label="Provisioning")
    stages.bar(pairs, after_provision, bottom=provision, color="#D98A3A", label="After provisioning")

    totals.set_title("Time to first committed write")
    totals.set_ylabel("Elapsed time (s)")
    stages.set_title("Full-copy timing by stage")
    for panel in (totals, stages):
        panel.set(xlabel="Trial pair, in run order", xticks=pairs, ylim=(0, 5.7))
        panel.set_axisbelow(True)
        panel.grid(axis="y", alpha=0.25)
        panel.spines[["top", "right"]].set_visible(False)
        panel.legend(loc="upper right", frameon=False, fontsize=9, ncols=2)

    figure.savefig(run / "trial-timings.png", dpi=175)


if __name__ == "__main__":
    main()
