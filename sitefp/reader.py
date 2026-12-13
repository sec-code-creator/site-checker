"""Find the files of one site folder and read them as text, whatever state they are in."""
import codecs
import os
import re

HTML_EXT = {".html", ".htm", ".xhtml", ".shtml"}
CSS_EXT = {".css"}
JS_EXT = {".js", ".mjs"}
# Extensions that are never worth sniffing for HTML.
SKIP_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".svg", ".woff", ".woff2",
            ".ttf", ".eot", ".otf", ".mp4", ".mp3", ".webm", ".pdf", ".zip", ".gz",
            ".json", ".xml", ".txt", ".map", ".md"}

_HTML_MARKERS = (b"<!doctype html", b"<html", b"<head", b"<body")
_CHARSET = re.compile(rb"charset\s*=\s*[\"']?\s*([A-Za-z0-9_.:-]{2,40})", re.I)
_BOMS = ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"))
_BAD_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _kind(path: str, name: str):
    """Return 'html', 'css', 'js' or None for a file."""
    # wget-style names such as "style.css?ver=1.2" keep their real extension.
    ext = os.path.splitext(name.split("?")[0].split("@")[0])[1].lower()
    if ext in HTML_EXT:
        return "html"
    if ext in CSS_EXT:
        return "css"
    if ext in JS_EXT:
        return "js"
    if ext in SKIP_EXT:
        return None
    # No or unknown extension (index, page.php, default.aspx): look inside.
    try:
        with open(path, "rb") as f:
            head = f.read(4096).lower()
    except OSError:
        return None
    return "html" if any(m in head for m in _HTML_MARKERS) else None


def discover(site_dir: str, cfg) -> list:
    """List (relative_path, kind, full_path), shallowest first, capped per site."""
    found = []
    for dirpath, dirnames, filenames in os.walk(site_dir, followlinks=False):
        dirnames.sort()
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            kind = _kind(path, name)
            if kind:
                rel = os.path.relpath(path, site_dir)
                found.append((rel.count(os.sep), rel, kind, path))
    found.sort()
    return [(rel, kind, path) for _, rel, kind, path in found[: cfg.max_files_per_site]]


def decode(data: bytes) -> str:
    """Best-effort decode: BOM, then UTF-8, then declared charset, then cp1252."""
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            return data.decode(encoding, "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as err:
        if err.start >= len(data) - 4:      # only a character cut off at the end
            return data[: err.start].decode("utf-8", "replace")
    declared = _CHARSET.search(data[:4096])
    if declared:
        try:
            return data.decode(declared.group(1).decode("ascii"), "replace")
        except (LookupError, UnicodeError):
            pass
    return data.decode("cp1252", "replace")


def read_text(path: str, cfg):
    """Return (text, was_truncated). Control characters are replaced by spaces."""
    with open(path, "rb") as f:
        data = f.read(cfg.max_file_bytes + 1)
    truncated = len(data) > cfg.max_file_bytes
    text = decode(data[: cfg.max_file_bytes])
    return _BAD_CHARS.sub(" ", text), truncated
