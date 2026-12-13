"""Shared building blocks: hashing, the per-site feature collector, sampling.

Feature types (ftype) and what the stored value shows:
  class, id      a class / id name; `layers` says where it was seen
  attr           a data-* attribute name
  cssvar         a CSS custom property name (--brand-colour)
  skeleton       whole-page tag tree, text and attributes stripped
  subtree        a DOM subtree of at least min_subtree_nodes elements
  path           a tag-path shingle such as "div>ul>li>a"
  css_rule       one normalised CSS rule
  js_snip        a winnowed fingerprint of normalised JS tokens
  block          a whole inline <script>/<style> or external JS/CSS file
  res_url, res_host, res_name   referenced resources
  ident          analytics IDs, contact handles, wallets, API keys, emails,
                 generator and author tags
  text           a run of words from the visible text (winnowed word shingles)
  word           a distinct word of the visible text (lower-cased)
  meta           page title, meta description/keywords, og: title and site name
  comment        one HTML, CSS or JS comment
  jsstr          one JS string literal (messages, URLs, keys, endpoints)
"""
import hashlib
import heapq
import re
from collections import deque
from urllib.parse import urlsplit

HTML, CSS, JS = 1, 2, 4
_MASK = (1 << 64) - 1
_LAYERS = ((HTML, "html"), (CSS, "css"), (JS, "js"))

WS = re.compile(r"\s+")
_CTRL = re.compile(r"[\x00-\x1f\x7f]+")
_SKIP_SCHEMES = ("data:", "javascript:", "mailto:", "tel:", "about:", "blob:", "#")


def h64(text: str) -> int:
    """Stable 64-bit hash (identical across runs, machines and Python versions)."""
    digest = hashlib.blake2b(text.encode("utf-8", "replace"), digest_size=8).digest()
    return int.from_bytes(digest, "big")


def layer_names(mask: int) -> list:
    return [name for bit, name in _LAYERS if mask & bit]


def bottom_k(items: dict, k: int) -> dict:
    """Keep the k entries with the smallest hash keys.

    Unlike "first k", this picks the same members from any two sets that
    share content, so capped feature sets stay comparable.
    """
    if len(items) <= k:
        return items
    return {h: items[h] for h in heapq.nsmallest(k, items)}


class Features:
    """Collects one site's features as {(ftype, hash): [value, layers, count]}."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.rows = {}

    def add(self, ftype: str, value: str, layer: int, key: str = None):
        """`key` is what gets hashed (defaults to value); value is the readable sample."""
        slot = (ftype, h64(value if key is None else key))
        rec = self.rows.get(slot)
        if rec is None:
            sample = _CTRL.sub(" ", value)[: self.cfg.max_value_len].strip()
            self.rows[slot] = [sample, layer, 1]
        else:
            rec[1] |= layer
            rec[2] += 1

    def add_name(self, ftype: str, name: str, layer: int):
        """Add a class/id-style name; empty or over-long names are dropped."""
        if 0 < len(name) <= self.cfg.max_name_len:
            self.add(ftype, name, layer)

    def add_sampled(self, ftype: str, items: dict, layer: int):
        """Add {key_text: sample} items, keeping at most sample_per_file of them."""
        hashed = {h64(key): (key, sample) for key, sample in items.items()}
        for key, sample in bottom_k(hashed, self.cfg.sample_per_file).values():
            self.add(ftype, sample, layer, key=key)

    def finish(self) -> list:
        """Apply the per-type cap; return rows of (ftype, hash, value, layers, count)."""
        by_type = {}
        for (ftype, h), rec in self.rows.items():
            by_type.setdefault(ftype, {})[h] = rec
        rows = []
        for ftype in sorted(by_type):
            kept = bottom_k(by_type[ftype], self.cfg.max_per_type)
            rows.extend((ftype, h, *kept[h]) for h in sorted(kept))
        return rows


def add_resource(url, feats, layer: int):
    """Record a referenced URL as res_url, plus its host and file name."""
    url = (url or "").strip()
    if not url or len(url) > 2000 or url.lower().startswith(_SKIP_SCHEMES):
        return
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:                 # e.g. malformed IPv6 brackets
        return
    path = parts.path
    while path.startswith("./"):
        path = path[2:]
    if host:
        feats.add("res_host", host, layer)
    if path.strip("/"):
        feats.add("res_url", host + path, layer)     # query string and fragment dropped
        name = path.rsplit("/", 1)[-1]
        if "." in name:
            feats.add_name("res_name", name, layer)


def winnow(tokens: list, k: int, window: int) -> dict:
    """Winnowing (Schleimer et al. 2003): {kgram_hash: start_token_index}.

    Picks the minimum k-gram hash in every sliding window, so any run of
    k + window - 1 tokens shared by two files yields a shared fingerprint.
    """
    n = len(tokens) - k + 1
    if n <= 0:
        return {}
    cache = {}
    ids = [cache.get(t) or cache.setdefault(t, h64(t)) for t in tokens]
    base = 0x100000001B3
    top = pow(base, k - 1, 1 << 64)
    rolling = 0
    for i in range(k):
        rolling = (rolling * base + ids[i]) & _MASK
    hashes = []
    for i in range(n):
        x = rolling                                   # final mix for even spread
        x ^= x >> 33
        x = (x * 0xFF51AFD7ED558CCD) & _MASK
        x ^= x >> 29
        hashes.append(x)
        if i + k < len(ids):
            rolling = (((rolling - ids[i] * top) * base) + ids[i + k]) & _MASK

    picked, queue, last = {}, deque(), -1
    for i, h in enumerate(hashes):
        while queue and hashes[queue[-1]] >= h:
            queue.pop()
        queue.append(i)
        if queue[0] <= i - window:
            queue.popleft()
        if i >= min(window, n) - 1 and queue[0] != last:
            last = queue[0]
            picked.setdefault(hashes[last], last)
    return picked
