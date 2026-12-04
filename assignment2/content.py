"""Content-level reuse: shorten tool outputs that repeat what the agent has already seen.

Every tool result stays in the conversation and is re-sent with every later model
request. One `ContentReuse` per task rewrites each result in one of three lossless ways:

* exact repeat   -- the same text was returned before: one line pointing at it;
* near duplicate -- MinHash + LSH finds the most similar earlier result: an exact
                    unified diff against it;
* repeated block -- MinHash + LSH over 8-line chunks finds where similar lines were
                    shown (earlier, or higher up in this result): each run of >= 4
                    lines repeating them verbatim (or "> "-quoted) becomes one
                    reference line. A raw result that gets folded is shown numbered.

A rewrite is used only if it cites lines the model saw literally and numbered,
parses back to the original byte for byte, and is at most `max_ratio` of its
length; otherwise the original is returned. Numbers are masked only to *find*
similar text, never when comparing lines, so no value can disappear.
"""

import difflib
import hashlib
import os
import re
import sys
import time
from dataclasses import dataclass, field

from . import minhash

TAG = "[reuse]"
CHUNK = 8  # lines per chunk for the block-level MinHash
NUMBERS_ADDED = TAG + " Line numbers added; each [reuse] line stands for the lines it names."
SELF = -1  # reference to lines higher up in the result being processed
_NUMBERED = re.compile(r"^(\d+)\t(.*)$")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@$")
_BLOCK = re.compile(r"^(\d+)-(\d+)\t\[reuse\] (\d+) lines: lines (\d+)-(\d+) "
                    r"(?:of (.+) \(shown earlier\)|above)(, each prefixed with \"> \")?$")
_SAME = re.compile(r"^\[reuse\] Identical to the earlier result of (.+) \((\d+) lines\)\.$")
_DIFF_HEAD = TAG + " Same as the earlier result of "
_DIFF_SEP = " except for the changes below"


@dataclass
class Seen:
    """A tool result as the model saw it."""
    label: str
    lines: list
    numbered: bool                 # read_file's numbered format (else raw lines)
    full: bool                     # shown in full, unchanged
    shown_numbered: bool           # the model saw line numbers (so blocks can cite them)
    literal: set = field(default_factory=set)  # 1-based line numbers shown verbatim


# --- the two output shapes the tools produce ------------------------------------------
def split_output(text):
    """(lines, numbered): read_file's 'N<TAB>line' output is un-numbered; anything else is raw lines."""
    lines = text.split("\n")
    parsed = []
    for i, line in enumerate(lines, 1):
        match = _NUMBERED.match(line)
        if not match or int(match.group(1)) != i:
            return lines, False
        parsed.append(match.group(2))
    return parsed, bool(parsed)


def join_output(lines, numbered):
    if numbered:
        return "\n".join("%d\t%s" % (i, line) for i, line in enumerate(lines, 1))
    return "\n".join(lines)


def quote(line):
    """How an email client quotes one line ('' becomes '>')."""
    return "> " + line if line else ">"


def unquote(line):
    if line.startswith("> "):
        return line[2:]
    if line == ">":
        return ""
    return None


class ContentReuse:
    """One per task trajectory. `process(label, output)` returns what the model should see."""

    def __init__(self, threshold=0.5, block_threshold=0.5, max_ratio=0.6, min_chars=300,
                 min_block=4, bands=32, rows=4, seed=580):
        self.threshold = threshold              # whole-result estimated Jaccard to try a diff
        self.block_threshold = block_threshold  # chunk estimated Jaccard to fold from a place
        self.max_ratio = max_ratio              # rewritten / original length must not exceed this
        self.min_chars = min_chars              # shorter outputs are passed through untouched
        self.min_block = min_block              # a folded run must be at least this many lines
        self.bands, self.rows = bands, rows
        self.hasher = minhash.MinHasher(seed=seed)
        self.lsh = minhash.LSHIndex(bands=bands, rows=rows)        # whole results
        self.chunk_lsh = minhash.LSHIndex(bands=bands, rows=rows)  # (result, first line) chunks
        self.seen = []
        self.by_text = {}      # sha256 of an output shown in full -> index in self.seen
        self.line_index = {}   # literal, citable line text -> [(seen index, line number)]
        self.events = []       # (mode, original chars, sent chars, seconds) per call

    def process(self, label, output):
        """The text the model should see for this tool result."""
        start = time.perf_counter()
        output = str(output)
        lines, numbered = split_output(output)
        best, mode, kept, shown_numbered = output, "original", None, numbered
        if len(output) >= self.min_chars:
            reasons = []
            options = sorted(self._options(lines, numbered, output),
                             key=lambda o: (o[0] != "exact", len(o[1])))  # exact first, then shortest
            for name, text, literal in options:
                if len(text) > self.max_ratio * len(output):
                    reasons.append("savings")
                elif self.rebuild(text, numbered) != output:  # the round trip
                    reasons.append("round-trip")
                else:
                    best, mode, kept = text, name, literal
                    shown_numbered = numbered or name == "blocks"
                    break
            if best is output and reasons:
                mode = "declined:" + "+".join(sorted(set(reasons)))
        if best is output:
            kept = set(range(1, len(lines) + 1))
        self._remember(label, lines, numbered, best is output, shown_numbered, kept, output)
        self.events.append((mode, len(output), len(best), time.perf_counter() - start))
        return best

    def _options(self, lines, numbered, output):
        """[(mode, rewritten text, line numbers it shows literally)] worth trying."""
        options = []
        same = self.by_text.get(hashlib.sha256(output.encode("utf-8")).hexdigest())
        if same is not None and self._latest(self.seen[same].label, "full") == same:
            options.append(("exact", "%s Identical to the earlier result of %s (%d lines)."
                            % (TAG, self.seen[same].label, len(lines)), set()))
        # the most similar earlier result, if it was shown in full and is still the latest of its label
        sig = self.hasher.text_signature("\n".join(lines), mask_numbers=True)
        for sim, idx in self.lsh.query(sig):
            if sim < self.threshold:
                break
            if self.seen[idx].full and self._latest(self.seen[idx].label, "full") == idx:
                diff = self._diff(self.seen[idx], lines)
                if diff is not None:
                    options.append(("diff",) + diff)
                break
        blocks = self._blocks(lines, numbered)
        if blocks is not None:
            options.append(("blocks",) + blocks)
        return options

    # -- near duplicate: exact unified diff against a full earlier result -------
    def _diff(self, ref, lines):
        matcher = difflib.SequenceMatcher(None, ref.lines, lines, autojunk=False)
        hunks, literal = [], set()
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            hunks.append("@@ -%s +%s @@" % (_span(i1, i2), _span(j1, j2)))
            hunks.extend("-" + line for line in ref.lines[i1:i2])
            hunks.extend("+" + line for line in lines[j1:j2])
            literal.update(range(j1 + 1, j2 + 1))
        if not hunks:
            return None
        head = ("%s%s%s (a unified diff with no context lines: '-' lines are that result's, '+' lines "
                "are this one's; %d lines in all, every line not listed is identical)."
                % (_DIFF_HEAD, ref.label, _DIFF_SEP, len(lines)))
        return head + "\n" + "\n".join(hunks), literal

    # -- repeated blocks -------------------------------------------------------
    def _chunk_refs(self, lines):
        """For each 8-line chunk of this result, the places (earlier results, or SELF) holding
        a similar chunk -- the only places its lines may be folded against."""
        local = minhash.LSHIndex(bands=self.bands, rows=self.rows)
        refs = []
        for k in range(0, len(lines), CHUNK):
            sig = self.hasher.text_signature("\n".join(lines[k:k + CHUNK]), mask_numbers=True)
            places = {key[0] for s, key in self.chunk_lsh.query(sig) if s >= self.block_threshold}
            if any(s >= self.block_threshold for s, _ in local.query(sig)):
                places.add(SELF)
            refs.append(places)
            local.add(k, sig)
        return refs

    def _blocks(self, lines, numbered):
        refs = self._chunk_refs(lines)
        out, literal, local, i, folded = [], set(), {}, 0, False
        while i < len(lines):
            found = self._longest_block(lines, i, refs[i // CHUNK], local)
            if found and found[0] >= self.min_block:
                length, place, start, quoted = found
                where = "above" if place == SELF else "of %s (shown earlier)" % self.seen[place].label
                out.append("%d-%d\t%s %d lines: lines %d-%d %s%s" % (
                    i + 1, i + length, TAG, length, start, start + length - 1, where,
                    ', each prefixed with "> "' if quoted else ""))
                i += length
                folded = True
                continue
            out.append("%d\t%s" % (i + 1, lines[i]))
            literal.add(i + 1)
            if lines[i].strip():
                local.setdefault(lines[i], []).append(i + 1)
            i += 1
        if not folded:
            return None
        body = "\n".join(out)
        return (body if numbered else NUMBERS_ADDED + "\n" + body), literal

    def _longest_block(self, lines, i, places, local):
        """Longest run from line i that repeats citable lines of one place, verbatim or after
        removing one level of '> ' quoting: (length, place, first cited line, quoted)."""
        best = None
        for quoted in (False, True):
            first = unquote(lines[i]) if quoted else lines[i]
            if first is None or not first.strip():
                continue
            sources = [(idx, start) for idx, start in self.line_index.get(first, ()) if idx in places]
            if SELF in places and not quoted:
                sources += [(SELF, start) for start in local.get(first, ())]
            for place, start in sources:
                ref_lines = lines if place == SELF else self.seen[place].lines
                citable = None if place == SELF else self.seen[place].literal
                n = 0
                while i + n < len(lines) and start - 1 + n < len(ref_lines):
                    if place == SELF:
                        if start + n > i or (start + n) not in local.get(ref_lines[start - 1 + n], ()):
                            break  # only lines already shown literally above
                    elif (start + n) not in citable:
                        break
                    mine = unquote(lines[i + n]) if quoted else lines[i + n]
                    if mine is None or mine != ref_lines[start - 1 + n]:
                        break
                    n += 1
                if best is None or n > best[0]:
                    best = (n, place, start, quoted)
        return best

    # -- the round trip: rebuild the original from the text the model sees -----
    def rebuild(self, text, numbered):
        """The output a reader of `text` would reconstruct, or None if it cannot be parsed."""
        try:
            return self._rebuild(text, numbered)
        except (IndexError, ValueError, TypeError, AttributeError):  # e.g. a reference to nothing
            return None

    def _rebuild(self, text, numbered):
        first, _, rest = text.partition("\n")
        same = _SAME.match(first)
        if same and not rest:
            ref = self.seen[self._latest(same.group(1), "full")]
            return join_output(ref.lines, ref.numbered)
        if first.startswith(_DIFF_HEAD):
            ref = self.seen[self._latest(first[len(_DIFF_HEAD):].split(_DIFF_SEP)[0], "full")]
            applied = _apply(ref.lines, rest.split("\n"))
            return join_output(applied, numbered) if applied is not None else None
        body = text.split("\n")
        if first == NUMBERS_ADDED:
            if numbered:
                return None
            body = body[1:]
        rebuilt = []
        for line in body:
            block = _BLOCK.match(line)
            if block and int(block.group(1)) == len(rebuilt) + 1:
                start, end = int(block.group(4)), int(block.group(5))
                if block.group(6) is None:
                    chunk = rebuilt[start - 1:end]
                else:
                    chunk = self.seen[self._latest(block.group(6), "numbered")].lines[start - 1:end]
                rebuilt.extend(quote(x) for x in chunk) if block.group(7) else rebuilt.extend(chunk)
                continue
            match = _NUMBERED.match(line)
            if not match or int(match.group(1)) != len(rebuilt) + 1:
                return None
            rebuilt.append(match.group(2))
        return join_output(rebuilt, numbered)

    def _latest(self, label, need):
        """Index of the latest result with this label that is citable for `need`."""
        for idx in range(len(self.seen) - 1, -1, -1):
            seen = self.seen[idx]
            if seen.label == label:
                ok = seen.full if need == "full" else seen.shown_numbered
                return idx if ok else None
        return None

    # -- bookkeeping -----------------------------------------------------------
    def _remember(self, label, lines, numbered, full, shown_numbered, literal, output):
        idx = len(self.seen)
        self.seen.append(Seen(label, lines, numbered, full, shown_numbered, set(literal)))
        self.lsh.add(idx, self.hasher.text_signature("\n".join(lines), mask_numbers=True))
        if full:
            self.by_text.setdefault(hashlib.sha256(output.encode("utf-8")).hexdigest(), idx)
        # Only lines the model saw with numbers can be cited by "lines a-b of <label>"; a
        # label seen again later shadows its earlier result, so stale entries are dropped.
        for entries in self.line_index.values():
            entries[:] = [(i, n) for i, n in entries if self.seen[i].label != label]
        if shown_numbered:
            for k in range(0, len(lines), CHUNK):
                self.chunk_lsh.add((idx, k + 1), self.hasher.text_signature(
                    "\n".join(lines[k:k + CHUNK]), mask_numbers=True))
            for n in sorted(literal):
                if lines[n - 1].strip():
                    self.line_index.setdefault(lines[n - 1], []).append((idx, n))

    def summary(self):
        modes, orig, sent, seconds = {}, 0, 0, 0.0
        for mode, o, s, t in self.events:
            modes[mode] = modes.get(mode, 0) + 1
            orig, sent, seconds = orig + o, sent + s, seconds + t
        return {"calls": len(self.events), "original_chars": orig, "sent_chars": sent,
                "saved_share": round(1 - sent / orig, 3) if orig else 0.0, "modes": modes,
                "seconds": round(seconds, 4)}


def _span(a, b):
    """Unified-diff range: start,count (start is the line before an empty range)."""
    count = b - a
    return "%d,%d" % (a if count == 0 else a + 1, count) if count != 1 else "%d" % (a + 1)


def _apply(ref_lines, hunk_lines):
    """Apply a zero-context unified diff produced by `_diff` to `ref_lines`."""
    out, pos, i = [], 0, 0
    while i < len(hunk_lines):
        match = _HUNK.match(hunk_lines[i])
        if not match:
            return None
        old_start, old_count = int(match.group(1)), int(match.group(2) or 1)
        start = old_start if old_count == 0 else old_start - 1
        if start < pos:
            return None
        out.extend(ref_lines[pos:start])
        pos = start + old_count
        i += 1
        while i < len(hunk_lines) and hunk_lines[i][:1] in ("-", "+"):
            if hunk_lines[i][0] == "+":
                out.append(hunk_lines[i][1:])
            i += 1
    out.extend(ref_lines[pos:])
    return out


# --- plugging into Spartacus without modifying it -----------------------------------
def _spartacus_tools():
    try:
        from spartacus import tools
    except ImportError:
        home = os.environ.get("SPARTACUS_HOME", os.path.join(os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))), "Spartacus"))
        sys.path.insert(0, home)
        from spartacus import tools
    return tools


LABEL_CHARS = 48  # a long shell command repeated in every reference would eat the savings


def tool_label(name, args):
    """How a result is named in [reuse] references (the newest result with a label wins)."""
    if name == "read_file":
        return str(args.get("path", ""))
    text = (str(args.get("command", "")) if name == "bash"
            else "grep %r in %s" % (args.get("regex", ""), args.get("pattern", "*")))
    text = " ".join(text.split())
    text = text if len(text) <= LABEL_CHARS else text[:LABEL_CHARS - 1] + "…"
    return "bash `%s`" % text if name == "bash" else text


def reuse_tools(workdir, layer):
    """Replacements for read_file, bash and grep that pass their output through `layer`.

    Spartacus lets a tool passed in `extra_tools` replace a core tool of the same name,
    so `Harness(workdir, extra_tools=reuse_tools(workdir, ContentReuse()))` is all it takes.
    """
    tools = _spartacus_tools()
    core = {t.name: t for t in tools.core_tools(workdir)}

    def wrap(tool):
        def run(**kwargs):
            return layer.process(tool_label(tool.name, kwargs), tool.run(**kwargs))
        return tools.Tool(tool.name, tool.spec, run)

    return [wrap(core[name]) for name in ("read_file", "bash", "grep")]
