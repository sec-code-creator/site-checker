"""Scan site folders into fingerprints. One folder = one site (named by hostname).

Failure containment, from the inside out:
  * a bad file is recorded in the site's `errors` and skipped;
  * a site that exceeds the time limit keeps what it has and is flagged;
  * a site that kills its worker process (segfault, out of memory) is
    isolated, recorded as failed, and the scan carries on.
"""
import os
import signal
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool

from .cssjs import add_block, extract_css, extract_idents, extract_js
from .dom import extract_html
from .features import CSS, HTML, JS, Features
from .reader import discover, read_text

_LAYER = {"html": HTML, "css": CSS, "js": JS}


class SiteTimeout(BaseException):
    """BaseException so that per-file `except Exception` cannot swallow it."""


def _on_alarm(signum, frame):
    raise SiteTimeout()


def scan_site(site_dir: str, cfg) -> dict:
    """Fingerprint one site folder. Never raises; problems go into the summary."""
    started = time.time()
    feats, js_words = Features(cfg), set()
    summary = {"files": {"html": 0, "css": 0, "js": 0}, "bytes": 0, "inline_scripts": 0,
               "inline_styles": 0, "truncated": 0, "errors": [], "timeout": False}
    can_alarm = hasattr(signal, "setitimer")
    try:
        if can_alarm:
            signal.signal(signal.SIGALRM, _on_alarm)
            signal.setitimer(signal.ITIMER_REAL, cfg.site_timeout_s)
        for rel, kind, path in discover(site_dir, cfg):
            try:
                _scan_file(kind, path, feats, js_words, summary, cfg)
            except Exception as err:
                if len(summary["errors"]) < 20:
                    summary["errors"].append(f"{rel}: {type(err).__name__}: {err}"[:200])
    except SiteTimeout:
        summary["timeout"] = True
    except Exception as err:                       # e.g. unreadable directory
        summary["errors"].append(f"site: {type(err).__name__}: {err}"[:200])
    finally:
        if can_alarm:
            signal.setitimer(signal.ITIMER_REAL, 0)

    # A class/id known from HTML or CSS that also appears in a JS string.
    for (ftype, _), rec in feats.rows.items():
        if ftype in ("class", "id") and rec[0] in js_words:
            rec[1] |= JS

    rows = feats.finish()
    counts = {}
    for row in rows:
        counts[row[0]] = counts.get(row[0], 0) + 1
    summary.update(features=counts, seconds=round(time.time() - started, 2),
                   has_css=bool(summary["files"]["css"] or summary["inline_styles"]),
                   has_js=bool(summary["files"]["js"] or summary["inline_scripts"]))
    return {"host": os.path.basename(os.path.normpath(site_dir)).lower(),
            "summary": summary, "rows": rows}


def _scan_file(kind, path, feats, js_words, summary, cfg):
    text, truncated = read_text(path, cfg)
    summary["files"][kind] += 1
    summary["bytes"] += len(text)
    summary["truncated"] += truncated
    extract_idents(text, feats, _LAYER[kind])
    if kind == "html":
        scripts, styles = extract_html(text, feats, cfg)
        summary["inline_scripts"] += len(scripts)
        summary["inline_styles"] += len(styles)
        for script in scripts:
            add_block(script, feats, JS)
            extract_js(script, feats, cfg, js_words)
        for style in styles:
            add_block(style, feats, CSS)
            extract_css(style, feats, cfg)
    elif kind == "css":
        add_block(text, feats, CSS)
        extract_css(text, feats, cfg)
    else:
        add_block(text, feats, JS)
        extract_js(text, feats, cfg, js_words)


def _failed(site_dir: str, reason: str) -> dict:
    return {"host": os.path.basename(os.path.normpath(site_dir)).lower(),
            "summary": {"errors": [reason], "failed": True}, "rows": []}


def _run_pool(paths, cfg, workers, handle) -> list:
    """Scan paths in worker processes. Returns the paths left unfinished if a worker died."""
    finished = set()
    try:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(scan_site, p, cfg): p for p in paths}
            for future in as_completed(futures):
                handle(future.result())
                finished.add(futures[future])
    except BrokenProcessPool:
        return [p for p in paths if p not in finished]
    return []


def run_scan(root: str, store, cfg, workers=None, rescan=False, limit=None) -> dict:
    """Scan every site folder under root into the store. Safe to interrupt and re-run."""
    workers = workers or os.cpu_count() or 1
    known = set() if rescan else store.hosts()
    todo = sorted(e.path for e in os.scandir(root)
                  if e.is_dir(follow_symlinks=False) and e.name.lower() not in known)
    todo = todo[:limit] if limit else todo
    total, done, failed, batch = len(todo), 0, 0, []
    started = time.time()

    def handle(result):
        nonlocal done, failed
        done += 1
        failed += bool(result["summary"].get("failed"))
        batch.append(result)
        if len(batch) >= cfg.batch_sites:
            store.add_sites(batch)
            batch.clear()
            rate = done / max(time.time() - started, 0.001)
            print(f"  {done}/{total} sites ({rate:.1f}/s)", file=sys.stderr)

    wave = max(workers * 50, cfg.batch_sites)
    for i in range(0, total, wave):
        for suspect in _run_pool(todo[i: i + wave], cfg, workers, handle):
            # Re-run alone so that only the site that really crashes is lost.
            if _run_pool([suspect], cfg, 1, handle):
                handle(_failed(suspect, "worker process crashed"))
    if batch:
        store.add_sites(batch)
    store.refresh_df()
    return {"scanned": done, "failed": failed, "already_in_store": len(known),
            "seconds": round(time.time() - started, 1)}
