"""MinHash signatures over word 3-shingles, and banded LSH to find similar ones.

Component i of a signature is the minimum of h_i over a text's shingles. Two
signatures agree in component i with probability equal to the Jaccard
similarity of the shingle sets, so the share of agreeing components estimates it.
The 128 hash functions come from one seeded SHAKE-128 digest per shingle, cut
into 128 32-bit words.
"""

import hashlib
import re
import struct
from collections import defaultdict

NUM_PERM = 128
SHINGLE_WORDS = 3
EMPTY = 1 << 32  # larger than every 32-bit hash: the signature of an empty set

_WORD = re.compile(r"[a-z0-9]+")
_DIGITS = re.compile(r"\d+")
_HEXISH = re.compile(r"^[0-9a-f]+$")


def tokens(text, mask_numbers=False):
    """Lower-case alphanumeric words. With `mask_numbers` every number (and every
    hex-looking id containing a digit) becomes "0", so texts that differ only in
    values still look alike; that is used to *find* similar content, never to compare it."""
    words = _WORD.findall(str(text).lower())
    if mask_numbers:
        words = ["0" if _HEXISH.match(w) and any(c.isdigit() for c in w) else _DIGITS.sub("0", w)
                 for w in words]
    return words


def shingles(text, k=SHINGLE_WORDS, mask_numbers=False):
    """The set of k-word shingles; a text shorter than k words is one shingle."""
    words = tokens(text, mask_numbers)
    if len(words) < k:
        return {" ".join(words)} if words else set()
    return {" ".join(words[i:i + k]) for i in range(len(words) - k + 1)}


def jaccard(a, b):
    """Exact Jaccard similarity of two sets."""
    return len(a & b) / len(a | b) if a or b else 1.0


class MinHasher:
    def __init__(self, num_perm=NUM_PERM, seed=580):
        self.num_perm = num_perm
        self._prefix = b"minhash-%d:" % seed
        self._words = struct.Struct("<%dI" % num_perm)

    def hashes(self, shingle):
        """(h_0(shingle), ..., h_127(shingle))."""
        digest = hashlib.shake_128(self._prefix + shingle.encode("utf-8")).digest(4 * self.num_perm)
        return self._words.unpack(digest)

    def signature(self, shingle_set):
        if not shingle_set:
            return (EMPTY,) * self.num_perm
        # zip(*) turns (shingle x function) into (function x shingle); min per function
        return tuple(map(min, zip(*(self.hashes(s) for s in shingle_set))))

    def text_signature(self, text, mask_numbers=False):
        return self.signature(shingles(text, mask_numbers=mask_numbers))


def estimate(sig_a, sig_b):
    """Estimated Jaccard: the share of components on which two signatures agree."""
    if sig_a[0] == EMPTY or sig_b[0] == EMPTY:
        return 0.0
    return sum(x == y for x, y in zip(sig_a, sig_b)) / len(sig_a)


def candidate_probability(s, bands, rows):
    """P(two texts with Jaccard s share at least one LSH band): the S-curve."""
    return 1.0 - (1.0 - s ** rows) ** bands


class LSHIndex:
    """The signature is cut into `bands` bands of `rows` components; two signatures
    are candidates when any band is identical."""

    def __init__(self, num_perm=NUM_PERM, bands=32, rows=4):
        assert bands * rows == num_perm, "bands * rows must equal num_perm"
        self.bands, self.rows = bands, rows
        self.buckets = [defaultdict(list) for _ in range(bands)]
        self.signatures = {}

    def _bands(self, sig):
        return (sig[j * self.rows:(j + 1) * self.rows] for j in range(self.bands))

    def add(self, key, sig):
        assert key not in self.signatures, key
        self.signatures[key] = sig
        if sig[0] != EMPTY:
            for bucket, band in zip(self.buckets, self._bands(sig)):
                bucket[band].append(key)

    def candidates(self, sig):
        """Every key sharing at least one band with `sig`."""
        if sig[0] == EMPTY:
            return set()
        return {key for bucket, band in zip(self.buckets, self._bands(sig)) for key in bucket.get(band, ())}

    def query(self, sig):
        """[(estimated Jaccard, key), ...] for the candidates, most similar first."""
        ranked = [(estimate(sig, self.signatures[k]), k) for k in self.candidates(sig)]
        return sorted(ranked, key=lambda pair: (-pair[0], str(pair[1])))
