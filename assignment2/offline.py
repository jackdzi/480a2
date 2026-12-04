"""Offline experiments that need no model calls.

    python3 -m assignment2.offline sweep      # task-level reuse vs threshold, every dataset
    python3 -m assignment2.offline replay     # content-level reuse on scripted file reads
    python3 -m assignment2.offline pairs      # MinHash estimate vs exact Jaccard
    python3 -m assignment2.offline trace      # path-matched savings on recorded runs

EVALUATION ONLY. This file reads `hidden/labels.json` (through each dataset's
verify.py and directly) to *grade* decisions and to stand in for a perfect agent
on tasks that are not reused, so that duplicates of earlier tasks can be found.
The policy and the content layer never see the labels: they only receive tasks,
`env/` files and answers that already passed the verifier.
"""

import argparse
import csv
import glob
import importlib.util
import itertools
import json
import os
import sys
import time

from . import content as content_mod
from . import minhash
from . import policy as policy_mod

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "datasets")
RESULTS = os.path.join(os.path.dirname(ROOT), "results", "offline")
THRESHOLDS = [round(0.05 * i, 2) for i in range(0, 20)]


def load_verifier(dataset, data_dir=DATA):
    path = os.path.join(data_dir, dataset, "verify.py")
    spec = importlib.util.spec_from_file_location("verify_%s" % dataset, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_tasks(dataset, data_dir=DATA):
    tasks = []
    for path in glob.glob(os.path.join(data_dir, dataset, "env", "incoming", "*.json")):
        with open(path, encoding="utf-8") as handle:
            tasks.append(json.load(handle))
    return sorted(tasks, key=lambda t: t["seq"])


def load_labels(dataset, data_dir=DATA):
    with open(os.path.join(data_dir, dataset, "hidden", "labels.json"), encoding="utf-8") as handle:
        return json.load(handle)


def passes(verifier, tid, answer):
    return all(ok for ok, _ in verifier.grade(tid, answer).values())


def simulate(dataset, threshold=None, validate=True, use_key_index=True, bands=32, rows=4,
             data_dir=DATA):
    """Run the reuse policy over the incoming stream in `seq` order with a perfect agent."""
    verifier = load_verifier(dataset, data_dir)
    labels = load_labels(dataset, data_dir)
    pol = policy_mod.ReusePolicy(dataset, os.path.join(data_dir, dataset, "env"), threshold,
                                 bands=bands, rows=rows, use_key_index=use_key_index,
                                 validate=validate)
    rows_out = []
    for task in load_tasks(dataset, data_dir):
        label = labels[task["tid"]]
        decision = pol.decide(task)
        correct = passes(verifier, task["tid"], decision.answer) if decision.reuse else None
        # Index the verified answer: the reused one if it passed, else the perfect agent's.
        pol.add_verified(task, decision.answer if correct else label["answer"])  # the agent's answer passed the verifier
        rows_out.append({"tid": task["tid"], "dup_kind": label["dup_kind"],
                         "is_dup": label["dup_of"] is not None,
                         "is_hn": label["hard_negative_of"] is not None,
                         "reuse": decision.reuse, "correct": correct,
                         "match": decision.match, "similarity": round(decision.similarity, 3),
                         "candidates": decision.candidates, "seconds": decision.seconds,
                         "reason": decision.reason})
    return rows_out


def summarise(rows):
    dups = [r for r in rows if r["is_dup"]]
    reused = [r for r in rows if r["reuse"]]
    return {"tasks": len(rows), "duplicates": len(dups),
            "reused": len(reused),
            "correct_reuse": sum(1 for r in reused if r["correct"]),
            "wrong_reuse": sum(1 for r in reused if not r["correct"]),
            "wrong_on_hard_negative": sum(1 for r in reused if not r["correct"] and r["is_hn"]),
            "dup_recall": round(sum(1 for r in dups if r["reuse"] and r["correct"]) / max(1, len(dups)), 3),
            "ms_per_decision": round(1000 * sum(r["seconds"] for r in rows) / max(1, len(rows)), 3)}


def at_threshold(rows, t):
    """Rows from a threshold-0 run, re-decided at threshold `t`.

    Valid because the index never depends on the threshold: every task is indexed with
    its verified answer whether it was reused or run, so the best candidate (and whether
    its answer is right) is the same at every threshold; only "is it similar enough" moves.
    """
    return [dict(r, reuse=r["reuse"] and r["similarity"] >= t,
                 correct=r["correct"] if r["reuse"] and r["similarity"] >= t else None) for r in rows]


def cmd_sweep(args):
    os.makedirs(RESULTS, exist_ok=True)
    out_rows = []
    modes = {"validated": dict(validate=True, use_key_index=True),
             "validated_lsh_only": dict(validate=True, use_key_index=False),
             "similarity_only": dict(validate=False, use_key_index=False)}
    for dataset in args.datasets:
        for mode, kwargs in modes.items():
            base = simulate(dataset, threshold=0.0, data_dir=args.data_dir, **kwargs)
            for t in THRESHOLDS:
                s = summarise(at_threshold(base, t))
                out_rows.append(dict(dataset=dataset, mode=mode, threshold=t, **s))
        for mode in modes:
            best = [r for r in out_rows if r["dataset"] == dataset and r["mode"] == mode]
            print("%-10s %-18s dups=%2d  %s" % (dataset, mode, best[0]["duplicates"], " ".join(
                "%.1f:%d%s" % (r["threshold"], r["correct_reuse"],
                               "(-%d)" % r["wrong_reuse"] if r["wrong_reuse"] else "")
                for r in best[::2])))
    path = os.path.join(RESULTS, "sweep%s.csv" % args.tag)
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(out_rows[0]))
        writer.writeheader()
        writer.writerows(out_rows)
    print("wrote", path)

    # default thresholds: per-task detail and per-kind recall
    detail = []
    for dataset in args.datasets:
        rows = simulate(dataset, data_dir=args.data_dir)
        for r in rows:
            detail.append(dict(dataset=dataset, **r))
        s = summarise(rows)
        kinds = {}
        for r in rows:
            if r["is_dup"]:
                k = kinds.setdefault(r["dup_kind"], [0, 0])
                k[0] += bool(r["reuse"] and r["correct"])
                k[1] += 1
        print("%-10s default t=%.2f reused %d/%d dups (wrong %d) %s  %.2f ms/decision" % (
            dataset, policy_mod.DEFAULT_THRESHOLDS[dataset], s["correct_reuse"], s["duplicates"],
            s["wrong_reuse"], " ".join("%s=%d/%d" % (k, a, b) for k, (a, b) in sorted(kinds.items())),
            s["ms_per_decision"]))
    path = os.path.join(RESULTS, "decisions_default%s.csv" % args.tag)
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(detail[0]))
        writer.writeheader()
        writer.writerows(detail)
    print("wrote", path)


PROMPT_TOKENS = 1500  # system prompt + INSTRUCTIONS.md + task, roughly, for the cumulative estimate


def replay_scenario(scen_dir, layer=None, files=None):
    """Read every file of one scenario with Spartacus's real read_file, in sorted order,
    through `layer` (None: no content reuse). Returns per-read (path, original, sent)."""
    tools = content_mod._spartacus_tools()
    read_file = {t.name: t for t in tools.core_tools(scen_dir)}["read_file"]
    files = files or sorted(os.path.relpath(os.path.join(base, name), scen_dir)
                            for base, _, names in os.walk(scen_dir) for name in names)
    out = []
    for rel in files:
        original = read_file.run(path=rel)
        sent = layer.process(rel, original) if layer else original
        out.append((rel, original, sent))
    return out


def cumulative_tokens(sizes, prompt=PROMPT_TOKENS):
    """Input tokens over a trajectory with one model request per read: request k re-sends
    the prompt and every earlier result (chars / 4)."""
    total, history = 0, 0
    for chars in sizes:
        total += prompt + history
        history += chars // 4
    return total + prompt + history  # the final request that writes the answer


def cmd_replay(args):
    os.makedirs(RESULTS, exist_ok=True)
    rows = []
    for dataset in args.datasets:
        scen_root = os.path.join(args.data_dir, dataset, "env", "scenarios")
        hidden = os.path.join(args.data_dir, dataset, "hidden", "content.json")
        planted = json.load(open(hidden, encoding="utf-8")) if os.path.exists(hidden) else {}
        for sid in sorted(os.listdir(scen_root)):
            layer = content_mod.ContentReuse()
            reads = replay_scenario(os.path.join(scen_root, sid), layer)
            orig = [len(o) for _, o, _ in reads]
            sent = [len(x) for _, _, x in reads]
            # answer-critical lines (evaluation only): how many are shown literally, and
            # how many are neither shown nor identical to the referenced earlier line (must be 0)
            shown = total = 0
            for (rel, _, _), seen in zip(reads, layer.seen):
                for n in planted.get(sid, {}).get("answer_lines", {}).get(rel, []):
                    total += 1
                    shown += n in seen.literal
            s = layer.summary()
            rows.append({"dataset": dataset, "scenario": sid, "files": len(reads),
                         "original_chars": sum(orig), "sent_chars": sum(sent),
                         "saved_share": s["saved_share"],
                         "cumulative_tokens_base": cumulative_tokens(orig),
                         "cumulative_tokens_reuse": cumulative_tokens(sent),
                         "exact": s["modes"].get("exact", 0), "diff": s["modes"].get("diff", 0),
                         "blocks": s["modes"].get("blocks", 0),
                         "declined_savings": sum(v for k, v in s["modes"].items() if "savings" in k),
                         "declined_round_trip": sum(v for k, v in s["modes"].items() if "round-trip" in k),
                         "answer_lines": total, "answer_lines_literal": shown,
                         "ms_overhead": round(1000 * s["seconds"], 2)})
        mine = [r for r in rows if r["dataset"] == dataset]
        tot = lambda k: sum(r[k] for r in mine)
        print("%-10s %2d scen  chars %7d -> %7d (-%4.1f%%)  cumulative tok -%4.1f%%  diff=%d blocks=%d exact=%d "
              "declined(savings)=%d declined(round-trip)=%d  answer lines literal %d/%d  %.1f ms/scenario" % (
                  dataset, len(mine), tot("original_chars"), tot("sent_chars"),
                  100 * (1 - tot("sent_chars") / tot("original_chars")),
                  100 * (1 - tot("cumulative_tokens_reuse") / tot("cumulative_tokens_base")),
                  tot("diff"), tot("blocks"), tot("exact"), tot("declined_savings"),
                  tot("declined_round_trip"), tot("answer_lines_literal"), tot("answer_lines"),
                  tot("ms_overhead") / len(mine)))
    path = os.path.join(RESULTS, "replay%s.csv" % args.tag)
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print("wrote", path)


def session_steps(session_path):
    """[(tool name, args, result text, model requests made after it)] from a Spartacus session log."""
    with open(session_path, encoding="utf-8") as handle:
        messages = [json.loads(line) for line in handle if line.strip()]
    pending, steps = [], []
    for i, m in enumerate(messages):
        if m["role"] == "assistant":
            pending = list(m.get("tool_calls") or [])
        elif m["role"] == "tool":
            call = pending.pop(0) if pending else {"name": m.get("name"), "args": {}}
            later = sum(1 for x in messages[i + 1:] if x["role"] == "assistant")
            steps.append((call["name"], call.get("args") or {}, m.get("text") or "", later))
    return messages, steps


def path_savings(session_path):
    """What the content layer saves on exactly this (baseline) trajectory.

    Every tool result is re-sent with each later model request, so a result shortened by
    d characters saves d x (requests after it). Returns (resent chars saved, resent chars
    of all tool results, chars of every request), the last for calibrating chars -> tokens."""
    messages, steps = session_steps(session_path)
    layer = content_mod.ContentReuse()
    saved = total = 0
    for name, args, text, later in steps:
        total += len(text) * later
        if name in ("read_file", "bash", "grep"):
            sent = layer.process(content_mod.tool_label(name, args), text)
            saved += (len(text) - len(sent)) * later
    # characters sent over the whole run: request k carries every message before it
    sent_chars, so_far = 0, 0
    for m in messages:
        if m["role"] == "assistant":
            sent_chars += so_far
        so_far += len(m.get("text") or "") + sum(len(json.dumps(c.get("args"))) for c in m.get("tool_calls") or [])
    return saved, total, sent_chars, layer.summary()


def cmd_trace(args):
    """Path-matched savings from recorded runs: content reuse replayed on each baseline
    trajectory, task reuse priced at the baseline's own cost for each reused task."""
    runs = {}
    for config in ("baseline", "task", "content", "combined"):
        for path in glob.glob(os.path.join(args.run_dir, "%s.jsonl" % config)) + \
                glob.glob(os.path.join(args.run_dir, "%s-*.jsonl" % config)):
            with open(path, encoding="utf-8") as handle:
                runs.setdefault(config, {}).update(
                    {(r["dataset"], r["tid"]): r for r in map(json.loads, handle)})
    base = runs["baseline"]
    rows = []
    for (dataset, tid), b in sorted(base.items()):
        sessions = glob.glob(os.path.join(args.run_dir, "work", "baseline", dataset, tid,
                                          ".spartacus", "sessions", "*.jsonl"))
        if not sessions:
            continue
        saved, total, sent_chars, summary = path_savings(sessions[0])
        tok_per_char = b["input_tokens"] / sent_chars if sent_chars else 0.25
        reused = runs.get("task", {}).get((dataset, tid), {}).get("reused", False)
        rows.append({"dataset": dataset, "tid": tid, "baseline_tokens": b["input_tokens"],
                     "content_saved_tokens": round(saved * tok_per_char),
                     "tool_result_tokens": round(total * tok_per_char),
                     "task_reused": reused,
                     "task_saved_tokens": b["input_tokens"] if reused else 0,
                     "baseline_seconds": b["seconds"], "baseline_tool_calls": b["tool_calls"],
                     "baseline_requests": b["requests"], "content_ms": round(1000 * summary["seconds"], 1),
                     "content_modes": json.dumps(summary["modes"])})
    print("%-10s %5s %11s %16s %16s %16s" % ("dataset", "tasks", "base_tokens", "content_saved", "task_saved",
                                           "combined_saved"))
    grand = [0, 0, 0, 0]
    for dataset in sorted({r["dataset"] for r in rows}):
        rs = [r for r in rows if r["dataset"] == dataset]
        bt = sum(r["baseline_tokens"] for r in rs)
        cs = sum(r["content_saved_tokens"] for r in rs)
        ts = sum(r["task_saved_tokens"] for r in rs)
        both = ts + sum(r["content_saved_tokens"] for r in rs if not r["task_reused"])
        grand = [g + x for g, x in zip(grand, (bt, cs, ts, both))]
        print("%-10s %5d %11d %9d (%4.1f%%) %9d (%4.1f%%) %9d (%4.1f%%)" % (
            dataset, len(rs), bt, cs, 100 * cs / bt, ts, 100 * ts / bt, both, 100 * both / bt))
    bt, cs, ts, both = grand
    print("%-10s %5d %11d %9d (%4.1f%%) %9d (%4.1f%%) %9d (%4.1f%%)" % (
        "TOTAL", len(rows), bt, cs, 100 * cs / bt, ts, 100 * ts / bt, both, 100 * both / bt))
    path = os.path.join(args.run_dir, "path_savings.csv")
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    print("wrote", path)


def cmd_pairs(args):
    """[exact Jaccard, estimate - exact] for every pair of task texts (history and incoming,
    within each dataset) with exact Jaccard >= 0.1."""
    hasher, pairs = minhash.MinHasher(), []
    for dataset in policy_mod.DATASETS:
        env = os.path.join(DATA, dataset, "env")
        rules = policy_mod.Rules(dataset, env)
        with open(os.path.join(env, "history.jsonl"), encoding="utf-8") as handle:
            records = [json.loads(line) for line in handle if line.strip()]
        sets = [minhash.shingles(rules.text(r)) for r in records + load_tasks(dataset)]
        sigs = [hasher.signature(s) for s in sets]
        for i, j in itertools.combinations(range(len(sets)), 2):
            exact = minhash.jaccard(sets[i], sets[j])
            if exact >= 0.1:
                pairs.append([exact, minhash.estimate(sigs[i], sigs[j]) - exact])
    errors = [e for _, e in pairs]
    mean = sum(errors) / len(errors)
    sd = (sum((e - mean) ** 2 for e in errors) / len(errors)) ** 0.5
    print("%d pairs: mean error %+.4f, sd %.4f (theory for J=0.5: %.4f)" % (
        len(pairs), mean, sd, (0.25 / minhash.NUM_PERM) ** 0.5))
    os.makedirs(RESULTS, exist_ok=True)
    with open(os.path.join(RESULTS, "minhash_pairs.json"), "w") as handle:
        json.dump(pairs, handle)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sweep = sub.add_parser("sweep")
    sweep.add_argument("--datasets", nargs="+", default=list(policy_mod.DATASETS))
    sweep.add_argument("--data-dir", default=DATA,
                       help="a directory of generated datasets (e.g. another seed) to test generalisation")
    sweep.add_argument("--tag", default="", help="suffix for the output files")
    sweep.set_defaults(func=cmd_sweep)
    replay = sub.add_parser("replay")
    replay.add_argument("--datasets", nargs="+", default=list(policy_mod.CORPUS))
    replay.add_argument("--data-dir", default=DATA)
    replay.add_argument("--tag", default="")
    replay.set_defaults(func=cmd_replay)
    sub.add_parser("pairs").set_defaults(func=cmd_pairs)
    trace = sub.add_parser("trace")
    trace.add_argument("run_dir", nargs="?", default=os.path.join(os.path.dirname(ROOT), "results", "runs"))
    trace.set_defaults(func=cmd_trace)
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
