"""Task-level reuse: answer an incoming task from a verified earlier one, or run the agent.

Similarity alone cannot decide reuse: a hard negative (one field or status word
flipped) is often *more* similar to its twin than a paraphrased duplicate is to
its source. So the stored answer is reused only when all three hold:

1. Retrieval: MinHash + LSH over the task text proposes the candidate, or the
   key index does (LSH misses paraphrases, which share few shingles).
2. Validation: the candidate has the same identity key, built from the fields
   that the dataset's INSTRUCTIONS.md says decide identity (see `Rules.key`).
3. Similarity: the estimated Jaccard reaches the dataset's threshold.

Otherwise the agent runs. Nothing here reads `hidden/`: the rules come from the
task, the dataset's `env/` files and answers that passed the verifier.
"""

import json
import os
import re
import time
from dataclasses import dataclass

from . import minhash

CORPUS = ("hosts", "configs", "code", "threads", "revisions", "logs")
DATASETS = ("tickets", "bugs", "docs", "citations") + CORPUS

# Lowest estimated Jaccard at which a validated candidate is reused: the highest
# value that loses no duplicate on the provided data and on two regenerated seeds
# (`python3 -m assignment2.offline sweep`). Validation, not the threshold, keeps
# reuse correct: no threshold produced a wrong reuse in the sweep.
DEFAULT_THRESHOLDS = {"tickets": 0.1, "bugs": 0.25, "docs": 0.15, "citations": 0.05,
                      "hosts": 0.05, "configs": 0.1, "code": 0.0,
                      "threads": 0.05, "revisions": 0.05, "logs": 0.1}
# Tickets and bugs whose text mentions none of the guide's cue phrases: the fields
# are "necessary, not sufficient", so only a near-copy is reused. (A cue flip sits
# near Jaccard 0.5; copies, reformats and reorders at 0.75-1.0.)
NO_CUE_THRESHOLD = 0.9


# --- normalisation, as each dataset's INSTRUCTIONS.md describes it -------------------
def norm_text(text):
    return " ".join(re.findall(r"[a-z0-9]+", str(text).lower()))


def norm_code(code):
    """'E-1042' and 'e1042' are the same code; so are 'FLT-1646' and 'flt1646'."""
    return re.sub(r"[^a-z0-9]", "", str(code).lower())


def norm_frame(frame):
    frame = str(frame).strip().lower()
    frame = re.sub(r"\.py::", ".", frame).replace("/", ".").replace("::", ".")
    return re.sub(r":\d+$", "", frame)


def norm_series(version):
    match = re.search(r"(\d+)\.(\d+)", str(version))
    return "%s.%s" % match.groups() if match else norm_text(version)


def norm_doi(doi):
    doi = str(doi or "").strip().lower()
    doi = re.sub(r"^(https?://)?(dx\.)?doi\.org/", "", doi)
    return re.sub(r"^doi:\s*", "", doi).rstrip(". ")


def norm_author(name):
    if norm_text(name) == "et al":
        return ("et al", "")
    name = str(name).strip()
    if "," in name:
        surname, given = [part.strip() for part in name.split(",", 1)]
    else:
        parts = name.split()
        surname, given = (parts[-1], " ".join(parts[:-1])) if len(parts) > 1 else (name, "")
    return (norm_text(surname), norm_text(given)[:1])


def is_null(value):
    return value is None or str(value).strip().lower() in ("", "null", "none", "n/a")


def contains_phrase(norm_haystack, phrase):
    """Whole-word phrase match on normalised text."""
    needle = norm_text(phrase)
    return bool(needle) and re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(needle),
                                      norm_haystack) is not None


# --- reading INSTRUCTIONS.md ------------------------------------------------------------
def parse_cue_guide(instructions):
    """{code: [cue phrase, ...]} from '**Block** (codes)' headings and '- story mentions *cue*'
    lines (tickets). Without parentheses the bold name is the key (bugs: the exception)."""
    guide, current = {}, []
    for line in instructions.splitlines():
        head = re.match(r"\*\*(.+?)\*\*\s*(?:\((.+)\))?\s*$", line.strip())
        if head:
            current = []
            for name in (head.group(2).split(",") if head.group(2) else [head.group(1)]):
                guide[norm_code(name)] = current
            continue
        cue = re.match(r"-\s*story mentions \*(.+?)\*", line.strip())
        if cue:
            current.append(cue.group(1))
    return guide


def parse_status_words(instructions):
    """{category: [status word, ...]} from '- `category`: ... Status words: a, b.' lines (docs)."""
    table = {}
    for match in re.finditer(r"-\s*`([a-z-]+)`:.*?Status words:\s*(.+?)\.?\s*$", instructions, re.M):
        table[match.group(1)] = [w.strip() for w in match.group(2).split(",")
                                 if w.strip() and "(none)" not in w]
    return table


def status_pattern(phrase):
    """A regex for a status phrase in any inflection: 'approved' matches 'approv[a-z]*'."""
    words = norm_text(phrase).split()
    last = words[-1]
    for suffix in ("ing", "ed", "es", "e", "s"):
        if last.endswith(suffix) and len(last) - len(suffix) >= 4:
            last = last[:-len(suffix)]
            break
    body = "".join(re.escape(w) + r"\s+" for w in words[:-1])
    return re.compile(r"(?<![a-z0-9])%s%s[a-z]*" % (body, re.escape(last)))


# --- per-dataset rules ------------------------------------------------------------------
TEXT_FIELDS = {"bugs": ("title", "body", "stacktrace"), "docs": ("title", "body"),
               "citations": ("raw",)}  # every other dataset: subject and body
DOC_ID = re.compile(r"\b(CHG|INC|POL)-\d{3,4}\b|\bREL-\d+\.\d+\b", re.I)
DOC_FAMILY = {"CHG": "change", "INC": "incident", "POL": "policy"}


class Rules:
    """For one dataset: the text to shingle, the identity key, and history answers."""

    def __init__(self, dataset, env_dir):
        self.dataset = dataset
        with open(os.path.join(env_dir, "INSTRUCTIONS.md"), encoding="utf-8") as handle:
            instructions = handle.read()
        self.cues = parse_cue_guide(instructions) if dataset in ("tickets", "bugs") else {}
        self.status = {cat: [status_pattern(w) for w in words]
                       for cat, words in parse_status_words(instructions).items()}
        self.venues = {}  # citations: every venue alias -> one canonical name
        db_path = os.path.join(env_dir, "db.json")
        if dataset == "citations" and os.path.exists(db_path):
            with open(db_path, encoding="utf-8") as handle:
                for venue in json.load(handle).get("venues", []):
                    canonical = norm_text((venue.get("abbrev") or [venue["name"]])[0])
                    for alias in [venue["name"]] + list(venue.get("abbrev", [])):
                        self.venues[norm_text(alias)] = canonical

    def text(self, record):
        fields = TEXT_FIELDS.get(self.dataset, ("subject", "body"))
        return "\n".join(str(record.get(f, "")) for f in fields)

    def key(self, record):
        """The identity key, or None when identity cannot be established (then no reuse)."""
        d, get = self.dataset, record.get
        if d == "tickets":
            code = norm_code(get("error_code"))
            return (norm_text(get("product")), code, norm_text(get("platform")), self._cue(record, code))
        if d == "bugs":
            exception = norm_code(str(get("exception", "")).split(".")[-1])
            return (exception, norm_frame(get("top_frame")), norm_series(get("version")),
                    self._cue(record, exception))
        if d == "docs":
            return self._doc_key(record)
        if d == "citations":
            return self._citation_key(get("citation"))
        return (norm_code(get("scenario")), norm_text(get("kind")),
                "" if is_null(get("target")) else norm_text(get("target")))

    def needs_near_copy(self, key):
        """Tickets/bugs whose text mentions no cue phrase: the fields alone are not enough."""
        return self.dataset in ("tickets", "bugs") and not key[-1]

    def _cue(self, record, code):
        """The guide's cue phrases for this code that the text mentions."""
        text = norm_text(self.text(record))
        return tuple(sorted(c for c in self.cues.get(code, []) if contains_phrase(text, c)))

    def _doc_key(self, record):
        """(identifier, status class); None if the memo matches no class or several."""
        found = DOC_ID.search(str(record.get("title", "")))
        if not found:
            return None
        ident = found.group(0).upper()
        if ident.startswith("REL"):
            return (ident, "release-notes")
        body = norm_text(record.get("body", ""))
        classes = {cat for cat, patterns in self.status.items()
                   if cat.startswith(DOC_FAMILY[ident[:3]]) and any(p.search(body) for p in patterns)}
        return (ident, classes.pop()) if len(classes) == 1 else None

    def _citation_key(self, citation):
        if not isinstance(citation, dict):
            return None
        venue = norm_text(citation.get("venue", ""))
        return (norm_doi(citation.get("doi")), norm_text(citation.get("title", "")),
                tuple(norm_author(a) for a in citation.get("authors") or []),
                self.venues.get(venue, venue), str(citation.get("year", "")).strip())

    def history_answer(self, record):
        d = self.dataset
        if d == "tickets":
            return {"resolution_id": record["resolution_id"]}
        if d == "bugs":
            return {"component": record["component"], "root_cause": record["root_cause"]}
        if d == "docs":
            return {"category": record["category"], "duplicate_of": record["hid"]}
        if d == "citations":
            return dict(record["verdict"])
        return dict(record["answer"])


# --- the policy -------------------------------------------------------------------------
@dataclass
class Decision:
    reuse: bool
    answer: dict = None
    match: str = None          # id of the reused record
    similarity: float = 0.0    # estimated Jaccard of the reused (or best too-dissimilar) candidate
    reason: str = ""
    candidates: int = 0
    seconds: float = 0.0


class ReusePolicy:
    """`decide` before running the agent; `add_verified` after its answer passes."""

    def __init__(self, dataset, env_dir, threshold=None, bands=32, rows=4,
                 use_key_index=True, validate=True, seed=580):
        self.rules = Rules(dataset, env_dir)
        self.threshold = DEFAULT_THRESHOLDS[dataset] if threshold is None else threshold
        self.use_key_index = use_key_index
        self.validate = validate  # False: similarity alone decides (the ablation in the report)
        self.hasher = minhash.MinHasher(seed=seed)
        self.lsh = minhash.LSHIndex(bands=bands, rows=rows)
        self.entries = {}  # record id -> (key, answer)
        self.by_key = {}   # key -> [record id]
        with open(os.path.join(env_dir, "history.jsonl"), encoding="utf-8") as handle:
            for record in map(json.loads, filter(str.strip, handle)):
                self._add(record["hid"], record, self.rules.history_answer(record))

    def _add(self, record_id, record, answer):
        key = self.rules.key(record)
        self.entries[record_id] = (key, answer)
        self.lsh.add(record_id, self.hasher.text_signature(self.rules.text(record)))
        if key is not None:
            self.by_key.setdefault(key, []).append(record_id)

    def add_verified(self, task, answer):
        """Index a task whose answer passed the verifier, so later duplicates of it are found."""
        if task["tid"] not in self.entries:
            self._add(task["tid"], task, dict(answer))

    def decide(self, task):
        start = time.perf_counter()
        sig = self.hasher.text_signature(self.rules.text(task))
        key = self.rules.key(task)
        pool = self.lsh.candidates(sig)
        if self.use_key_index and key is not None:
            pool |= set(self.by_key.get(key, ()))
        ranked = sorted(((minhash.estimate(sig, self.lsh.signatures[c]), c) for c in pool),
                        key=lambda pair: (-pair[0], pair[1]))
        decision = self._choose(key, ranked)
        decision.candidates = len(ranked)
        decision.seconds = time.perf_counter() - start
        return decision

    def _choose(self, key, ranked):
        if not self.validate:
            if ranked and ranked[0][0] >= self.threshold:
                sim, cand = ranked[0]
                return Decision(True, dict(self.entries[cand][1]), cand, sim,
                                "similarity %.2f (no validation)" % sim)
            return Decision(False, reason="no candidate above threshold")
        if key is None:
            return Decision(False, reason="no identity key (fields unreadable or ambiguous)")
        need = self.threshold
        if self.rules.needs_near_copy(key):
            need = max(need, NO_CUE_THRESHOLD)
        best_rejected = 0.0
        for sim, cand in ranked:
            cand_key, answer = self.entries[cand]
            if cand_key != key:
                continue
            if sim >= need:
                return Decision(True, dict(answer), cand, sim, "same key, similarity %.2f" % sim)
            best_rejected = max(best_rejected, sim)
        return Decision(False, similarity=best_rejected, reason="no validated candidate")
