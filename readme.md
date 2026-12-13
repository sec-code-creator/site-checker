# sitefp usage

Fingerprints website folders and finds the features they share.

Run every command from inside `sitefp_project`. Each command prints JSON on
stdout (progress, errors and notes go to stderr), so you can redirect to a file or
pipe into `jq`. Short lists and objects are written on one line to keep the
output readable; it is still ordinary JSON.

`pivots`, `site` and `compare` print a **grouped summary** by default: shared
features are counted per type and grouped by the sites that share them, with a
few `samples` of each. Add `--detail` to get the flat one-row-per-feature list
instead (the original output format). See "Drilling down" under `pivots`.

## Setup

```bash
pip install -r requirements.txt
```

Input layout: one folder per site, named by hostname, holding whatever you
have of that site.

```
/path/to/sites/shop.example.com/index.html
/path/to/sites/shop.example.com/css/main.css
/path/to/sites/other.org/index.html
```

## Feature types

| Type | What it is |
|---|---|
| `class`, `id` | A class or id name. `layers` says where it was seen. |
| `attr` | A `data-*` attribute name |
| `cssvar` | A CSS custom property name, e.g. `--brand-colour` |
| `skeleton` | The whole page's tag tree, with text and attributes stripped |
| `subtree` | A DOM subtree of 8 or more elements (a shared component) |
| `path` | A tag path such as `div>ul>li>a` |
| `css_rule` | One CSS rule, normalised so minified and spaced-out versions match |
| `js_snip` | A fingerprint of a run of JS tokens, with variable names and literals ignored |
| `block` | A whole inline script or style, or a whole JS or CSS file |
| `res_url`, `res_host`, `res_name` | A referenced resource: its URL, host and file name. Taken from HTML attributes (`src`, `href`, form `action`, …), CSS `url(...)` / `@import`, and URLs or server-script paths (`send.php`) inside JS strings |
| `ident` | Identifiers that tie sites to a person or account, e.g. `ga:UA-123456-1`. See the list below |
| `text` | A run of 5 words from the visible text, lower-cased. Includes placeholders, `alt`/`title`/`aria-label` and button labels. Any shared passage of 8 or more words is guaranteed to match |
| `word` | One distinct word of the visible text, lower-cased. Rare words (typos, slang, names) are strong links |
| `meta` | The page title, meta description and keywords, and `og:` title / site name, e.g. `title:sign in` |
| `comment` | One HTML, CSS or JS comment. Matching ignores case and spacing |
| `jsstr` | One JS string literal of 8+ characters: messages, selectors, URLs, keys, endpoints |

`ident` values are prefixed by kind:

| Prefix | What it matches |
|---|---|
| `ga`, `ga4`, `gtm`, `gads`, `adsense`, `fbpixel`, `yandex`, `hotjar`, `clarity` | Analytics and advertising account IDs |
| `tg_bot`, `tg_chat`, `tg_user`, `whatsapp`, `discord` | Telegram bot tokens, chat IDs and `t.me/` handles, `wa.me/` numbers, Discord webhooks |
| `btc`, `eth` | Bitcoin (bech32) and Ethereum addresses |
| `google_api`, `recaptcha`, `stripe` | Google API keys, reCAPTCHA site keys, Stripe live publishable keys |
| `email` | Email addresses |
| `generator`, `author` | The `<meta name="generator">` and `<meta name="author">` values |

The patterns are in `IDENT_PATTERNS` in `sitefp/config.py`. Add your own there,
then rescan.

## Terms used in the output

| Field | Meaning |
|---|---|
| `df` | Number of sites that have this feature. Low means rare. |
| `layers` | Where a name was seen: any of `html`, `css`, `js` |
| `hash` | The feature's identifier. Use it with `feature <type> --hash`. |
| `value` | The feature itself, or a readable sample for hashed types (max 120 characters) |
| `score` / `rarity_score` | Sum of `ln(total_sites / df)` over the shared features. Rare features add a lot; a feature on every site adds 0. Only compare scores within one index. |

`--max-df N` on any command means "ignore features found on more than N sites".

## Building the index

```bash
# Scan everything. Skips hosts already indexed, so it is safe to re-run.
python -m sitefp scan /path/to/sites --db fp.duckdb

# Trial run on the first 500 sites
python -m sitefp scan /path/to/sites --db fp.duckdb --limit 500

# Control the number of processes (default: all cores)
python -m sitefp scan /path/to/sites --db fp.duckdb --workers 8

# Re-fingerprint everything, including previously failed sites
python -m sitefp scan /path/to/sites --db fp.duckdb --rescan

# Override values from sitefp/config.py with a JSON file
python -m sitefp scan /path/to/sites --db fp.duckdb --config my_config.json
```

Output:

```json
{ "scanned": 5, "failed": 0, "already_in_store": 0, "seconds": 0.1 }
```

- `scanned`: sites processed in this run.
- `failed`: sites that crashed their worker process. They are stored with an
  error and skipped on later runs unless you use `--rescan`.
- `already_in_store`: hosts that were in the index before this run started.

## stats

```bash
python -m sitefp stats --db fp.duckdb
```

One row per feature type:

- `distinct_features`: number of different features of this type.
- `rows`: total site-feature pairs.
- `unique_to_one_site`: features seen on one site only. These can never link sites.
- `shared_by_2_to_50`: the features most useful as pivots.

## site

```bash
python -m sitefp site shop.example.com --db fp.duckdb
python -m sitefp site shop.example.com --db fp.duckdb --max-df 10
python -m sitefp site shop.example.com --db fp.duckdb --detail --limit 100
```

Output has three parts.

**`summary`**: what was scanned.

| Field | Meaning |
|---|---|
| `files` | Number of HTML, CSS and JS files read |
| `inline_scripts`, `inline_styles` | Inline blocks found in the HTML |
| `has_css`, `has_js` | Whether any CSS or JS was available. If false, missing CSS or JS matches mean "unknown", not "different". |
| `truncated` | Files larger than the 3 MB limit, read only up to that point |
| `errors` | Files that could not be processed (up to 20 listed) |
| `timeout` | True if the site hit the time limit; features found before that are kept |
| `features` | Number of features stored, by type |

**`shared_with`** (default): this site's features that other sites also have
(up to `--max-df`), grouped by the exact set of other sites that have them,
highest `score` first. `shared_features` is the total count and
`shared_with_total` the number of groups (`--limit` groups are shown, default 50).

```json
{
  "hosts": ["b.example"], "df": 2, "features": 41, "score": 28.4,
  "by_type": {
    "class": {"count": 12, "score": 8.3,
              "samples": [{"value": "promo-strip-alt-nw", "hash": "40505820501569438"}]},
    "js_snip": {"count": 29, "score": 20.1, "samples": ["..."]}
  }
}
```

`--samples N` sets how many examples are shown per type (default 5, `0` for
counts only).

**`rarest_shared_features`** (with `--detail`, replaces `shared_with`): the same
features one per row, rarest first, at most `--limit` (default 50). Each entry
gives the `ftype`, `value`, `layers`, `df`, `hash`, and `hosts` (the other sites
with it, up to 25 listed).

```json
{
  "ftype": "class",
  "value": "promo-strip-alt-nw",
  "layers": ["html", "css", "js"],
  "df": 2,
  "hosts": ["b.example"],
  "hash": "40505820501569438"
}
```

**`related_sites`**: the 20 sites sharing the most rarity-weighted features with
this one. `shared` is the number of shared features with `df` at or below
`--max-df`, `score` is their combined rarity, and `types` lists which feature
types the link rests on. A link across several types is stronger evidence than
many features of one type.

## feature

```bash
# By exact value (class, id, attr, cssvar, path, res_url, res_host, res_name, ident,
# word, text, meta). word, text and meta are stored lower-cased.
python -m sitefp feature class promo-strip-alt --db fp.duckdb
python -m sitefp feature ident ga:UA-12345678-1 --db fp.duckdb
python -m sitefp feature res_host cdn.example.net --db fp.duckdb
python -m sitefp feature word acount --db fp.duckdb
python -m sitefp feature ident --like 'tg_%' --db fp.duckdb

# By pattern (% is the wildcard, case-insensitive)
python -m sitefp feature class --like 'promo-%' --db fp.duckdb
python -m sitefp feature ident --like 'email:%' --db fp.duckdb

# By hash (needed for skeleton, subtree, css_rule, js_snip, block, comment, jsstr)
python -m sitefp feature subtree --hash 1234567890 --db fp.duckdb
```

Returns one entry per matching feature with `df`, the full `hosts` list (up to
1,000) and `layers_any`, the layers it was seen in across all those sites.

## compare

```bash
python -m sitefp compare shop.example.com other.org --db fp.duckdb
python -m sitefp compare shop.example.com other.org --db fp.duckdb --detail --limit 200
```

- `rarity_score`: combined rarity of everything the two sites share.
- `by_type`: for each feature type, `in_a` and `in_b` (how many each site has),
  `shared`, and `jaccard` (shared divided by the union; 1.0 means identical sets).
- `shared_by_type` (default): for each feature type with shared features, its
  `count`, `score`, and the rarest few as `samples` (`--samples N`, default 5),
  each with `df`, `hash`, and `layers_a` / `layers_b` showing where each site
  uses a name. Types are ordered by score, so the strongest evidence comes first.
- `rarest_shared_features` (with `--detail`, replaces `shared_by_type`): the
  shared features one per row, rarest first, at most `--limit` (default 50).

Reading `by_type`:

- `skeleton` shared = 1 means the pages have the same overall structure (same template).
- `subtree` shared with `skeleton` = 0 means shared components inside different layouts.
- `js_snip` shared means copied code, even if variables were renamed.
- `text`, `word` and `comment` shared with little shared code means the same
  wording on differently built pages: a sign of the same writer, or copied copy.
- `ident` shared is the strongest single link: the same account, key or contact.
- `path` Jaccard is a rough measure of structural similarity; most paths are common everywhere, so it is rarely 0.

## pivots

```bash
python -m sitefp pivots --db fp.duckdb
python -m sitefp pivots --type js_snip --max-df 5 --db fp.duckdb
python -m sitefp pivots --type subtree --min-df 3 --max-df 20 --detail --limit 200 --db fp.duckdb
python -m sitefp pivots --hosts shop.example.com --samples 0 --db fp.duckdb
```

Features shared by between `--min-df` (default 2) and `--max-df` (default 50)
sites. Every matching feature is counted. The output is:

- `filters`: the options used.
- `total_features` and `by_type`: how many pivots there are, per type.
- `groups`: one entry per exact set of sites sharing features, highest `score`
  first. Each has `hosts`, `df`, `features`, `score` and `by_type`, which gives a
  `count`, `score` and a few `samples` (`value` and `hash`) for each type.
  `groups_total` says how many groups exist; `--limit` sets how many are shown
  (default 50).

```json
{
  "filters": {"type": null, "min_df": 2, "max_df": 50, "hosts": null},
  "total_features": 1110,
  "by_type": {"cssvar": 542, "js_snip": 331, "class": 81, "css_rule": 66, "path": 48, "id": 29, "attr": 11},
  "groups_total": 4,
  "groups": [
    {"hosts": ["bing.com", "google.com"], "df": 2, "features": 1048, "score": 424.9,
     "by_type": {"js_snip": {"count": 308, "score": 124.9,
                             "samples": [{"value": "...", "hash": "12807273822818118065"}]}}}
  ]
}
```

Options:

| Option | Effect |
|---|---|
| `--type T` | Only features of this type |
| `--hosts a,b` | Only features found on all of these sites (they may also be on others) |
| `--samples N` | Examples per type in each group (default 5; `0` = counts only) |
| `--detail` | One row per feature instead of groups: `ftype`, `value`, `df`, `hash`, `layers_any`, `hosts` (up to 25), rarest first, at most `--limit` (default 100) |
| `--per-type N` | With `--detail`: at most N features of each type, so one type cannot fill the list |

With `--detail`, a note on stderr says when the list was cut off
(`note: showing 100 of 1110 features ...`).

### Drilling down

```bash
# 1. Overview: which groups of sites share what
python -m sitefp pivots --db fp.duckdb
# 2. Everything of one type in one group
python -m sitefp pivots --hosts bing.com,google.com --type js_snip --detail --limit 500 --db fp.duckdb
# 3. One feature, by the hash from step 1 or 2
python -m sitefp feature js_snip --hash 12807273822818118065 --db fp.duckdb
# 4. Confirm the pair
python -m sitefp compare bing.com google.com --db fp.duckdb
```

## clusters

```bash
python -m sitefp clusters --db fp.duckdb
python -m sitefp clusters --max-df 10 --min-shared 3 --db fp.duckdb
python -m sitefp clusters --types class,subtree,js_snip --db fp.duckdb
```

Two sites are linked when they share at least `--min-shared` (default 2)
features that each occur on at most `--max-df` (default 20) sites. A cluster is
a group of sites connected by such links, directly or through other members.

- `size`: number of sites in the cluster.
- `hosts`: its members (up to 100 listed).
- `top_shared_features`: the rare features held by the most members, with
  `members_with_it` and `df`.

If clusters are too large or loosely related, lower `--max-df`, raise
`--min-shared`, or restrict `--types`. Because links chain, A and C can be in
one cluster through B without sharing anything directly; `compare` confirms a
specific pair.

## report

```bash
python -m sitefp report shop.example.com --db fp.duckdb                 # writes report_shop.example.com.html
python -m sitefp report shop.example.com --db fp.duckdb -o shop.html --max-df 20 --related 5
```

Writes one self-contained HTML file for a site and prints `{"written": path}`.
Open it in any browser; it needs no network. Sections:

1. **Summary**: what was scanned, with caveats (no CSS/JS available, timeouts,
   truncated files, an index too small for rarity to mean much).
2. **What this page contains**: feature counts per category, and how many are
   shared and rare versus common.
3. **Strongest leads**: every identifier on the page (shared or not, with a
   lookup command), then shared comments, titles/descriptions and the rarest
   shared words.
4. **Related sites at a glance**: a heat map of the 20 most related sites
   against six categories, showing the score and shared count per cell.
5. **Most similar in each category**: the top `--top` (default 5) sites per
   category, each with example evidence.
6. **Evidence per related site**: for the top `--related` (default 10) sites,
   the `compare` table and samples per type, plus the command for the full list.

| Category | Feature types |
|---|---|
| Identity | `ident` |
| Language | `text`, `word`, `meta`, `comment` |
| Code | `js_snip`, `jsstr`, `block`, `css_rule` |
| Naming | `class`, `id`, `attr`, `cssvar` |
| Structure | `skeleton`, `subtree`, `path` |
| Infrastructure | `res_url`, `res_host`, `res_name` |

The report is meant to be opened safely on pages captured from hostile sites:
- every value is HTML-escaped;
- no captured HTML is rendered;
- a Content-Security-Policy blocks scripts and all external loads;
- the only links are to sections within the page;
- URLs, hosts and emails inside values are defanged (`hxxps://evil[.]com`,
  `user[@]mail[.]com`).

Use `--no-defang` to show them as found. Look-up commands use hashes, so they
work on defanged values.

Each related site in section 6 runs one `compare`, so on a large index lower
`--related` for a faster report.

## Querying the database directly

```python
import duckdb
con = duckdb.connect("fp.duckdb", read_only=True)
con.sql("SELECT count(*) FROM sites").show()
```

Tables:

| Table | Columns |
|---|---|
| `sites` | `site_id`, `host`, `summary` (JSON text) |
| `features` | `site_id`, `ftype`, `h` (hash), `value`, `layers`, `n` (occurrences) |
| `df` | `ftype`, `h`, `df` (number of sites with the feature) |

`layers` is stored as a number: 1 = html, 2 = css, 4 = js, added together
(3 = html and css, 7 = all three).

```sql
-- Rows and distinct features per type
SELECT ftype, count(*) AS rows, count(DISTINCT h) AS distinct_features
FROM features GROUP BY ftype ORDER BY rows DESC;

-- Most widespread class names
SELECT value, count(*) AS sites FROM features
WHERE ftype = 'class' GROUP BY value ORDER BY sites DESC LIMIT 20;

-- Analytics IDs, emails and generator tags shared by more than one site
SELECT value, list(host) AS hosts
FROM features JOIN sites USING (site_id)
WHERE ftype = 'ident' GROUP BY value HAVING count(*) >= 2;

-- Classes defined in CSS but not used in HTML, on 2 to 10 sites
SELECT value, count(*) AS sites, list(host) AS hosts
FROM features JOIN sites USING (site_id)
WHERE ftype = 'class' AND layers = 2
GROUP BY value HAVING count(*) BETWEEN 2 AND 10 ORDER BY sites;

-- How widely subtrees are shared (useful for choosing --max-df)
SELECT df AS shared_by_n_sites, count(*) AS features
FROM df WHERE ftype = 'subtree' GROUP BY df ORDER BY df LIMIT 20;

-- Pairs of sites sharing the most rare JS snippets.
-- Keep the df filter: without it the join covers every common feature.
SELECT a.host AS site_a, b.host AS site_b, count(*) AS shared
FROM features fa
JOIN features fb ON fa.ftype = fb.ftype AND fa.h = fb.h AND fa.site_id < fb.site_id
JOIN df d ON d.ftype = fa.ftype AND d.h = fa.h
JOIN sites a ON a.site_id = fa.site_id
JOIN sites b ON b.site_id = fb.site_id
WHERE d.df <= 5 AND fa.ftype = 'js_snip'
GROUP BY ALL ORDER BY shared DESC LIMIT 20;

-- Sites that failed, timed out or had unreadable files
SELECT host, json_extract_string(summary, '$.errors') AS errors
FROM sites
WHERE json_extract_string(summary, '$.failed') = 'true'
   OR json_extract_string(summary, '$.timeout') = 'true'
   OR json_array_length(summary, '$.errors') > 0;

-- Sites with the most class names
SELECT host, CAST(json_extract(summary, '$.features.class') AS INTEGER) AS classes
FROM sites ORDER BY classes DESC NULLS LAST LIMIT 20;
```

## Limits to keep in mind

- A single shared rare feature is a lead, not proof. Check the pair with `compare`.
- Each site keeps at most 20,000 features per type, and at most 2,000 per file
  for `subtree`, `path`, `css_rule` and `js_snip`. When a cap applies, the same
  members are chosen on every site, so shared content still matches, but
  `jaccard` becomes an estimate.
- Class names used only inside JS strings, with no matching HTML or CSS on the
  same site, are not recorded as `class` (the string itself is still a `jsstr`).
- Language features are exact-match after lower-casing: translated or
  reworded text does not match. A long shared passage produces many `text`
  features, so wording can dominate a `score`; compare by type to judge.
- Text in images, or text a page builds at runtime from encoded data, is not seen.
- All limits and parameters are in `sitefp/config.py`. Changing a fingerprint
  parameter needs a `--rescan` so that all sites are comparable.
- Indexes built before the language features (schema 1) have none of `text`,
  `word`, `meta`, `comment`, `jsstr`, the new `ident` kinds, or JS/CSS URLs.
  Rebuild with `scan … --rescan`.
