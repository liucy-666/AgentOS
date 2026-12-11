"""Draw scheduling and PSI comparisons from archived JSON results."""

import argparse
import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt


SLATE = "#66788D"
TEAL = "#087F73"
ORANGE = "#BB5D16"
INK = "#182732"
GRID = "#DCE4EA"


def prepare(title, subtitle, rows, width):
    fig, axes = plt.subplots(rows, 2, figsize=(10.4, width), layout="constrained", squeeze=False)
    fig.suptitle(f"{title}\n{subtitle}", fontsize=15, weight="bold", color=INK)
    for axis in axes.flat:
        axis.spines[["top", "right", "left"]].set_visible(False)
        axis.spines["bottom"].set_color(GRID)
        axis.grid(axis="y", color=GRID, linewidth=0.7)
        axis.set_axisbelow(True)
        axis.tick_params(length=0, pad=6, colors=INK, labelsize=9)
    return fig, axes


def bars(axis, groups, series, *, ylabel, annotation, margin):
    count = len(series)
    width = 0.73 / count
    for index, (label, color, values) in enumerate(series):
        locations = [x + (index - (count - 1) / 2) * width for x in range(len(groups))]
        rectangles = axis.bar(locations, values, width=width * 0.94, label=label, color=color)
        axis.bar_label(rectangles, labels=[annotation.format(value) for value in values],
                       padding=3, fontsize=9, color=INK)
    axis.set_xticks(range(len(groups)), groups)
    axis.set_ylabel(ylabel, color=INK, fontsize=10)
    axis.set_ylim(0, margin * max(max(values) for _, _, values in series))


def scheduling(wsl, native, out):
    fig, axes = prepare("Repository scheduling and memory",
                        "Same five-node test DAG  /  median of three runs per condition", 2, 6.8)
    for column, (name, data) in enumerate((("Ubuntu 22.04 on WSL2", wsl), ("openEuler 24.03 LTS SP3", native))):
        summary = {(run["policy"], run["workers"]): run for run in data["summary"]}
        axes[0, column].set_title(name, color=INK, fontsize=12, pad=12)
        for row, (key, label, scale, precision) in enumerate((
            ("wall_ms", "Workflow wall time (s)", 1000, "{:.2f}"),
            ("peak_pss_kib", "Peak PSS (MiB)", 1024, "{:.0f}"),
        )):
            series = [(label, color, [summary[policy, slots][key] / scale for slots in (2, 4)])
                      for policy, label, color in (
                          ("asyncio", "Python asyncio", SLATE), ("fifo", "AgentOS FIFO", ORANGE),
                          ("aware", "AgentOS aware", TEAL),
                      )]
            axis = axes[row, column]
            bars(axis, ["2 workers", "4 workers"], series, ylabel=label, annotation=precision, margin=1.24)
    for row in axes:
        ceiling = max(axis.get_ylim()[1] for axis in row)
        for axis in row:
            axis.set_ylim(0, ceiling)
    axes[-1, 0].legend(loc="upper left", bbox_to_anchor=(0, -0.15), ncols=3, frameon=False, fontsize=9)
    fig.savefig(out, dpi=150, facecolor="white", bbox_inches="tight")
    plt.close(fig)


def psi(data, out):
    fig, axes = prepare("PSI admission under controlled pressure",
                        "openEuler 24.03 LTS SP3  /  three runs and 24 tasks per condition", 1, 3.8)
    for axis, (key, label, scale, precision) in zip(axes[0], (
        ("ready_to_complete_p99_ms", "READY to completion P99 (s)", 1000, "{:.2f}"),
        ("max_active_tools", "Maximum concurrent tool workers", 1, "{:.0f}"),
    )):
        summary = data["summary"]
        series = [(label, color, [summary[f"{mode}-{setting}"][key] / scale for mode in ("cpu", "memory")])
                  for setting, label, color in (("off", "PSI off", SLATE), ("on", "PSI on", TEAL))]
        bars(axis, ["CPU pressure", "Memory pressure"], series, ylabel=label, annotation=precision, margin=1.24)
    axes[0, 0].legend(loc="upper left", bbox_to_anchor=(0, -0.15), ncols=2, frameon=False, fontsize=9)
    fig.savefig(out, dpi=150, facecolor="white", bbox_inches="tight")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("wsl", "native", "psi", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    wsl, native, pressure = [json.loads(path.read_text(encoding="utf-8")) for path in (args.wsl, args.native, args.psi)]
    args.out.mkdir(parents=True, exist_ok=True)
    scheduling(wsl, native, args.out / "scheduling.png")
    psi(pressure, args.out / "psi.png")


if __name__ == "__main__":
    main()
