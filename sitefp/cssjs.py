"""CSS and JS features, plus identifiers found in any text.

Besides structure, both record their comments, and JS records its string
literals (`jsstr`); URLs found in either are recorded as res_url/res_host/res_name.

CSS goes through tinycss2 (a forgiving, spec-following tokenizer). JS is only
tokenised with one regex - no parser - so broken or minified code cannot fail.
"""
import re
import tinycss2

from .config import EMAIL_FALSE_SUFFIXES, IDENT_PATTERNS
from .features import CSS, JS, WS, add_resource, h64, winnow
from .text import add_comments

_NESTING_AT_RULES = {"media", "supports", "layer", "container", "document"}
_TIGHTEN = re.compile(r"\s*([,>+~:;])\s*")     # drop optional spaces around punctuation
_IDENTS = {name: re.compile(rx) for name, rx in IDENT_PATTERNS.items()}

# Order matters: comments, then strings, identifiers, numbers, punctuation.
_JS_TOKEN = re.compile(
    r"""(?P<comment>//[^\n]*|/\*(?s:.*?)\*/)"""
    r"""|(?P<string>"(?:[^"\\\n]|\\(?s:.))*"|'(?:[^'\\\n]|\\(?s:.))*'|`(?:[^`\\]|\\(?s:.))*`)"""
    r"""|(?P<ident>[A-Za-z_$][\w$]*)"""
    r"""|(?P<number>\d[\w.]*)"""
    r"""|(?P<punct>[^\s\w])"""
)
_JS_KEYWORDS = frozenset(
    "await break case catch class const continue debugger default delete do else export "
    "extends false finally for function if import in instanceof let new null of return "
    "static super switch this throw true try typeof undefined var void while with yield "
    "async document window".split()
)
_WORD = re.compile(r"-?[A-Za-z_][\w-]*")
# class="a b" / className='a' / class=\"a\" inside JS-built markup or JSX.
_CLASS_IN_JS = re.compile(r"""class(?:Name)?\s*=\s*\\?["']([^"'\\<>]{1,300})""")
_MAX_JS_WORDS = 100_000
_CSS_COMMENT = re.compile(r"/\*(.*?)\*/", re.S)
_CSS_URL = re.compile(r"""url\(\s*['"]?([^'")\s]+)['"]?\s*\)|@import\s+['"]([^'"]+)['"]""", re.I)
_ABS_URL = re.compile(r"""(?:https?:)?//[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?::\d+)?[^\s"'`<>\\]*""")
# Relative paths to server-side scripts, e.g. "send.php", "/api/login.aspx?x=1".
_SCRIPT_PATH = re.compile(r"^[\w./-]{1,200}\.(?:php\d?|aspx?|jsp|cgi|pl|py|ashx)(?:\?.*)?$", re.I)


def add_block(text: str, feats, layer: int):
    """Hash a whole script/stylesheet (whitespace-insensitive) for exact reuse."""
    norm = WS.sub(" ", text).strip()
    if len(norm) >= feats.cfg.min_block_chars:
        feats.add("block", norm, layer, key=norm)


def extract_idents(text: str, feats, layer: int):
    for name, rx in _IDENTS.items():
        for m in rx.finditer(text):
            value = m.group(1) if m.groups() else m.group()
            if name == "email":
                value = value.lower()
                if value.endswith(EMAIL_FALSE_SUFFIXES):
                    continue
            feats.add("ident", f"{name}:{value}", layer)


# ----------------------------------------------------------------- CSS

def extract_css(text: str, feats, cfg):
    """Class and id names from selectors, custom properties, and hashed rules."""
    add_comments(_CSS_COMMENT.findall(text), feats, cfg, CSS)
    for m in _CSS_URL.finditer(text):
        add_resource(m.group(1) or m.group(2), feats, CSS)
    rules = tinycss2.parse_stylesheet(text, skip_comments=True, skip_whitespace=True)
    hashed_rules = {}
    stack = list(reversed(rules))
    while stack:
        rule = stack.pop()
        if rule.type == "qualified-rule":
            _selector_names(rule.prelude, feats)
            body = _declarations(rule.content, feats)
            selector = _TIGHTEN.sub(r"\1", WS.sub(" ", tinycss2.serialize(rule.prelude)).strip())
            norm = f"{selector}{{{body}}}"
            if len(norm) >= cfg.min_css_rule_chars:
                hashed_rules[norm] = norm
        elif rule.type == "at-rule" and rule.content and rule.lower_at_keyword in _NESTING_AT_RULES:
            inner = tinycss2.parse_rule_list(rule.content, skip_comments=True, skip_whitespace=True)
            stack.extend(reversed(inner))
    feats.add_sampled("css_rule", hashed_rules, CSS)


def _declarations(content, feats) -> str:
    """Canonical "name:value;name:value" text, so minified and pretty CSS hash alike."""
    parts = []
    for decl in tinycss2.parse_declaration_list(content, skip_comments=True, skip_whitespace=True):
        if decl.type != "declaration":
            continue                   # parse errors and nested rules are ignored
        if decl.name.startswith("--"):
            feats.add_name("cssvar", decl.name, CSS)
        value = _TIGHTEN.sub(r"\1", WS.sub(" ", tinycss2.serialize(decl.value)).strip())
        parts.append(f"{decl.lower_name}:{value}{'!important' if decl.important else ''}")
    return ";".join(parts)


def _selector_names(prelude, feats):
    """Walk selector tokens, including inside :not(...) and [..] blocks."""
    stack = [iter(prelude)]
    previous = None
    while stack:
        token = next(stack[-1], None)
        if token is None:
            stack.pop()
            continue
        if token.type == "ident" and previous is not None \
                and previous.type == "literal" and previous.value == ".":
            feats.add_name("class", token.value, CSS)
        elif token.type == "hash" and token.is_identifier:
            feats.add_name("id", token.value, CSS)
        previous = token
        nested = getattr(token, "arguments", None) or getattr(token, "content", None)
        if isinstance(nested, list):
            stack.append(iter(nested))
            previous = None


# ------------------------------------------------------------------ JS

def extract_js(text: str, feats, cfg, js_words: set):
    """Snippet fingerprints, plus names for cross-checking against HTML/CSS.

    Tokens are normalised so renamed variables and changed literals still
    match: strings -> S, numbers -> N, identifiers -> I. Keywords and property
    names after a dot (.addEventListener) are kept, as they survive renaming.
    `js_words` collects words seen inside string literals.
    """
    tokens, offsets, previous = [], [], ""
    comments, strings = [], {}
    for m in _JS_TOKEN.finditer(text):
        kind = m.lastgroup
        if kind == "comment":
            comments.append(m.group())
            continue
        tok = m.group()
        if kind == "string":
            if len(tok) <= 200 and len(js_words) < _MAX_JS_WORDS:
                js_words.update(_WORD.findall(tok))
            _js_string(tok[1:-1], strings, feats, cfg)
            tok = "S"
        elif kind == "number":
            tok = "N"
        elif kind == "ident" and tok not in _JS_KEYWORDS and previous != ".":
            tok = "I"
        tokens.append(tok)
        offsets.append(m.start())
        previous = tok

    add_comments(comments, feats, cfg, JS)
    feats.add_sampled("jsstr", strings, JS)

    for m in _CLASS_IN_JS.finditer(text):
        for name in m.group(1).split():
            feats.add_name("class", name, JS)

    snippets = {}
    for h, start in winnow(tokens, cfg.js_kgram, cfg.js_window).items():
        sample = WS.sub(" ", text[offsets[start]: offsets[start] + 200])
        snippets[str(h)] = sample
    feats.add_sampled("js_snip", snippets, JS)


def _js_string(body: str, strings: dict, feats, cfg):
    """Collect one string literal as `jsstr`, and any URL or script path in it."""
    norm = WS.sub(" ", body).strip()
    if len(norm) >= cfg.min_jsstr_chars:
        strings[norm] = norm
    if len(norm) > 2000:
        return
    for m in _ABS_URL.finditer(norm):
        add_resource(m.group(), feats, JS)
    if _SCRIPT_PATH.match(norm):
        add_resource(norm, feats, JS)
