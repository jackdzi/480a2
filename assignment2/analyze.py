"""Summarise agent runs: one row per (dataset, config), plus totals.

    python3 -m assignment2.analyze results/runs        # reads <dir>/<config>.jsonl
"""

import csv
import glob
import json
import os
import sys

CONFIGS = ("baseline", "task", "content", "combined")
METRICS = ("accuracy", "tool_calls", "requests", "input_tokens", "seconds")


def load(run_dir):
    rows = []
    for config in CONFIGS:
        for path in glob.glob(os.path.join(run_dir, "%s.jsonl" % config)) + \
                glob.glob(os.path.join(run_dir, "%s-*.jsonl" % config)):
            with open(path, encoding="utf-8") as handle:
                rows.extend(json.loads(line) for line in handle if line.strip())
    return rows


def aggregate(rows):
    """{(dataset, config): metrics}; only tasks present in every config are compared."""
    by = {}
    for r in rows:
        by.setdefault((r["dataset"], r["config"]), {})[r["tid"]] = r
    datasets = sorted({d for d, _ in by})
    out = {}
    for d in datasets:
        configs = [c for c in CONFIGS if (d, c) in by]
        common = set.intersection(*(set(by[(d, c)]) for c in configs))
        for c in configs:
            rs = [by[(d, c)][t] for t in sorted(common)]
            n = len(rs)
            out[(d, c)] = {"tasks": n,
                           "accuracy": sum(r["passed"] for r in rs) / n if n else 0.0,
                           "tool_calls": sum(r["tool_calls"] for r in rs),
                           "requests": sum(r["requests"] for r in rs),
                           "input_tokens": sum(r["input_tokens"] for r in rs),
                           "seconds": sum(r["seconds"] for r in rs),
                           "reused": sum(bool(r["reused"]) for r in rs),
                           "wrong_reuse": sum(bool(r["reused"]) and not r["passed"] for r in rs),
                           "overhead_seconds": sum(r.get("policy_seconds", 0) + r.get("content_seconds", 0)
                                                   for r in rs),
                           "errors": sum(bool(r.get("error")) for r in rs)}
    return out


def main(argv=None):
    argv = argv if argv is not None else sys.argv[1:]
    run_dir = argv[0] if argv else os.path.join("results", "runs")
    table = aggregate(load(run_dir))
    head = "%-10s %-9s %5s %8s %6s %6s %10s %8s %6s %6s %8s" % (
        "dataset", "config", "tasks", "acc", "tools", "reqs", "in_tokens", "seconds",
        "reused", "wrong", "ovh_s")
    print(head)
    totals = {}
    for (d, c), m in sorted(table.items(), key=lambda kv: (kv[0][0], CONFIGS.index(kv[0][1]))):
        base = table.get((d, "baseline"))
        delta = ""
        if base and c != "baseline" and base["input_tokens"]:
            delta = "  tokens %+.0f%%  time %+.0f%%" % (100 * (m["input_tokens"] / base["input_tokens"] - 1),
                                                     100 * (m["seconds"] / base["seconds"] - 1))
        print("%-10s %-9s %5d %7.1f%% %6d %6d %10d %8.1f %6d %6d %8.2f%s" % (
            d, c, m["tasks"], 100 * m["accuracy"], m["tool_calls"], m["requests"], m["input_tokens"],
            m["seconds"], m["reused"], m["wrong_reuse"], m["overhead_seconds"], delta))
        t = totals.setdefault(c, dict.fromkeys(("tasks", "passed", "tool_calls", "requests", "input_tokens",
                                                "seconds", "reused", "wrong_reuse", "errors"), 0))
        t["tasks"] += m["tasks"]
        t["passed"] += round(m["accuracy"] * m["tasks"])
        for k in ("tool_calls", "requests", "input_tokens", "seconds", "reused", "wrong_reuse", "errors"):
            t[k] += m[k]
    print()
    for c in CONFIGS:
        if c in totals:
            t = totals[c]
            print("TOTAL %-9s tasks=%d acc=%.1f%% tools=%d reqs=%d in_tokens=%d seconds=%.0f reused=%d wrong=%d errors=%d" % (
                c, t["tasks"], 100 * t["passed"] / max(1, t["tasks"]), t["tool_calls"], t["requests"],
                t["input_tokens"], t["seconds"], t["reused"], t["wrong_reuse"], t["errors"]))
    path = os.path.join(run_dir, "summary.csv")
    with open(path, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["dataset", "config"] + list(next(iter(table.values()))))
        for (d, c), m in sorted(table.items()):
            writer.writerow([d, c] + list(m.values()))
    print("wrote", path)


if __name__ == "__main__":
    sys.exit(main())
