"""Figures for the report (needs matplotlib: `.venv/bin/python -m assignment2.plots`).

Offline figures come from results/offline/; the live figures are drawn only when
results/runs/ holds the four configurations' runs and path_savings.csv.
"""

import csv
import json
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from . import analyze, minhash, policy  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OFFLINE = os.path.join(ROOT, "results", "offline")
RUNS = os.path.join(ROOT, "results", "runs")
OUT = os.path.join(ROOT, "plots")
DATASETS = ["tickets", "docs", "configs", "hosts", "code", "threads", "revisions", "logs"]
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600"]  # categorical slots 1-4, fixed order
INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"
CONFIG_NAMES = {"baseline": "Baseline", "task": "Task reuse", "content": "Content reuse",
                "combined": "Combined"}

plt.rcParams.update({"font.size": 10, "axes.edgecolor": INK2, "axes.labelcolor": INK,
                     "xtick.color": INK2, "ytick.color": INK2, "axes.spines.top": False,
                     "axes.spines.right": False, "axes.grid": True, "grid.color": GRID,
                     "grid.linewidth": 0.8, "axes.axisbelow": True, "legend.frameon": False,
                     "figure.dpi": 150, "savefig.bbox": "tight"})


def read_csv(path):
    with open(path, newline="") as handle:
        return list(csv.DictReader(handle))


def save(fig, name):
    os.makedirs(OUT, exist_ok=True)
    fig.savefig(os.path.join(OUT, name))
    plt.close(fig)
    print("wrote plots/%s" % name)


# ---------------------------------------------------------------------------
# offline
# ---------------------------------------------------------------------------
def threshold_sweep():
    rows = read_csv(os.path.join(OFFLINE, "sweep.csv"))
    fig, axes = plt.subplots(2, 4, figsize=(12, 5.2), sharex=True)
    for ax, d in zip(axes.flat, DATASETS):
        def series(mode, key):
            rs = sorted((r for r in rows if r["dataset"] == d and r["mode"] == mode),
                        key=lambda r: float(r["threshold"]))
            return [float(r["threshold"]) for r in rs], [int(r[key]) for r in rs]
        x, ok = series("validated", "correct_reuse")
        _, bad = series("similarity_only", "wrong_reuse")
        dups = int(next(r["duplicates"] for r in rows if r["dataset"] == d))
        ax.axhline(dups, color=INK2, lw=1, ls=":")
        ax.plot(x, ok, color=SERIES[0], lw=2, label="correct reuses: MinHash + field check")
        ax.plot(x, bad, color=SERIES[1], lw=2, label="wrong reuses: similarity alone")
        ax.axvline(policy.DEFAULT_THRESHOLDS[d], color=INK2, lw=1, ls="--")
        ax.set_title(d, color=INK, fontsize=10)
        ax.set_ylim(bottom=0)
    fig.supxlabel("similarity threshold (estimated Jaccard)", color=INK, fontsize=10, y=0.02)
    for ax in axes[:, 0]:
        ax.set_ylabel("tasks")
    handles, labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper center", ncol=2, bbox_to_anchor=(0.5, 1.04))
    fig.text(0.5, -0.04, "dotted: duplicates in the stream; dashed: chosen threshold. "
             "With the field check no threshold produced a wrong reuse.", ha="center", color=INK2)
    save(fig, "threshold_sweep.png")


def s_curves():
    fig, ax = plt.subplots(figsize=(6.4, 3.8))
    xs = [i / 200 for i in range(201)]
    ax.axvspan(0.07, 0.39, color=SERIES[0], alpha=0.08, lw=0)
    ax.axvspan(0.41, 0.95, color=SERIES[1], alpha=0.08, lw=0)
    ax.text(0.23, 1.04, "paraphrased duplicates", ha="center", color=INK2, fontsize=8)
    ax.text(0.68, 1.04, "hard negatives", ha="center", color=INK2, fontsize=8)
    for color, (b, r) in zip(SERIES, [(16, 8), (32, 4), (64, 2)]):
        ax.plot(xs, [minhash.candidate_probability(s, b, r) for s in xs], color=color, lw=2,
                label="%d bands x %d rows%s" % (b, r, " (used)" if (b, r) == (32, 4) else ""))
    ax.set_xlabel("Jaccard similarity of two texts")
    ax.set_ylabel("P(LSH returns the pair)")
    ax.set_ylim(0, 1.1)
    ax.legend(loc="lower right")
    save(fig, "lsh_s_curves.png")


def minhash_error():
    path = os.path.join(OFFLINE, "minhash_pairs.json")
    if not os.path.exists(path):
        return
    with open(path) as handle:
        pairs = json.load(handle)
    fig, ax = plt.subplots(figsize=(4.6, 4.2))
    ax.scatter([j for j, _ in pairs], [j + e for j, e in pairs], s=6, color=SERIES[0], alpha=0.35, lw=0)
    ax.plot([0, 1], [0, 1], color=INK2, lw=1, ls="--")
    ax.set_xlabel("exact Jaccard (3-word shingles)")
    ax.set_ylabel("MinHash estimate (128 hashes)")
    ax.set_title("%d text pairs with J >= 0.1" % len(pairs), color=INK, fontsize=10)
    save(fig, "minhash_accuracy.png")


def content_savings():
    replay = read_csv(os.path.join(OFFLINE, "replay.csv"))
    corpus = [d for d in DATASETS if d in policy.CORPUS]
    upper = []
    for d in corpus:
        rs = [r for r in replay if r["dataset"] == d]
        upper.append(100 * (1 - sum(int(r["cumulative_tokens_reuse"]) for r in rs)
                            / sum(int(r["cumulative_tokens_base"]) for r in rs)))
    series = [("agent reads every file (offline replay)", upper)]
    path = os.path.join(RUNS, "path_savings.csv")
    if os.path.exists(path):
        rows = read_csv(path)
        real = []
        for d in corpus:
            rs = [r for r in rows if r["dataset"] == d]
            real.append(100 * sum(int(r["content_saved_tokens"]) for r in rs)
                        / max(1, sum(int(r["baseline_tokens"]) for r in rs)))
        series.append(("the agent's real paths (baseline runs)", real))
    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    width = 0.8 / len(series)
    for k, (label, values) in enumerate(series):
        ax.bar([i + k * width for i in range(len(corpus))], values, width=width - 0.04,
               color=SERIES[k], label=label)
    ax.set_xticks([i + width * (len(series) - 1) / 2 for i in range(len(corpus))], corpus)
    ax.set_ylabel("input tokens saved by content reuse (%)")
    ax.legend(loc="lower center", bbox_to_anchor=(0.5, 1.0), ncol=2)
    save(fig, "content_savings.png")


# ---------------------------------------------------------------------------
# live runs
# ---------------------------------------------------------------------------
def live():
    rows = analyze.load(RUNS)
    if not rows:
        print("no live runs in results/runs yet")
        return
    table = analyze.aggregate(rows)
    datasets = [d for d in DATASETS if (d, "baseline") in table]
    path = os.path.join(RUNS, "path_savings.csv")
    savings = read_csv(path) if os.path.exists(path) else []

    def saved_share(d, config):
        """Path-matched input tokens saved by `config` on dataset `d`, in percent."""
        rs = [r for r in savings if r["dataset"] == d]
        task = sum(int(r["task_saved_tokens"]) for r in rs)
        content = sum(int(r["content_saved_tokens"]) for r in rs)
        content_unreused = sum(int(r["content_saved_tokens"]) for r in rs if r["task_reused"] != "True")
        saved = {"baseline": 0, "task": task, "content": content, "combined": task + content_unreused}[config]
        return 100 * saved / max(1, sum(int(r["baseline_tokens"]) for r in rs))

    if savings:
        fig, ax = plt.subplots(figsize=(9, 3.8))
        for k, config in enumerate(["task", "content", "combined"]):
            ax.bar([i + k * 0.27 for i in range(len(datasets))], [saved_share(d, config) for d in datasets],
                   width=0.25, color=SERIES[k + 1], label=CONFIG_NAMES[config])
        ax.set_xticks([i + 0.27 for i in range(len(datasets))], datasets)
        ax.set_ylabel("input tokens saved vs baseline (%)")
        ax.legend(loc="lower center", bbox_to_anchor=(0.5, 1.0), ncol=3)
        save(fig, "live_token_savings.png")

        fig, ax = plt.subplots(figsize=(6.4, 4.2))
        for k, config in enumerate(["baseline", "task", "content", "combined"]):
            pts = [(saved_share(d, config), 100 * table[(d, config)]["accuracy"])
                   for d in datasets if (d, config) in table]
            ax.scatter([x for x, _ in pts], [y for _, y in pts], s=44, color=SERIES[k],
                       label=CONFIG_NAMES[config], edgecolor="white", lw=1, zorder=3)
        ax.set_xlabel("input tokens saved vs baseline, path-matched (%)")
        ax.set_ylabel("accuracy, live run (%)")
        ax.set_ylim(80, 101)
        ax.legend(loc="lower right")
        ax.set_title("One point per dataset", color=INK2, fontsize=9)
        save(fig, "live_accuracy_vs_tokens.png")

    # MinHash overhead vs time saved, per task (runs capped at 60 s against hung network calls)
    by = {}
    for r in rows:
        by[(r["config"], r["dataset"], r["tid"])] = r
    saved_s, task_ovh, content_ovh = [], [], []
    for d in datasets:
        tids = [t for (c, dd, t) in by if c == "task" and dd == d]
        n = max(1, len(tids))
        saved_s.append(sum(min(by[("baseline", d, t)]["seconds"], 60) for t in tids
                           if by[("task", d, t)]["reused"]) / n)
        task_ovh.append(sum(by[("task", d, t)]["policy_seconds"] for t in tids) / n)
        content_ovh.append(sum(by[("content", d, t)].get("content_seconds", 0) for t in tids
                               if ("content", d, t) in by) / n)
    fig, ax = plt.subplots(figsize=(9, 3.6))
    bars = [("task reuse: agent time saved", saved_s, SERIES[1]),
            ("task reuse: lookup overhead (~2 ms)", task_ovh, INK2),
            ("content reuse: processing overhead", content_ovh, SERIES[2])]
    for k, (label, values, color) in enumerate(bars):
        ax.bar([i + (k - 1) * 0.27 for i in range(len(datasets))], values, width=0.25,
               color=color, label=label)
    ax.set_xticks(range(len(datasets)), datasets)
    ax.set_ylabel("seconds per task")
    ax.legend(loc="lower center", bbox_to_anchor=(0.5, 1.0), ncol=3)
    save(fig, "live_overhead_vs_saved.png")


def main():
    threshold_sweep()
    s_curves()
    minhash_error()
    content_savings()
    live()


if __name__ == "__main__":
    main()
