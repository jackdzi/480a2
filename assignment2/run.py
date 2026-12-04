"""Run the agent on a dataset's incoming tasks under one of the four configurations.

    python3 -m assignment2.run --config baseline --datasets tickets hosts --limit 5
    python3 -m assignment2.run --config combined            # every default dataset, all tasks

Configurations: baseline (no MinHash), task (task-level reuse), content
(content-level reuse), combined (both). Everything else is identical: the
model, the prompt, the tools, the turn limit and the task order (`seq`).

For each task the runner times the whole decision: the reuse lookup, building
the working directory, the agent, and the content layer inside it. The answer
is graded with the dataset's own verify.py; a task's answer is indexed for
later reuse only after it passes. One JSON line per task goes to
results/runs/<config>-<dataset>.jsonl (one writer per file, so datasets can run in
parallel processes); a rerun skips tasks already recorded there.
"""

import argparse
import glob
import importlib.util
import json
import os
import shutil
import sys
import time

from . import content, policy

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "datasets")
OUT = os.path.join(os.path.dirname(ROOT), "results", "runs")
CONFIGS = {"baseline": (False, False), "task": (True, False),
           "content": (False, True), "combined": (True, True)}
DEFAULT_DATASETS = ["tickets", "docs", "configs", "hosts", "code", "threads", "revisions", "logs"]
MODEL = "gemini-3.5-flash-lite"
MAX_TURNS = 40
PROMPT = ("Your task is in task.json. Follow INSTRUCTIONS.md in this directory exactly and write "
          "your answer to answer.json in the format it specifies.")


def load_verifier(dataset):
    spec = importlib.util.spec_from_file_location("verify_%s" % dataset,
                                                  os.path.join(DATA, dataset, "verify.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_workdir(dataset, task, path):
    """What the agent may see: INSTRUCTIONS.md, history.jsonl, any reference file, task.json,
    and (corpus datasets) the files of the task's own scenario."""
    env = os.path.join(DATA, dataset, "env")
    if os.path.exists(path):
        shutil.rmtree(path)
    os.makedirs(path)
    for name in os.listdir(env):
        if name not in ("incoming", "scenarios") and os.path.isfile(os.path.join(env, name)):
            shutil.copy(os.path.join(env, name), path)
    with open(os.path.join(path, "task.json"), "w", encoding="utf-8") as handle:
        json.dump(task, handle, indent=2)
    scenarios = os.path.join(env, "scenarios")
    if os.path.isdir(scenarios):
        wanted = policy.norm_code(task.get("scenario"))
        match = [d for d in os.listdir(scenarios) if policy.norm_code(d) == wanted]
        if match:
            shutil.copytree(os.path.join(scenarios, match[0]), path, dirs_exist_ok=True)


def run_agent(workdir, model, use_content):
    """Run Spartacus once; returns (metrics, content layer or None)."""
    from spartacus import Harness  # imported late so --help works without it on the path
    counts = {"requests": 0, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0}

    def on_event(kind, payload):
        if kind == "assistant":
            counts["requests"] += 1
            usage = payload.get("usage") or {}
            counts["input_tokens"] += usage.get("input", 0)
            counts["output_tokens"] += usage.get("output", 0)
        elif kind == "tool_start":
            counts["tool_calls"] += 1

    layer = content.ContentReuse() if use_content else None
    extra = content.reuse_tools(workdir, layer) if layer else None
    agent = Harness(workdir, model=model, extra_tools=extra, on_event=on_event,
                    max_turns=MAX_TURNS, enable_subagents=False)
    error = None
    try:
        agent.run(PROMPT)
    except Exception as exc:  # an API failure is recorded, not fatal to the run
        error = "%s: %s" % (type(exc).__name__, exc)
    counts["error"] = error
    return counts, layer


def read_answer(workdir):
    try:
        with open(os.path.join(workdir, "answer.json"), encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def run_dataset(dataset, config, model, limit, out_path, work_root):
    use_task, use_content = CONFIGS[config]
    verifier = load_verifier(dataset)
    done = {}  # tid -> recorded row, so a rerun resumes instead of repeating paid work
    if os.path.exists(out_path):
        with open(out_path, encoding="utf-8") as handle:
            done = {r["tid"]: r for r in map(json.loads, handle)
                    if r["dataset"] == dataset and r.get("error") is None}
    tasks = []
    for path in glob.glob(os.path.join(DATA, dataset, "env", "incoming", "*.json")):
        with open(path, encoding="utf-8") as handle:
            tasks.append(json.load(handle))
    tasks.sort(key=lambda t: t["seq"])
    tasks = tasks[:limit] if limit else tasks
    pol = policy.ReusePolicy(dataset, os.path.join(DATA, dataset, "env")) if use_task else None
    for task in tasks:
        if task["tid"] in done:
            if pol and done[task["tid"]]["passed"]:
                pol.add_verified(task, done[task["tid"]]["answer"])
            continue
        start = time.perf_counter()
        row = {"dataset": dataset, "tid": task["tid"], "seq": task["seq"], "config": config,
               "model": model, "reused": False, "match": None, "similarity": None,
               "requests": 0, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0,
               "policy_seconds": 0.0, "content_seconds": 0.0, "error": None}
        decision = pol.decide(task) if pol else None
        if decision:
            row["policy_seconds"] = decision.seconds
        if decision and decision.reuse:
            answer = decision.answer
            row.update(reused=True, match=decision.match, similarity=round(decision.similarity, 3))
        else:
            workdir = os.path.join(work_root, config, dataset, task["tid"])
            make_workdir(dataset, task, workdir)
            counts, layer = run_agent(workdir, model, use_content)
            row.update(counts)
            if layer:
                summary = layer.summary()
                row.update(content_seconds=summary["seconds"], content_modes=summary["modes"],
                           content_original_chars=summary["original_chars"],
                           content_sent_chars=summary["sent_chars"])
            answer = read_answer(workdir)
        row["seconds"] = time.perf_counter() - start
        checks = verifier.grade(task["tid"], answer)
        row["passed"] = all(ok for ok, _ in checks.values())
        row["failed_checks"] = [k for k, (ok, _) in checks.items() if not ok]
        row["answer"] = answer
        if pol and row["passed"]:
            pol.add_verified(task, answer)  # only verified answers are ever reused
        with open(out_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
        print("%-9s %-8s %s %s req=%-2d tools=%-2d in_tok=%-6d %.1fs%s" % (
            config, dataset, task["tid"], "PASS" if row["passed"] else "FAIL", row["requests"],
            row["tool_calls"], row["input_tokens"], row["seconds"],
            " (reused %s)" % row["match"] if row["reused"] else (" ERROR " + row["error"] if row["error"] else "")))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", choices=sorted(CONFIGS), required=True)
    parser.add_argument("--datasets", nargs="+", default=DEFAULT_DATASETS, choices=policy.DATASETS)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--limit", type=int, default=0, help="first N tasks (by seq) per dataset; 0 = all")
    parser.add_argument("--out", default=OUT)
    args = parser.parse_args(argv)
    content._spartacus_tools()  # puts Spartacus on sys.path (SPARTACUS_HOME or ../Spartacus)
    os.makedirs(args.out, exist_ok=True)
    for dataset in args.datasets:
        run_dataset(dataset, args.config, args.model, args.limit,
                    os.path.join(args.out, "%s-%s.jsonl" % (args.config, dataset)),
                    os.path.join(args.out, "work"))


if __name__ == "__main__":
    sys.exit(main())
