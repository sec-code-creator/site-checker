"""Static HTML report for one site: what it shares, with whom, by category.

    python -m sitefp report shop.example.com --db fp.duckdb -o shop.html

The file is self-contained and safe to open on analysis machines: every value
is HTML-escaped, nothing external is loaded, there is no script (a CSP forbids
it), captured HTML is never rendered, and URLs / emails / hosts inside feature
values are defanged (hxxps://evil[.]com, user[@]mail[.]com).
"""
import datetime
import html
import json
import re
import shlex

# Feature types grouped into the categories the report is organised by.
CATEGORIES = {
    "identity": ("Identity", ("ident",),
                 "Accounts, keys and contacts: analytics IDs, Telegram, wallets, emails"),
    "language": ("Language", ("text", "word", "meta", "comment"),
                 "Wording: visible text, rare words, titles, comments"),
    "code": ("Code", ("js_snip", "jsstr", "block", "css_rule"),
             "Copied JS and CSS, string literals, whole scripts and stylesheets"),
    "naming": ("Naming", ("class", "id", "attr", "cssvar"),
               "Class, id, data-attribute and CSS variable names"),
    "structure": ("Structure", ("skeleton", "subtree", "path"),
                  "Page layout and components, ignoring text"),
    "infra": ("Infrastructure", ("res_url", "res_host", "res_name"),
              "Referenced URLs, hosts and files: CDNs, endpoints, assets"),
}
_CAT_OF = {t: key for key, (_, types, _) in CATEGORIES.items() for t in types}
_CASE = "CASE " + " ".join(f"WHEN {{col}} IN ({', '.join(repr(t) for t in types)}) THEN '{key}'"
                           for key, (_, types, _) in CATEGORIES.items()) + " ELSE 'other' END"

_URL = re.compile(r"\b((?:https?|ftp)://)([^/\s\"'<>]+)", re.I)
_EMAIL = re.compile(r"\b([\w.%+-]+)@([\w-]+(?:\.[\w-]+)+)\b")


# ------------------------------------------------------------------ data

def build(store, host: str, max_df: int = 50, top: int = 5, related: int = 10,
          samples: int = 3) -> dict:
    """Collect everything the report shows, as plain data."""
    sid = store._site_id(host)
    n = store._n_sites()
    p = {"sid": sid, "max_df": max_df, "n": n}
    summary = store.con.execute("SELECT summary FROM sites WHERE site_id = ?", [sid]).fetchone()[0]

    counts = store._rows("""
        SELECT m.ftype, count(*) AS total,
               count(*) FILTER (WHERE d.df BETWEEN 2 AND $max_df) AS shared_rare,
               count(*) FILTER (WHERE d.df > $max_df) AS common
        FROM features m JOIN df d USING (ftype, h)
        WHERE m.site_id = $sid GROUP BY m.ftype""", {"sid": sid, "max_df": max_df})

    overall = store._related(p)
    rel_hosts = [r["host"] for r in overall]
    by_cat = _category_matches(store, p, top, samples, rel_hosts)

    leads = {
        "ident": _features(store, sid, ["ident"], 1, max_df, 60),
        "comment": _features(store, sid, ["comment"], 2, max_df, 25),
        "meta": _features(store, sid, ["meta"], 2, max_df, 25),
        "word": _features(store, sid, ["word"], 2, min(max_df, 10), 40),
    }
    common_idents = store._tidy(store._rows("""
        SELECT m.ftype, m.value, m.h, d.df FROM features m JOIN df d USING (ftype, h)
        WHERE m.site_id = $sid AND m.ftype = 'ident' AND d.df > $max_df
        ORDER BY d.df DESC LIMIT 25""", {"sid": sid, "max_df": max_df}))

    pairs = [store.compare(host, other, samples=samples) for other in rel_hosts[:related]]

    return {"host": host.lower(), "n_sites": n, "max_df": max_df,
            "generated": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
            "summary": json.loads(summary), "counts": counts,
            "overall": overall, "by_category": by_cat, "leads": leads,
            "common_idents": common_idents, "pairs": pairs}


def _category_matches(store, p, top, samples, rel_hosts) -> dict:
    """{category: [{host, shared, score, types, samples}]} for the top hosts per
    category, plus every overall-related host (for the heat map)."""
    rows = store._rows(f"""
        WITH mine AS (
            SELECT m.ftype, m.h, m.value, d.df FROM features m JOIN df d USING (ftype, h)
            WHERE m.site_id = $sid AND d.df BETWEEN 2 AND $max_df),
        pairs AS (
            SELECT s.host, {_CASE.format(col='t.ftype')} AS category, t.ftype, t.h, t.value, t.df,
                   ln($n / t.df) AS w
            FROM mine t
            JOIN features o ON o.ftype = t.ftype AND o.h = t.h AND o.site_id <> $sid
            JOIN sites s ON s.site_id = o.site_id)
        SELECT category, host, count(*) AS shared, sum(w) AS score,
               list(DISTINCT ftype ORDER BY ftype) AS types,
               list({{'ftype': ftype, 'value': value, 'df': df, 'h': h}}
                    ORDER BY df, ftype, value)[1:$samples] AS samples
        FROM pairs GROUP BY category, host
        QUALIFY row_number() OVER (PARTITION BY category ORDER BY sum(w) DESC, host) <= $top
             OR host IN (SELECT unnest($rel))""",
                       {**p, "top": top, "samples": samples, "rel": rel_hosts or [""]})
    out = {}
    for r in rows:
        r["samples"] = store._tidy(r["samples"])
        out.setdefault(r["category"], []).append(store._tidy([r])[0])
    for key in out:
        out[key].sort(key=lambda r: (-r["score"], r["host"]))
    return out


def _features(store, sid, ftypes, min_df, max_df, limit) -> list:
    """This site's features of the given types, rarest first, with the other hosts."""
    rows = store._rows("""
        WITH mine AS (
            SELECT m.ftype, m.value, m.h, d.df FROM features m JOIN df d USING (ftype, h)
            WHERE m.site_id = $sid AND m.ftype IN (SELECT unnest($ftypes))
              AND d.df BETWEEN $min_df AND $max_df
            ORDER BY d.df, m.ftype, m.value LIMIT $limit)
        SELECT t.ftype, t.value, t.h, t.df,
               list(s.host ORDER BY s.host) FILTER (WHERE s.host IS NOT NULL) AS hosts
        FROM mine t
        LEFT JOIN features o ON o.ftype = t.ftype AND o.h = t.h AND o.site_id <> $sid
        LEFT JOIN sites s ON s.site_id = o.site_id
        GROUP BY ALL ORDER BY t.df, t.ftype, t.value""",
                       {"sid": sid, "ftypes": list(ftypes), "min_df": min_df,
                        "max_df": max_df, "limit": limit})
    for r in rows:
        r["hosts"] = r["hosts"] or []
    return store._tidy(rows)


# ------------------------------------------------------------------ rendering

def defang(text: str) -> str:
    """hxxps://evil[.]com/x and user[@]mail[.]com, so nothing is clickable."""
    text = _URL.sub(lambda m: m.group(1).lower().replace("http", "hxxp").replace("ftp", "fxp")
                    + m.group(2).replace(".", "[.]"), text)
    return _EMAIL.sub(lambda m: f"{m.group(1)}[@]{m.group(2).replace('.', '[.]')}", text)


def _value(ftype: str, value: str, safe: bool) -> str:
    if safe:
        if ftype in ("res_host", "res_url"):
            hostpart, sep, rest = value.partition("/")
            value = hostpart.replace(".", "[.]") + sep + rest
        value = defang(value)
    return html.escape(value or "")


def render(data: dict, db: str = "fp.duckdb", safe: bool = True) -> str:
    e = html.escape
    host = data["host"]
    q = shlex.quote

    def cmd(*parts):
        return e(" ".join(["python -m sitefp", *parts, "--db", q(db)]))

    def val(f):
        return _value(f["ftype"], f.get("value") or "", safe)

    def hosts_html(hosts, df):
        more = max(df - 1 - len(hosts), 0)
        chips = "".join(f'<span class="chip">{e(h)}</span>' for h in hosts) or \
            '<span class="muted">only this site</span>'
        return chips + (f' <span class="muted">+{more} more</span>' if more else "")

    parts = [_HEAD.replace("{title}", e(f"sitefp · {host}"))]

    # --- header and summary
    s = data["summary"]
    files = s.get("files", {})
    caveats = []
    if not s.get("has_css"):
        caveats.append("No CSS was available: missing CSS matches mean unknown, not different.")
    if not s.get("has_js"):
        caveats.append("No JS was available: missing JS matches mean unknown, not different.")
    if s.get("timeout"):
        caveats.append("The scan hit the time limit; only part of the site was fingerprinted.")
    if s.get("failed"):
        caveats.append("The scan of this site failed.")
    if s.get("truncated"):
        caveats.append(f"{s['truncated']} file(s) were larger than the size limit and were cut short.")
    if data["n_sites"] < 1000:
        caveats.append(f"The index holds only {data['n_sites']} sites, so “rare” is not "
                       f"yet meaningful: common words and code can look rare.")
    parts.append(f"""
<header>
  <h1>{e(host)}</h1>
  <p class="muted">Index of {data['n_sites']:,} sites · features counted as rare when on
  at most {data['max_df']} sites · generated {e(data['generated'])}</p>
</header>
<section class="stats">
  <div><b>{sum(files.values()) if files else 0}</b><span>files read
    ({files.get('html', 0)} html, {files.get('css', 0)} css, {files.get('js', 0)} js)</span></div>
  <div><b>{s.get('inline_scripts', 0)}/{s.get('inline_styles', 0)}</b><span>inline scripts / styles</span></div>
  <div><b>{sum(c['total'] for c in data['counts']):,}</b><span>features</span></div>
  <div><b>{sum(c['shared_rare'] for c in data['counts']):,}</b><span>shared and rare</span></div>
  <div><b>{len(data['overall'])}</b><span>related sites shown</span></div>
</section>""")
    if caveats:
        parts.append('<ul class="caveats">' + "".join(f"<li>{e(c)}</li>" for c in caveats) + "</ul>")
    if s.get("errors"):
        parts.append("<details><summary>Scan errors</summary><ul>" +
                     "".join(f"<li><code>{e(x)}</code></li>" for x in s["errors"]) + "</ul></details>")

    # --- feature counts by category
    by_type = {c["ftype"]: c for c in data["counts"]}
    rows = []
    for key, (label, types, desc) in CATEGORIES.items():
        present = [by_type[t] for t in types if t in by_type]
        total = sum(c["total"] for c in present)
        shared = sum(c["shared_rare"] for c in present)
        common = sum(c["common"] for c in present)
        detail = ", ".join(f"{c['ftype']} {c['total']:,}" for c in present) or "none"
        rows.append(f"<tr><th>{label}</th><td class='num'>{total:,}</td><td class='num'>{shared:,}</td>"
                    f"<td class='num'>{common:,}</td><td class='muted'>{e(detail)}</td></tr>")
    parts.append(f"""
<h2>What this page contains</h2>
<div class="scroll"><table>
<thead><tr><th>Category</th><th>Features</th><th>Shared &amp; rare</th><th>Common</th><th>By type</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
<p class="muted small">Unique features (on this site only) are the rest. They cannot link
sites now but will if a sibling is added to the index.</p>""")

    # --- leads
    parts.append("<h2>Strongest leads</h2>")
    idents = data["leads"]["ident"]
    if idents:
        trs = "".join(
            f"<tr><td><code>{val(f)}</code></td><td class='num'>{f['df']}</td>"
            f"<td>{hosts_html(f['hosts'], f['df'])}</td>"
            f"<td><code class='cmd'>{cmd('feature', 'ident', '--hash', f['hash'])}</code></td></tr>"
            for f in idents)
        parts.append(f"""<h3>Identifiers</h3>
<p class="muted small">Accounts, keys and contacts found on this page. Shared ones are the
strongest single links; ones on this site only are still worth searching for elsewhere.</p>
<div class="scroll"><table><thead><tr><th>Identifier</th><th>Sites</th><th>Shared with</th>
<th>Look up</th></tr></thead><tbody>{trs}</tbody></table></div>""")
    else:
        parts.append('<p class="muted">No identifiers (analytics IDs, contacts, keys, emails) '
                     'appear on this page with at most the rare threshold.</p>')
    if data["common_idents"]:
        parts.append("<details><summary>Common identifiers (on more than "
                     f"{data['max_df']} sites)</summary><ul>" +
                     "".join(f"<li><code>{val(f)}</code> <span class='muted'>on {f['df']:,} sites"
                             f"</span></li>" for f in data["common_idents"]) + "</ul></details>")

    for key, title, note in (
            ("comment", "Shared comments", "Developer comments found on other sites too."),
            ("meta", "Shared titles and descriptions", ""),
            ("word", "Rarest shared words", "Words found on at most 10 sites: typos, names, slang.")):
        items = data["leads"][key]
        if not items:
            continue
        trs = "".join(f"<tr><td><code>{val(f)}</code></td><td class='num'>{f['df']}</td>"
                      f"<td>{hosts_html(f['hosts'], f['df'])}</td></tr>" for f in items)
        parts.append(f"<h3>{title}</h3>" + (f'<p class="muted small">{note}</p>' if note else "") +
                     f"<div class='scroll'><table><thead><tr><th>Value</th><th>Sites</th>"
                     f"<th>Shared with</th></tr></thead><tbody>{trs}</tbody></table></div>")

    # --- heat map: related sites x categories
    cats = data["by_category"]
    if data["overall"]:
        score_of = {(k, r["host"]): r for k, rs in cats.items() for r in rs}
        col_max = {k: max((r["score"] for r in rs), default=0) or 1 for k, rs in cats.items()}
        head = "".join(f"<th title='{e(desc)}'>{label}</th>" for label, _, desc in CATEGORIES.values())
        trs = []
        for r in data["overall"]:
            cells = []
            for key in CATEGORIES:
                m = score_of.get((key, r["host"]))
                if m:
                    a = round(0.12 + 0.78 * m["score"] / col_max[key], 2)
                    cells.append(f"<td class='heat' style='--a:{a}' title='{m['shared']} shared: "
                                 f"{e(', '.join(m['types']))}'>{m['score']:.1f}"
                                 f"<small>{m['shared']}</small></td>")
                else:
                    cells.append("<td class='heat none'>·</td>")
            trs.append(f"<tr><th><a href='#pair-{e(r['host'])}'>{e(r['host'])}</a></th>"
                       f"<td class='num'><b>{r['score']:.1f}</b></td>{''.join(cells)}</tr>")
        parts.append(f"""
<h2>Related sites at a glance</h2>
<p class="muted small">Each cell is the rarity score of what the two sites share in that
category, with the number of shared features underneath. Darker means stronger within the
column. A link resting on several categories is stronger evidence than a big number in one;
a big Code or Structure score alone often means a shared template or kit.</p>
<div class="scroll"><table class="heatmap"><thead><tr><th>Site</th><th>Total</th>{head}</tr></thead>
<tbody>{''.join(trs)}</tbody></table></div>""")
    else:
        parts.append("<h2>Related sites</h2><p class='muted'>No other site shares a rare feature "
                     "with this one.</p>")

    # --- most similar per category
    cards = []
    for key, (label, _, desc) in CATEGORIES.items():
        top = cats.get(key, [])[:5]                    # already sorted by score
        if not top:
            cards.append(f"<div class='card'><h3>{label}</h3><p class='muted small'>{e(desc)}</p>"
                         f"<p class='muted'>Nothing shared.</p></div>")
            continue
        best = top[0]["score"] or 1
        items = []
        for r in top:
            ev = "".join(f"<li><span class='tag'>{e(x['ftype'])}</span><code>{val(x)}</code></li>"
                         for x in r["samples"])
            items.append(f"<li><div class='row'><b>{e(r['host'])}</b>"
                         f"<span class='muted'>{r['shared']} shared · {r['score']:.1f}</span></div>"
                         f"<div class='bar'><i style='width:{100 * r['score'] / best:.0f}%'></i></div>"
                         f"<ul class='ev'>{ev}</ul></li>")
        cards.append(f"<div class='card'><h3>{label}</h3><p class='muted small'>{e(desc)}</p>"
                     f"<ol>{''.join(items)}</ol></div>")
    parts.append("<h2>Most similar in each category</h2><div class='cards'>" + "".join(cards) + "</div>")

    # --- per related site evidence
    if data["pairs"]:
        parts.append("<h2>Evidence per related site</h2>")
    for cmp in data["pairs"]:
        other = cmp["b"]
        bt = "".join(f"<tr><th>{e(r['ftype'])}</th><td class='num'>{r['in_a']:,}</td>"
                     f"<td class='num'>{r['in_b']:,}</td><td class='num'>{r['shared']:,}</td>"
                     f"<td class='num'>{r['jaccard']:.3f}</td></tr>" for r in cmp["by_type"])
        ev = []
        for ftype, entry in cmp["shared_by_type"].items():
            samples_html = "".join(f"<li><code>{val({'ftype': ftype, **x})}</code> "
                                   f"<span class='muted'>on {x['df']} sites</span></li>"
                                   for x in entry.get("samples", []))
            ev.append(f"<div class='evtype'><div class='row'><b>{e(ftype)}</b>"
                      f"<span class='muted'>{entry['count']:,} shared · {entry['score']:.1f}</span></div>"
                      f"<ul>{samples_html}</ul></div>")
        parts.append(f"""
<details id="pair-{e(other)}" class="pair"><summary><b>{e(other)}</b>
<span class="muted">rarity score {cmp['rarity_score']:.1f}</span></summary>
<div class="pairbody">
<div class="scroll"><table><thead><tr><th>Type</th><th>{e(host)}</th><th>{e(other)}</th><th>Shared</th>
<th>Jaccard</th></tr></thead><tbody>{bt}</tbody></table></div>
<div class="evgrid">{''.join(ev) or '<p class="muted">Nothing shared.</p>'}</div>
<p class="small">Full list: <code class="cmd">{cmd('compare', q(host), q(other), '--detail', '--limit', '500')}</code></p>
</div></details>""")

    parts.append(f"""
<footer>
<h2>How to read this</h2>
<ul>
<li><b>Score</b> is the sum of ln(sites in index / sites with the feature) over shared features.
Rare features count a lot, a feature on every site counts 0. Compare scores only within one report.</li>
<li>One shared rare feature is a lead, not proof. Several categories agreeing is much stronger.</li>
<li>Many correlated matches from one copied file or template inflate Code, Naming and Structure.
Shared <b>Identity</b> and <b>Language</b> evidence is harder to explain away.</li>
<li>Values are shortened to 120 characters{', and URLs, hosts and emails are defanged' if safe else ''}.
Look features up by hash with the commands shown.</li>
</ul>
<p class="small">Overview of the whole index: <code class="cmd">{cmd('pivots', '--hosts', q(host))}</code></p>
</footer>
</main></body></html>""")
    return "\n".join(parts)


_HEAD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy"
      content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer">
<title>{title}</title>
<style>
:root { --bg:#e6e7ea; --panel:#f4f4f6; --fg:#16161c; --muted:#5d5f6b; --line:#c3c5cc;
        --pink:#ff1f8f; --pink-ink:#c4006a; --pink-rgb:255 31 143; --lime:#b8ff1f; --lime-soft:#e6ffb3;
        --grid:rgb(22 22 28 / .045); color-scheme:light; }
* { box-sizing:border-box; }
body { margin:0; color:var(--fg); background-color:var(--bg);
       background-image:linear-gradient(var(--grid) 1px, transparent 1px),
                        linear-gradient(90deg, var(--grid) 1px, transparent 1px);
       background-size:28px 28px;
       font:14px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
main { max-width:1200px; margin:0 auto; padding:28px 16px 64px; }
header { border-left:6px solid var(--pink); padding:6px 0 10px 16px; margin-bottom:8px;
         box-shadow:inset 0 -3px 0 var(--lime); }
h1, h2, h3, thead th, .stats b, summary b, .tag {
     font-family:ui-monospace, "JetBrains Mono", "Cascadia Code", SFMono-Regular, Menlo, Consolas, monospace; }
h1 { font-size:28px; margin:0 0 4px; word-break:break-all; letter-spacing:-.01em; }
h1::before { content:"// "; color:var(--pink); }
h2 { font-size:15px; text-transform:uppercase; letter-spacing:.14em; margin:40px 0 12px;
     padding:6px 12px; background:var(--fg); color:var(--lime); display:inline-block;
     clip-path:polygon(0 0, calc(100% - 12px) 0, 100% 100%, 0 100%); padding-right:28px; }
h2::before { content:"▸ "; color:var(--pink); }
h3 { font-size:13.5px; text-transform:uppercase; letter-spacing:.08em; margin:22px 0 6px; color:var(--pink-ink); }
a { color:var(--pink-ink); text-decoration:none; border-bottom:1px dashed var(--pink); }
code { font:12.5px/1.4 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; word-break:break-all; }
.muted { color:var(--muted); } .small { font-size:12.5px; }
.stats { display:flex; flex-wrap:wrap; gap:10px; margin:18px 0; }
.stats div { background:var(--panel); border:1px solid var(--line); border-top:3px solid var(--pink);
             padding:10px 14px; min-width:140px; flex:1;
             clip-path:polygon(0 0, 100% 0, 100% calc(100% - 10px), calc(100% - 10px) 100%, 0 100%); }
.stats b { display:block; font-size:22px; }
.stats span { color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.05em; }
.caveats { background:var(--lime-soft); border:1px solid var(--fg); border-left:6px solid var(--lime);
           padding:10px 14px 10px 30px; margin:12px 0; }
.scroll { overflow-x:auto; }
table { border-collapse:collapse; width:100%; background:var(--panel); border:1px solid var(--line); }
th, td { text-align:left; padding:6px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
thead th { font-size:11.5px; color:var(--fg); font-weight:700; white-space:nowrap; text-transform:uppercase;
           letter-spacing:.06em; background:var(--lime); border-bottom:2px solid var(--fg); }
tbody tr:nth-child(even) { background:rgb(22 22 28 / .025); }
td.num, th.num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
.chip { display:inline-block; background:var(--fg); color:var(--lime); padding:0 8px; margin:1px 3px 1px 0;
        font-size:12px; font-family:ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.cmd { color:var(--muted); font-size:11.5px; }
.heatmap td.heat { text-align:center; font-variant-numeric:tabular-nums; font-weight:600;
                   background:rgb(var(--pink-rgb) / var(--a)); min-width:84px; }
.heatmap td.heat small { display:block; font-size:11px; font-weight:400; opacity:.8; }
.heatmap td.none { background:transparent; color:var(--line); }
.heatmap tbody th { white-space:nowrap; }
.cards { display:grid; grid-template-columns:repeat(auto-fill, minmax(320px, 1fr)); gap:14px; }
.card { background:var(--panel); border:1px solid var(--line); border-top:3px solid var(--fg);
        padding:4px 14px 12px;
        clip-path:polygon(0 0, calc(100% - 14px) 0, 100% 14px, 100% 100%, 0 100%); }
.card h3 { color:var(--fg); } .card h3::after { content:" _"; color:var(--pink); }
.card ol { padding-left:20px; margin:6px 0 0; } .card ol > li { margin-bottom:10px; }
.card ol > li::marker { color:var(--pink-ink); font-weight:700; }
.row { display:flex; justify-content:space-between; gap:8px; flex-wrap:wrap; }
.bar { height:6px; background:var(--line); margin:3px 0 4px; }
.bar i { display:block; height:100%; background:linear-gradient(90deg, var(--pink), var(--lime)); }
.ev { list-style:none; padding:0; margin:0; font-size:12.5px; }
.ev li { margin:2px 0; }
.tag { display:inline-block; font-size:10.5px; color:var(--fg); background:var(--lime);
       padding:0 5px; margin-right:6px; text-transform:uppercase; letter-spacing:.04em; }
details { background:var(--panel); border:1px solid var(--line); border-left:4px solid var(--pink); margin:8px 0; }
details[open] { border-left-color:var(--lime); }
details > summary { cursor:pointer; padding:8px 12px; }
details > summary::marker { color:var(--pink); }
details > ul { margin:0 0 10px; }
.pairbody { padding:0 12px 12px; }
.evgrid { display:grid; grid-template-columns:repeat(auto-fill, minmax(280px, 1fr)); gap:10px; margin-top:12px; }
.evtype { border:1px solid var(--line); border-top:2px solid var(--pink); padding:6px 10px; background:var(--bg); }
.evtype ul { padding-left:16px; margin:4px 0 0; font-size:12.5px; }
footer { margin-top:44px; } footer li { margin:4px 0; }
footer li::marker { color:var(--pink); }
</style></head><body><main>
"""
