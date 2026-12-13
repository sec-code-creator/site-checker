"""Language features: visible-text shingles, vocabulary, page metadata, comments.

These capture how a page is *written* rather than how it is built:
  text      winnowed runs of text_kgram words, so any shared passage of
            text_kgram + text_window - 1 words is guaranteed to match, while a
            long shared paragraph yields only a fraction of its shingles
  word      distinct words; rare ones (typos, slang, product names) link sites
  meta      title / description / keywords / og: title and site name
  comment   HTML, CSS and JS comments, which often carry developer notes,
            names and commented-out code
"""
import re

from .features import WS, winnow

# A word: letters/digits in any script, allowing inner apostrophes and hyphens.
WORD = re.compile(r"\w+(?:['’-]\w+)*")
_COMMENT_EDGES = re.compile(r"^[\s/*!<>\-#=]+|[\s/*<>\-#=]+$")


def norm_text(text: str) -> str:
    """Lower-case and collapse whitespace."""
    return WS.sub(" ", text).strip().lower()


def add_language(segments: list, feats, cfg, layer: int):
    """Add `text` shingles and `word` vocabulary from a list of text pieces."""
    words = []
    for segment in segments:
        words.extend(WORD.findall(segment.lower()))
    vocab = {w: w for w in words
             if cfg.min_word_len <= len(w) <= cfg.max_word_len and not w.isdigit()}
    feats.add_sampled("word", vocab, layer)

    k = cfg.text_kgram
    if len(words) < k:
        if len(words) >= 3:                          # short page: keep it whole
            phrase = " ".join(words)
            feats.add("text", phrase, layer)
        return
    shingles = {}
    for start in winnow(words, k, cfg.text_window).values():
        phrase = " ".join(words[start: start + k])
        shingles[phrase] = phrase
    feats.add_sampled("text", shingles, layer)


def add_meta(kind: str, text: str, feats, layer: int):
    """A title / description etc. as one `meta` feature, e.g. 'title:sign in'."""
    text = norm_text(text or "")
    if len(text) >= 3:
        feats.add("meta", f"{kind}:{text}", layer, key=f"{kind}:{text}")


def add_comments(comments: list, feats, cfg, layer: int):
    """Add each comment, stripped of its delimiters and whitespace-normalised.

    Matching ignores case; the stored sample keeps the original.
    """
    found = {}
    for raw in comments:
        text = _COMMENT_EDGES.sub("", WS.sub(" ", raw or "")).strip()
        if len(text) >= cfg.min_comment_chars:
            found.setdefault(text.lower(), text)
    feats.add_sampled("comment", found, layer)
