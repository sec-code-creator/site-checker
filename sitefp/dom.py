"""HTML features: names, structure (skeleton, subtrees, paths), resources,
and language (visible text, title/meta, comments).

Everything is iterative, so deeply nested or enormous pages cannot overflow
the stack. lxml's recovering parser accepts any byte soup that has a tag in it.
"""
import re

from lxml import etree

from .features import HTML, add_resource, h64
from .text import add_comments, add_language, add_meta

WS_RE = re.compile(r"\s+")
_TAG_JUNK = re.compile(r"[^a-z0-9:_-]")
_RES_ATTR = {"script": "src", "link": "href", "img": "src", "iframe": "src", "form": "action",
             "source": "src", "embed": "src", "object": "data"}
# Elements whose text is not visible page text.
_HIDDEN = {"script", "style", "noscript", "template", "head", "svg", "math"}
# Attributes whose value is text shown to the user.
_TEXT_ATTRS = ("placeholder", "alt", "title", "aria-label")
_BUTTON_TYPES = {"submit", "button", "reset"}
_META_NAMES = {"description": "description", "keywords": "keywords",
               "og:title": "og_title", "og:site_name": "og_site", "og:description": "description",
               "twitter:title": "og_title"}
_JS_TYPES = {"", "module", "text/javascript", "application/javascript",
             "text/ecmascript", "application/x-javascript"}


def parse_html(text: str):
    """Return the root element, or None if there is nothing parseable."""
    parser = etree.HTMLParser(recover=True, encoding="utf-8", huge_tree=True)
    try:
        return etree.fromstring(text.encode("utf-8", "replace"), parser)
    except Exception:            # lxml raises several unrelated types on junk
        return None


def extract_html(text: str, feats, cfg):
    """Add one page's features. Returns (inline_scripts, inline_styles) as text lists."""
    root = parse_html(text)
    if root is None:
        raise ValueError("no parseable HTML")
    elements = [e for e in root.iter() if isinstance(e.tag, str)][: cfg.max_dom_nodes]
    tags = {e: (_TAG_JUNK.sub("", e.tag.lower())[:32] or "x") for e in elements}

    scripts, styles = [], []
    for el in elements:
        tag, attrs = tags[el], el.attrib
        for name in (attrs.get("class") or "").split():
            feats.add_name("class", name, HTML)
        feats.add_name("id", (attrs.get("id") or "").strip(), HTML)
        for attr in attrs:
            if isinstance(attr, str) and attr.startswith("data-"):
                feats.add_name("attr", attr.lower(), HTML)
        if tag in _RES_ATTR:
            add_resource(attrs.get(_RES_ATTR[tag]), feats, HTML)
        if tag == "script" and not attrs.get("src"):
            if (attrs.get("type") or "").strip().lower() in _JS_TYPES and el.text:
                scripts.append(el.text)
        elif tag == "style" and el.text:
            styles.append(el.text)
        elif tag == "title":
            add_meta("title", "".join(el.itertext()), feats, HTML)
        elif tag == "meta":
            name = (attrs.get("name") or attrs.get("property") or "").strip().lower()
            content = (attrs.get("content") or "").strip()
            if not content:
                continue
            if name == "generator":
                feats.add("ident", "generator:" + content, HTML)
            elif name == "author":
                feats.add("ident", "author:" + WS_RE.sub(" ", content).lower(), HTML)
            elif name in _META_NAMES:
                add_meta(_META_NAMES[name], content, feats, HTML)

    _add_structure(root, elements, tags, feats, cfg)
    _add_text(root, feats, cfg)
    return scripts, styles


def _add_text(root, feats, cfg):
    """Visible text and user-facing attribute text, plus HTML comments."""
    segments, comments, hidden = [], [], {}
    for count, node in enumerate(root.iter()):
        if count >= cfg.max_dom_nodes:
            break
        parent = node.getparent()
        parent_hidden = hidden.get(parent, False)
        if not isinstance(node.tag, str):
            if node.tag is etree.Comment:
                comments.append(node.text)
            if node.tail and not parent_hidden:      # text after a comment
                segments.append(node.tail)
            continue
        tag = node.tag.lower()
        hidden[node] = parent_hidden or tag in _HIDDEN
        if not hidden[node]:
            if node.text:
                segments.append(node.text)
            attrs = node.attrib
            segments.extend(attrs[a] for a in _TEXT_ATTRS if attrs.get(a))
            if tag in ("input", "button") and (attrs.get("type") or "").lower() in _BUTTON_TYPES \
                    and attrs.get("value"):
                segments.append(attrs["value"])
        if node.tail and not parent_hidden:
            segments.append(node.tail)
    add_language(segments, feats, cfg, HTML)
    add_comments(comments, feats, cfg, HTML)


def _add_structure(root, elements, tags, feats, cfg):
    """Hash every subtree bottom-up (Merkle style) and collect tag paths."""
    sig, size = {}, {}
    subtrees = {}                      # signature text -> readable outline
    for el in reversed(elements):      # reverse document order = children first
        child_sigs, nodes, previous = [], 1, None
        for child in el:
            s = sig.get(child)
            if s is None or (cfg.collapse_repeats and s == previous):
                continue               # comment / over-limit node / repeated sibling
            child_sigs.append(s)
            nodes += size[child]
            previous = s
        key = f"{tags[el]}({','.join(map(str, child_sigs))})"
        sig[el], size[el] = h64(key), nodes
        if nodes >= cfg.min_subtree_nodes and el is not root:
            subtrees.setdefault(key, _outline(el, tags, nodes))
    feats.add_sampled("subtree", subtrees, HTML)
    feats.add("skeleton", _outline(root, tags, size[root]), HTML, key=str(sig[root]))

    paths = {}
    for el in elements:
        parts, node = [], el
        while node is not None and len(parts) < cfg.path_len:
            parts.append(tags.get(node, "x"))
            node = node.getparent()
        path = ">".join(reversed(parts))
        paths[path] = path
    feats.add_sampled("path", paths, HTML)


def _outline(el, tags, nodes: int) -> str:
    """Short human-readable description of a subtree, e.g. 'ul > li,li (9 nodes)'."""
    children = [tags[c] for c in el if c in tags][:8]
    return f"{tags[el]} > {','.join(children) or '-'} ({nodes} nodes)"
