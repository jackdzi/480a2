# MinHash for Efficient Agent Trajectories — Report

**Summary** (370 tasks, 8 datasets, `gemini-3.5-flash-lite`):

| | accuracy | tool calls | model requests | input tokens (path-matched) | wrong reuses |
|---|---|---|---|---|---|
| baseline | 95.9 % | 4,055 | 4,413 | 30.1M | — |
| task reuse | 95.4 % | −36 % | −36 % | −39.1 % | **0** of 139 |
| content reuse | 95.1 % | −2 % | −2 % | −3.1 % | — |
| combined | 97.0 % | −37 % | −37 % | −41.1 % | **0** of 141 |

No accuracy difference is statistically significant (§4). Task reuse is where the savings are; content
reuse is lossless but saves little on the agent's real paths.

## 1. Setup

- **Harness:** Spartacus at commit `711db62`, unmodified. Task reuse runs before `Harness.run()`;
  content reuse replaces the `read_file`, `bash` and `grep` tools through `Harness(extra_tools=...)`.
- **Fixed across all four configurations:** model `gemini-3.5-flash-lite` (Spartacus's temperature 0.4),
  the prompt (`assignment2/run.py:PROMPT`), the tools, a 40-turn limit, no sub-agents, tasks in `seq` order.
- **Datasets (8):** tickets, docs, configs, hosts, code, threads, revisions, logs.
  We left out **citations** (about 180K input tokens per task; its lesson, that a citation-style change
  defeats shingles, is covered by the offline sweep) and **bugs** (decided by its fields alone, like tickets).
  **logs** is kept as the control for content reuse.

## 2. Implementation

The three required files are `assignment2/minhash.py`, `policy.py` and `content.py` (standard library only).
Supporting scripts: `run.py` (agent runs), `offline.py` (experiments without model calls), `analyze.py`,
`plots.py`, and `test_reuse.py` (18 unit tests).

### 2.1 MinHash and LSH (`minhash.py`)

- **Shingles:** lower-cased alphanumeric words, 3 per shingle.
- **Signature:** 128 hash functions; each shingle gets one seeded SHAKE-128 digest cut into 128 32-bit
  values, and component *i* is the minimum of the *i*-th value over the shingles. The share of agreeing
  components estimates the Jaccard similarity.
- **Accuracy:** over 10,294 pairs of task texts with Jaccard ≥ 0.1, the estimate's mean error is −0.0001
  and its standard deviation 0.032, within the theoretical 0.044 for 128 components
  (`plots/minhash_accuracy.png`).
- **LSH:** 32 bands × 4 rows. A pair with Jaccard *s* becomes a candidate with probability
  1 − (1 − s⁴)³², steepest near 0.42. A lookup takes 1–4 ms.

![LSH S-curves](plots/lsh_s_curves.png)

### 2.2 Task-level reuse (`policy.py`)

On every dataset, **hard negatives are usually more similar to their twin than paraphrased duplicates
are to their source** (hard negatives 0.41–0.95, paraphrases 0.07–0.39), so similarity cannot decide
reuse alone. A stored answer is reused only if all three hold:

1. **Retrieval:** LSH proposes candidates; an index on the identity key adds those LSH misses
   (paraphrases share few shingles).
2. **Validation:** the candidate has the same **identity key**, built from the fields the dataset's
   `INSTRUCTIONS.md` says decide identity, after normalisation:
   - **tickets:** product, error code (`E-1042` = `e1042`), platform, and the guide's *cue phrases* for
     that code that the text mentions (parsed from `INSTRUCTIONS.md`);
   - **docs:** the identifier (`CHG-4412`) and the status class, from the status words listed in
     `INSTRUCTIONS.md` in any inflection; an ambiguous memo gets no key;
   - **corpus datasets:** scenario (`FLT1646` = `FLT-1646`), kind and target.
3. **Similarity:** the estimated Jaccard reaches a per-dataset threshold: the highest value that loses no
   duplicate on the provided data and on two regenerated copies of every dataset (seeds 1001 and 2002, our
   stand-in for held-out tasks). A ticket with no detected cue needs ≥ 0.9 (a near-copy).

Otherwise the agent runs, and its answer is **indexed only after `verify.py` passes**. Nothing reads
`hidden/`; the labels are used only by `offline.py` to grade decisions.

### 2.3 Content-level reuse (`content.py`)

Each tool result is re-sent with every later model request. A `ContentReuse` object per task rewrites
`read_file`, `bash` and `grep` results in one of three lossless ways:

| mode | found by | the model gets |
|---|---|---|
| exact repeat | SHA-256 | `[reuse] Identical to the earlier result of <file>` |
| near duplicate | MinHash + LSH over whole results | an exact unified diff against the most similar earlier result |
| repeated block | MinHash + LSH over 8-line chunks | each run of ≥ 4 lines repeating earlier lines verbatim becomes one reference line |

Repeated blocks matter most in practice: the agent often loops `grep` over all near-duplicate files in
one `bash` call, so the repetition is inside one result (a real hosts result, 3,868 → 1,720 characters):

```
1      === inventory/worker-01.txt ===
2-17   [reuse] 16 lines: lines 17-32 of inventory/worker-01.txt (shown earlier)
18     === inventory/worker-02.txt ===
19-34  [reuse] 16 lines: lines 17-32 of inventory/worker-01.txt (shown earlier)
```

**Safety:** numbers are masked only to *find* similar text; lines are always compared exactly, so a
changed value stays literal. References point only at lines the model saw literally and numbered. The
rewritten text is parsed back and must rebuild the original byte for byte, and must be at most 60 % of
its length. Otherwise the original output is returned.

## 3. Offline experiments (no model calls)

### 3.1 Task reuse vs threshold

Tasks are processed in order; those not reused are answered by a simulated perfect agent so they can be
indexed.

![Threshold sweep](plots/threshold_sweep.png)

| 8 datasets × 3 seeds (444 duplicates) | 0.1 | 0.3 | 0.5 | 0.7 | 0.9 |
|---|---|---|---|---|---|
| MinHash + validation: correct / **wrong** reuses | 424 / **0** | 349 / **0** | 324 / **0** | 282 / **0** | 202 / **0** |
| similarity alone: correct / **wrong** reuses | 389 / **449** | 375 / **405** | 341 / **299** | 288 / **151** | 202 / **34** |

- At the chosen thresholds: 142/148 duplicates reused on the provided data (143 and 144 on the
  regenerated seeds), **no wrong reuse**. All misses are tickets with no detected cue below 0.9.
- Similarity alone at the same thresholds makes 153 wrong reuses. Without the key index, recall falls
  from 142 to 113.

### 3.2 Content reuse: upper bound

Every file of every scenario read once, in order, with Spartacus's `read_file`:

| dataset | characters saved | input tokens saved over the task | processing per scenario |
|---|---|---|---|
| code | 64.0 % | 47.8 % | ~0.3 s |
| revisions | 52.4 % | 28.6 % | ~0.2 s |
| hosts | 52.1 % | 28.1 % | ~0.2 s |
| configs | 51.1 % | 25.9 % | ~0.2 s |
| threads | 10.5 % | 4.4 % | ~0.4 s |
| logs | 0.0 % (every fold declined) | 0.0 % | ~0.3 s |

Zero round-trip failures, and every answer-critical line is shown literally or identical to the line it
cites.

## 4. Live experiments

All 370 incoming tasks per configuration, the four configurations side by side. Accuracy is the share of
tasks whose `answer.json` passes every check of `verify.py` (reused answers are graded the same way).
Time includes the reuse lookup, building the working directory and content processing.

**Path-matched tokens.** At temperature 0.4 two runs of the same task can differ by 2× in tokens, more
than the effects measured. So token savings are also computed on **identical paths**: content reuse is
replayed on each baseline run's logged tool outputs (a result shortened by *d* tokens saves *d* × the
number of later requests), and a reused task saves exactly what its baseline run cost.

| configuration | accuracy | tool calls | requests | input tokens (live) | time, runs capped at 60 s | reused | wrong reuses |
|---|---|---|---|---|---|---|---|
| baseline | 95.9 % (355) | 4,055 | 4,413 | 30.1M | 4,368 s | 0 | 0 |
| task reuse | 95.4 % (353) | 2,597 | 2,828 | 20.4M | 2,680 s (−39 %) | 139 | **0** |
| content reuse | 95.1 % (352) | 3,971 | 4,339 | 29.5M | 4,012 s (−8 %) | 0 | 0 |
| combined | 97.0 % (359) | 2,541 | 2,770 | 19.7M | 2,691 s (−38 %) | 141 | **0** |

Six baseline runs stalled on network retries (up to 609 s), hence the 60 s cap; raw totals are 5,558 s,
2,756 s, 4,641 s and 2,708 s.

- **Accuracy, task by task:** an exact sign test on the tasks where a configuration and baseline disagree
  gives p = 0.84 (task), 0.68 (content) and 0.50 (combined): no significant difference. All 139 reused
  answers pass, including 4 tasks the baseline agent *failed*; every task that passed only in baseline was
  an agent run in the other configuration.
- **The model handles `[reuse]` text:** of 391 folded results, the agent re-ran the same call right after
  only 18 (5 %).

| path-matched tokens saved | tickets | docs | configs | hosts | code | threads | revisions | logs | **total** |
|---|---|---|---|---|---|---|---|---|---|
| content reuse | 1.4 % | 1.7 % | 5.2 % | 0.3 % | 6.0 % | 1.6 % | 6.3 % | 3.8 % | **3.1 %** |
| task reuse | 18.2 % | 49.4 % | 36.0 % | 45.2 % | 44.0 % | 42.4 % | 47.6 % | 43.1 % | **39.1 %** |
| combined | 19.4 % | 51.0 % | 39.9 % | 45.3 % | 48.1 % | 43.2 % | 51.1 % | 43.6 % | **41.1 %** |

![Path-matched token savings](plots/live_token_savings.png)

![Accuracy vs token savings](plots/live_accuracy_vs_tokens.png)

**Overhead vs savings.** A task-reuse lookup costs ~2 ms (0.75 s for all 370 tasks) and each reuse saves
11.8 s of agent time on average. Content processing costs 358 ms per task (~4 % of a median 8.1 s run;
750 ms on docs, which hashes a 28K-character `history.jsonl` each time it's read), and the median agent
run did not get faster.

![Overhead vs time saved](plots/live_overhead_vs_saved.png)

**Why content savings are small live.** Only ~18 % of baseline input tokens are tool output that can
repeat within a task; the rest is the system prompt and tool definitions (35.5 %), `history.jsonl`
(22.4 %) and `INSTRUCTIONS.md` (16.6 %), each seen once per task. Live, 225 of 2,979 results were
folded and 159 declined for insufficient savings.

![Content reuse: upper bound vs real paths](plots/content_savings.png)

## 5. Discussion

**Q1. When is task reuse beneficial?**
When requests repeat and the answer depends only on the request, so a verified answer to an equivalent
request is still correct. The best fit is datasets whose identity is fully visible in structured fields
(docs and the six corpus datasets). There a confirmed duplicate **eliminates the agent run entirely**: a
~2 ms lookup replaces it, with no model requests, tool calls or tokens. That is safe only when validation
shows the match is the same item. The gain grows with duplicate frequency and run cost: docs saves 49 %
(24 of 60 tasks reused, ~130K tokens each), tickets only 18 %, because about a fifth of its duplicates
have no visible cue and are not near-copies, so the agent runs. We reused 139 of the 148 duplicates
(ceiling 40 % of runs), all correctly.

**Q2. Is high similarity sufficient for safe reuse?** No. docs T-762104 shares an estimated 91 % of its
shingles with H-de0099, but INC-9696 is `resolved` in one and `ongoing` in the other, so the categories
differ. hosts T-45d76f is 94 % similar to H-219cd0 but asks about another scenario (FLT-1684 vs
FLT-1152). Our method rejects both because the identity key differs (status class; scenario). For
tickets, where matching fields are explicitly not sufficient, the cue phrases do the same job (T-c24ed9:
*password reset* vs *clock*). Similarity alone still makes 34 wrong reuses at threshold 0.9.

**Q3. How does the threshold affect performance?** Without validation, a lower threshold finds more
duplicates and many more hard negatives (449 wrong at 0.1). No threshold separates them, because
paraphrases sit *below* hard negatives. With validation the threshold no longer affects correctness
(0 wrong at every value) and only trades recall for margin: 424 correct at 0.1, 202 at 0.9. **One
threshold does not fit every dataset:** tickets needs 0.9 when no cue is visible, code needs 0 (one
regenerated paraphrase shares under 5 % of its shingles with its source), docs tolerates 0.15.

**Q4. When is content-level reuse effective?** When the agent reads near-identical text in one task and
the exact difference is short: **code**, revisions, configs and hosts save 26–48 % of input tokens when
every file is read, and code and revisions save ~6 % on real paths. It helps less on **hosts** live
(0.3 %), because the agent answers with one targeted `grep` instead of reading files. **logs** gets no
near-duplicate folds at all: its files look alike once numbers are masked (Jaccard 0.96–1.0), but every
line has a different timestamp, so exact diffs are as long as the file and are declined. On record
datasets (tickets, docs) there is little repeated tool output, and the overhead (750 ms per task on docs)
outweighs the 1.7 % saved.

**Q5. Which optimization is more valuable?** Task-level reuse, by far, on these datasets:

| | task reuse | content reuse |
|---|---|---|
| correctness | 0 wrong reuses; 95.4 % vs 95.9 % (noise) | lossless by construction; 95.1 % (noise) |
| input tokens (path-matched) | −39.1 % | −3.1 % |
| tool calls | −36 % | −2 % (it does not remove calls) |
| completion time | −39 % | median run unchanged; +358 ms per task |

Combining them adds 2 points (41.1 % vs 39.1 %). **Prefer task reuse** when requests repeat and a
reliable identity key exists. **Prefer content reuse** when every request is new but reads many
near-identical files, such as a config or fleet audit that opens every file.

**Q6. What are the limitations of MinHash for agents?**
- **Lexical similarity is not task equivalence.** A one-word status change keeps Jaccard near 0.9 while
  the answer changes; a paraphrase can drop it below 0.1 while the answer stays. Correctness has to come
  from validation, not from MinHash.
- **Overhead can exceed savings.** On docs the content layer spends 750 ms per task to save 1.7 % of
  tokens; on logs it hashes and diffs every result, then declines every fold.
- **Similar-looking is not compressible.** Masked-number MinHash calls two log files near-identical, yet
  their exact difference touches every line.
- **Improvement:** weight or drop shingles by whether they decide the answer, e.g. mask what the
  instructions call irrelevant (names, dates, sign-offs) before shingling. Paraphrases would become more
  similar without hard negatives becoming more similar.

## 6. Reproducing

```sh
git clone https://github.com/sahiljoshi515/Spartacus ../Spartacus     # commit 711db62, or set SPARTACUS_HOME
echo 'GEMINI_API_KEY=...' > ~/.config/spartacus/env && chmod 600 ~/.config/spartacus/env

python3 -m unittest assignment2.test_reuse                  # 18 tests, no model calls

# offline (§2.1, §3): deterministic, no model calls
python3 -m assignment2.offline pairs                        # MinHash accuracy
python3 -m assignment2.offline sweep                        # threshold sweep, provided data
for s in 1001 2002; do for d in tickets bugs docs citations hosts configs code threads revisions logs; do
  python3 assignment2/datasets/$d/generate.py --seed $s --out heldout/s$s/$d
  cp assignment2/datasets/$d/verify.py heldout/s$s/$d/
done; python3 -m assignment2.offline sweep --data-dir heldout/s$s --tag _s$s; done
python3 -m assignment2.offline replay                       # content reuse upper bound

# live (§4): the four configurations, 4 processes in parallel
for c in baseline task content combined; do for d in tickets docs configs hosts code threads revisions logs; do
  echo "$c $d"; done; done | xargs -P 4 -n 2 sh -c 'python3 -m assignment2.run --config $0 --datasets $1'
python3 -m assignment2.analyze results/runs                 # results table
python3 -m assignment2.offline trace results/runs           # path-matched savings

python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m assignment2.plots                       # every figure in plots/
```

**Seeds:** MinHash seed 580 (fixed in the code); the datasets as provided; regenerated copies with seeds
1001 and 2002. The offline results are identical across runs and Python hash seeds, apart from timings.
The live runs are not bit-reproducible because the model samples at temperature 0.4. The recorded runs
are in `results/runs/` (with the agent session logs under `results/runs/work/`), so `analyze`, `trace`
and `plots` reproduce every table and figure from them.
