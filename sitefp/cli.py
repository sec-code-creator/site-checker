"""sitefp - fingerprint website folders and find what they share.

Layout expected by `scan`: one folder per site, named by hostname:
    sites/shop.example.com/index.html
    sites/shop.example.com/css/main.css
    sites/other.org/index.html

Usage (every command prints JSON on stdout; progress goes to stderr):
    python -m sitefp scan sites/ --db fp.duckdb          # resumable; skips known hosts
    python -m sitefp stats --db fp.duckdb
    python -m sitefp site shop.example.com --db fp.duckdb
    python -m sitefp feature class promo-strip-alt --db fp.duckdb
    python -m sitefp feature class --like 'promo-%' --db fp.duckdb
    python -m sitefp feature subtree --hash 1234567890 --db fp.duckdb
    python -m sitefp compare shop.example.com other.org --db fp.duckdb
    python -m sitefp pivots --type class --max-df 10 --db fp.duckdb
    python -m sitefp clusters --max-df 20 --min-shared 2 --db fp.duckdb
    python -m sitefp report shop.example.com --db fp.duckdb -o shop.html
"""
import argparse
import json
import os
import sys

from .config import load_config
from .report import build as build_report, render as render_report
from .scan import run_scan
from .store import Store


def _view_args(p):
    p.add_argument("--detail", action="store_true",
                   help="list shared features one by one instead of grouped")
    p.add_argument("--samples", type=int, default=5,
                   help="example features shown per type in grouped output (0 = counts only)")


def _compact(obj, indent: int = 0, width: int = 120, used: int = 0) -> str:
    """JSON text that puts any list or object fitting within `width` columns on one line.

    `used` is how much of the line a preceding dict key already takes.
    """
    flat = json.dumps(obj, ensure_ascii=False, default=str)
    if indent + used + len(flat) <= width or not isinstance(obj, (dict, list)) or not obj:
        return flat
    pad = " " * (indent + 2)
    if isinstance(obj, dict):
        items = []
        for k, v in obj.items():
            key = json.dumps(str(k), ensure_ascii=False) + ": "
            items.append(pad + key + _compact(v, indent + 2, width, len(key)))
        return "{\n" + ",\n".join(items) + "\n" + " " * indent + "}"
    items = [pad + _compact(v, indent + 2, width) for v in obj]
    return "[\n" + ",\n".join(items) + "\n" + " " * indent + "]"


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="sitefp", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default="fp.duckdb", help="index file (default: fp.duckdb)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("scan", parents=[common], help="fingerprint every site folder under ROOT")
    p.add_argument("root")
    p.add_argument("--workers", type=int, help="processes (default: all cores)")
    p.add_argument("--rescan", action="store_true", help="re-fingerprint sites already indexed")
    p.add_argument("--limit", type=int, help="scan at most this many sites")
    p.add_argument("--config", help="JSON file overriding values in config.py")

    sub.add_parser("stats", parents=[common], help="size of the index, by feature type")
    sub.add_parser("reindex", parents=[common], help="recount feature frequencies")

    p = sub.add_parser("site", parents=[common], help="one site's rarest shared features")
    p.add_argument("host")
    p.add_argument("--max-df", type=int, default=50, help="ignore features on more sites than this")
    p.add_argument("--limit", type=int, default=50,
                   help="groups to show (with --detail: features to list)")
    _view_args(p)

    p = sub.add_parser("feature", parents=[common], help="which sites contain a feature")
    p.add_argument("ftype")
    p.add_argument("value", nargs="?")
    p.add_argument("--hash", dest="hash_", help="look up by the hash shown in other output")
    p.add_argument("--like", help="SQL ILIKE pattern on the stored value, e.g. 'promo-%%'")
    p.add_argument("--limit", type=int, default=100)

    p = sub.add_parser("compare", parents=[common], help="everything two sites share")
    p.add_argument("host_a")
    p.add_argument("host_b")
    p.add_argument("--limit", type=int, default=50, help="with --detail: features to list")
    _view_args(p)

    p = sub.add_parser("pivots", parents=[common], help="features shared by a few sites")
    p.add_argument("--type", dest="ftype")
    p.add_argument("--min-df", type=int, default=2)
    p.add_argument("--max-df", type=int, default=50)
    p.add_argument("--limit", type=int,
                   help="groups to show (default 50); with --detail: features to list (default 100)")
    p.add_argument("--hosts", help="comma-separated: only features found on all of these sites")
    p.add_argument("--per-type", type=int, help="with --detail: at most this many features per type")
    _view_args(p)

    p = sub.add_parser("clusters", parents=[common], help="groups of sites linked by rare features")
    p.add_argument("--max-df", type=int, default=20)
    p.add_argument("--min-shared", type=int, default=2)
    p.add_argument("--types", help="comma-separated feature types to link on (default: all)")
    p.add_argument("--limit", type=int, default=50)

    p = sub.add_parser("report", parents=[common], help="static HTML report for one site")
    p.add_argument("host")
    p.add_argument("-o", "--output", help="HTML file to write (default: report_<host>.html)")
    p.add_argument("--max-df", type=int, default=50, help="ignore features on more sites than this")
    p.add_argument("--top", type=int, default=5, help="sites listed per category (default 5)")
    p.add_argument("--related", type=int, default=10,
                   help="related sites given a full evidence section (default 10)")
    p.add_argument("--samples", type=int, default=3, help="example features per entry (default 3)")
    p.add_argument("--no-defang", action="store_true",
                   help="show URLs, hosts and emails as found (default: defanged)")
    return ap


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "scan":
            if not os.path.isdir(args.root):
                raise ValueError(f"not a folder: {args.root} (expected a folder containing "
                                 f"one sub-folder per site)")
            cfg = load_config(args.config)
            out = run_scan(args.root, Store(args.db, cfg), cfg, args.workers, args.rescan, args.limit)
        elif args.cmd == "reindex":
            Store(args.db).refresh_df()
            out = {"ok": True}
        else:
            store = Store(args.db, read_only=True)
            if args.cmd == "stats":
                out = store.stats()
            elif args.cmd == "site":
                out = store.site(args.host, args.max_df, args.limit, args.detail, args.samples)
            elif args.cmd == "feature":
                if args.value is None and args.hash_ is None and args.like is None:
                    raise ValueError("give a value, --hash or --like")
                out = store.feature(args.ftype, args.value, args.hash_, args.like, args.limit)
            elif args.cmd == "compare":
                out = store.compare(args.host_a, args.host_b, args.limit, args.detail, args.samples)
            elif args.cmd == "report":
                data = build_report(store, args.host, args.max_df, args.top, args.related,
                                    args.samples)
                path = args.output or f"report_{data['host'].replace('/', '_')}.html"
                with open(path, "w", encoding="utf-8") as f:
                    f.write(render_report(data, args.db, safe=not args.no_defang))
                out = {"written": os.path.abspath(path), "related_sites": len(data["overall"])}
            elif args.cmd == "pivots":
                hosts = args.hosts.split(",") if args.hosts else None
                out = store.pivots(args.ftype, args.min_df, args.max_df, args.limit,
                                   args.detail, hosts, args.samples, args.per_type)
            else:
                types = args.types.split(",") if args.types else None
                out = store.clusters(args.max_df, args.min_shared, types, args.limit)
            for note in store.notes:
                print(f"note: {note}", file=sys.stderr)
    except (KeyError, ValueError, OSError) as err:
        message = err.args[0] if isinstance(err, KeyError) and err.args else err
        print(f"error: {message}", file=sys.stderr)
        return 1
    try:
        sys.stdout.write(_compact(out) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:            # output piped into `head` and closed early
        sys.stderr.close()
    return 0
