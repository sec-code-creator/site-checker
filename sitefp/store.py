"""DuckDB index and the queries over it.

Tables
  sites(site_id, host, summary)                    summary is a JSON string
  features(site_id, ftype, h, value, layers, n)    one row per site per feature
  df(ftype, h, df)                                 number of sites with each feature

"Rarity" everywhere is ln(total_sites / df): a feature on every site scores 0.
The file is an ordinary DuckDB database, so ad-hoc SQL works too:
    duckdb fp.duckdb "SELECT ftype, count(*) FROM features GROUP BY 1"
"""
import csv
import json
import os
import sys
import tempfile

import duckdb

from .config import SCHEMA_VERSION
from .features import h64, layer_names

# Feature types whose stored value is the exact thing that was hashed, so they
# can be looked up by value. Others are looked up by the hash shown in output.
NAMED_TYPES = {"class", "id", "attr", "cssvar", "path", "res_url", "res_host", "res_name", "ident",
               "word", "text", "meta"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key VARCHAR, value VARCHAR);
CREATE TABLE IF NOT EXISTS sites(site_id INTEGER, host VARCHAR, summary VARCHAR);
CREATE TABLE IF NOT EXISTS features(site_id INTEGER, ftype VARCHAR, h UBIGINT,
                                    value VARCHAR, layers UTINYINT, n INTEGER);
CREATE TABLE IF NOT EXISTS df(ftype VARCHAR, h UBIGINT, df INTEGER);
"""
_CSV_COLUMNS = ("{'site_id':'INTEGER','ftype':'VARCHAR','h':'UBIGINT',"
                "'value':'VARCHAR','layers':'UTINYINT','n':'INTEGER'}")


class Store:
    def __init__(self, path: str, cfg=None, read_only=False):
        self.con = duckdb.connect(path, read_only=read_only)
        self.notes = []                # messages for the user about the last query (stderr)
        if read_only:
            return
        self.con.execute(_SCHEMA)
        if cfg is not None:
            self._check_meta(cfg)

    def _check_meta(self, cfg):
        """Remember the settings the index was built with; warn if they change."""
        current = json.dumps({"schema": SCHEMA_VERSION, "config": json.loads(cfg.to_json())},
                             sort_keys=True)
        row = self.con.execute("SELECT value FROM meta WHERE key='build'").fetchone()
        if row is None:
            self.con.execute("INSERT INTO meta VALUES ('build', ?)", [current])
        elif row[0] != current:
            print("warning: config differs from the one this index was built with; "
                  "mixing settings makes sites less comparable (use --rescan).", file=sys.stderr)

    # ------------------------------------------------------------ writing

    def hosts(self) -> set:
        return {r[0] for r in self.con.execute("SELECT host FROM sites").fetchall()}

    def add_sites(self, results: list):
        """Insert scan results in one transaction, replacing any existing copies."""
        con = self.con
        next_id = con.execute("SELECT coalesce(max(site_id), 0) + 1 FROM sites").fetchone()[0]
        fd, tmp = tempfile.mkstemp(suffix=".csv")
        try:
            site_rows = []
            with os.fdopen(fd, "w", newline="", encoding="utf-8", errors="replace") as f:
                writer = csv.writer(f, lineterminator="\n")
                for site_id, res in enumerate(results, next_id):
                    site_rows.append((site_id, res["host"], json.dumps(res["summary"])))
                    writer.writerows((site_id, *row) for row in res["rows"])
            hosts = [r[1] for r in site_rows]
            con.execute("BEGIN")
            con.execute("DELETE FROM features WHERE site_id IN "
                        "(SELECT site_id FROM sites WHERE host IN (SELECT unnest(?)))", [hosts])
            con.execute("DELETE FROM sites WHERE host IN (SELECT unnest(?))", [hosts])
            con.executemany("INSERT INTO sites VALUES (?, ?, ?)", site_rows)
            if os.path.getsize(tmp):
                con.execute(f"INSERT INTO features SELECT * FROM read_csv(?, header=false, "
                            f"auto_detect=false, delim=',', quote='\"', escape='\"', "
                            f"columns={_CSV_COLUMNS})", [tmp])
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        finally:
            os.unlink(tmp)

    def refresh_df(self):
        """Recount how many sites carry each feature. Run after any scan."""
        self.con.execute("CREATE OR REPLACE TABLE df AS "
                         "SELECT ftype, h, count(*)::INTEGER AS df FROM features GROUP BY ftype, h")

    # ------------------------------------------------------------ helpers

    def _rows(self, sql: str, params=None) -> list:
        cur = self.con.execute(sql, params or {})
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]

    def _site_id(self, host: str) -> int:
        row = self.con.execute("SELECT site_id FROM sites WHERE host = ?", [host.lower()]).fetchone()
        if row is None:
            raise KeyError(f"site not in index: {host}")
        return row[0]

    def _n_sites(self) -> int:
        return max(self.con.execute("SELECT count(*) FROM sites").fetchone()[0], 1)

    @staticmethod
    def _tidy(rows: list, max_hosts: int = 25) -> list:
        """Make rows JSON-friendly: hash as text, layers as names, host lists capped."""
        for row in rows:
            if "h" in row:
                row["hash"] = str(row.pop("h"))
            for key in [k for k in row if k.startswith("layers")]:
                row[key] = layer_names(row[key] or 0)
            if "hosts" in row:
                row["hosts"] = sorted(row["hosts"])[:max_hosts]
            if "score" in row:
                row["score"] = round(row["score"], 3)
        return rows

    def _grouped(self, base_sql: str, params: dict, samples: int,
                 sample_cols=("value", "h")) -> dict:
        """Summarise features into groups, with a count and samples for each type.

        base_sql must return one row per feature with the columns
        grp (group key, e.g. a host list), ftype, h, value, df and w (rarity weight).
        Returns {group_key_tuple: {"features", "score", "by_type": {ftype: {...}}}}.
        Samples are the rarest features of each type, ties broken by value.
        """
        samples = max(samples, 0)
        struct = ", ".join(f"'{c}': {c}" for c in sample_cols)
        rows = self._rows(f"""
            WITH base AS ({base_sql})
            SELECT grp, ftype, count(*) AS count, sum(w) AS score,
                   list({{{struct}}} ORDER BY df, value, h)[1:$samples] AS samples
            FROM base GROUP BY grp, ftype ORDER BY ftype""", {**params, "samples": samples})
        groups = {}
        for r in rows:
            g = groups.setdefault(tuple(r["grp"]), {"features": 0, "score": 0.0, "by_type": {}})
            g["features"] += r["count"]
            g["score"] += r["score"]
            entry = {"count": r["count"], "score": round(r["score"], 3)}
            if samples > 0:
                entry["samples"] = self._tidy(r["samples"])
            g["by_type"][r["ftype"]] = entry
        for g in groups.values():
            g["score"] = round(g["score"], 3)
            g["by_type"] = dict(sorted(g["by_type"].items(), key=lambda kv: (-kv[1]["score"], kv[0])))
        return groups

    @staticmethod
    def _ranked_groups(groups: dict, df_offset: int, limit: int) -> list:
        """Groups keyed by host list -> list sorted by score, highest first."""
        ranked = sorted(groups.items(), key=lambda kv: (-kv[1]["score"], kv[0]))[:limit]
        return [{"hosts": list(hosts), "df": len(hosts) + df_offset, **g} for hosts, g in ranked]

    def _host_filter(self, hosts) -> list:
        """Normalise and validate a --hosts list (raises KeyError for unknown hosts)."""
        hosts = sorted({h.strip().lower() for h in hosts or [] if h.strip()})
        for host in hosts:
            self._site_id(host)
        return hosts

    # ------------------------------------------------------------ queries

    def stats(self) -> dict:
        return {
            "sites": self.con.execute("SELECT count(*) FROM sites").fetchone()[0],
            "by_type": self._rows(
                "SELECT ftype, count(*) AS distinct_features, sum(df) AS rows, "
                "count(*) FILTER (WHERE df = 1) AS unique_to_one_site, "
                "count(*) FILTER (WHERE df BETWEEN 2 AND 50) AS shared_by_2_to_50 "
                "FROM df GROUP BY ftype ORDER BY ftype"),
        }

    def site(self, host: str, max_df: int = 50, limit: int = 50, detail: bool = False,
             samples: int = 5) -> dict:
        """A site's summary, the features it shares, and its closest sites.

        By default shared features are grouped by the set of other sites that
        have them (`shared_with`); detail=True lists them one by one instead
        (`rarest_shared_features`, at most `limit`).
        """
        sid = self._site_id(host)
        p = {"sid": sid, "max_df": max_df, "limit": limit, "n": self._n_sites()}
        summary = self.con.execute("SELECT summary FROM sites WHERE site_id = ?", [sid]).fetchone()[0]
        related = self._related(p)
        out = {"host": host.lower(), "summary": json.loads(summary)}
        if not detail:
            groups = self._grouped("""
                SELECT list(s.host ORDER BY s.host) AS grp, m.ftype, m.h, m.value, d.df,
                       ln($n / d.df) AS w
                FROM features m JOIN df d USING (ftype, h)
                JOIN features o ON o.ftype = m.ftype AND o.h = m.h AND o.site_id <> $sid
                JOIN sites s ON s.site_id = o.site_id
                WHERE m.site_id = $sid AND d.df BETWEEN 2 AND $max_df
                GROUP BY m.ftype, m.h, m.value, d.df""",
                                   {k: p[k] for k in ("sid", "max_df", "n")}, samples)
            out["shared_features"] = sum(g["features"] for g in groups.values())
            out["shared_with_total"] = len(groups)
            out["shared_with"] = self._ranked_groups(groups, 1, limit)
            out["related_sites"] = related
            return out
        pivots = self._rows("""
            WITH top AS (
                SELECT m.ftype, m.h, m.value, m.layers, d.df
                FROM features m JOIN df d USING (ftype, h)
                WHERE m.site_id = $sid AND d.df BETWEEN 2 AND $max_df
                ORDER BY d.df, m.ftype, m.h LIMIT $limit)
            SELECT t.ftype, t.value, t.layers, t.df, t.h, list(s.host) AS hosts
            FROM top t
            JOIN features o ON o.ftype = t.ftype AND o.h = t.h AND o.site_id <> $sid
            JOIN sites s ON s.site_id = o.site_id
            GROUP BY ALL ORDER BY t.df, t.ftype, t.value""",
                            {k: p[k] for k in ("sid", "max_df", "limit")})
        out["rarest_shared_features"] = self._tidy(pivots)
        out["related_sites"] = related
        return out

    def _related(self, p: dict) -> list:
        """The 20 sites sharing the most rarity-weighted features with site p['sid']."""
        return self._tidy(self._rows("""
            SELECT s.host, count(*) AS shared, sum(ln($n / d.df)) AS score,
                   list(DISTINCT m.ftype ORDER BY m.ftype) AS types
            FROM features m
            JOIN df d USING (ftype, h)
            JOIN features o ON o.ftype = m.ftype AND o.h = m.h AND o.site_id <> m.site_id
            JOIN sites s ON s.site_id = o.site_id
            WHERE m.site_id = $sid AND d.df BETWEEN 2 AND $max_df
            GROUP BY s.host ORDER BY score DESC, s.host LIMIT 20""",
                                     {k: p[k] for k in ("sid", "max_df", "n")}))

    def feature(self, ftype: str, value=None, hash_=None, like=None, limit: int = 100) -> list:
        """Which sites contain a feature: by exact value, by hash, or by ILIKE pattern."""
        if like is not None:
            where, p = "f.value ILIKE $x", {"x": like}
        else:
            where, p = "f.h = $x", {"x": int(hash_) if hash_ is not None else h64(value)}
        return self._tidy(self._rows(f"""
            SELECT f.ftype, f.value, f.h, count(*) AS df, list(s.host) AS hosts,
                   bit_or(f.layers) AS layers_any
            FROM features f JOIN sites s USING (site_id)
            WHERE f.ftype = $ftype AND {where}
            GROUP BY f.ftype, f.value, f.h ORDER BY df DESC, f.value LIMIT $limit""",
                                     {**p, "ftype": ftype, "limit": limit}), max_hosts=1000)

    def compare(self, host_a: str, host_b: str, limit: int = 50, detail: bool = False,
                samples: int = 5) -> dict:
        """Everything two sites share: per-type overlap plus the rarest shared features.

        By default shared features are summarised per type (`shared_by_type`, with
        the rarest as samples); detail=True lists them one by one instead
        (`rarest_shared_features`, at most `limit`).
        """
        p = {"a": self._site_id(host_a), "b": self._site_id(host_b), "n": self._n_sites()}
        by_type = self._rows("""
            WITH a AS (SELECT ftype, h FROM features WHERE site_id = $a),
                 b AS (SELECT ftype, h FROM features WHERE site_id = $b)
            SELECT coalesce(a.ftype, b.ftype) AS ftype, count(a.h) AS in_a, count(b.h) AS in_b,
                   count(*) FILTER (WHERE a.h IS NOT NULL AND b.h IS NOT NULL) AS shared
            FROM a FULL JOIN b ON a.ftype = b.ftype AND a.h = b.h
            GROUP BY 1 ORDER BY 1""", {"a": p["a"], "b": p["b"]})
        for row in by_type:
            union = row["in_a"] + row["in_b"] - row["shared"]
            row["jaccard"] = round(row["shared"] / union, 4) if union else 0.0
        shared_sql = """
            FROM features a
            JOIN features b ON b.ftype = a.ftype AND b.h = a.h AND b.site_id = $b
            JOIN df d ON d.ftype = a.ftype AND d.h = a.h
            WHERE a.site_id = $a"""
        score = self.con.execute(f"SELECT coalesce(sum(ln($n / d.df)), 0) {shared_sql}", p).fetchone()[0]
        out = {"a": host_a.lower(), "b": host_b.lower(), "rarity_score": round(score, 3),
               "by_type": by_type}
        if not detail:
            groups = self._grouped(f"""
                SELECT [] AS grp, a.ftype, a.h, a.value, d.df, a.layers AS layers_a,
                       b.layers AS layers_b, ln($n / d.df) AS w
                {shared_sql}""", p, samples,
                                   sample_cols=("value", "df", "h", "layers_a", "layers_b"))
            out["shared_by_type"] = groups.get((), {}).get("by_type", {})
            return out
        shared = self._rows(f"""
            SELECT a.ftype, a.value, a.layers AS layers_a, b.layers AS layers_b, d.df, a.h
            {shared_sql} ORDER BY d.df, a.ftype, a.value LIMIT $limit""",
                            {"a": p["a"], "b": p["b"], "limit": limit})
        out["rarest_shared_features"] = self._tidy(shared)
        return out

    def pivots(self, ftype=None, min_df: int = 2, max_df: int = 50, limit=None,
               detail: bool = False, hosts=None, samples: int = 5, per_type=None):
        """Features shared by between min_df and max_df sites.

        By default returns a summary: features grouped by the exact set of sites
        that share them, each group with per-type counts and samples, highest
        rarity score first (`limit` groups, default 50). Every matching feature
        is counted, so no type is crowded out.

        detail=True returns the flat per-feature list, rarest first (`limit`
        features, default 100), optionally capped at `per_type` per type.

        hosts: only features present on all of these sites.
        """
        hosts = self._host_filter(hosts)
        type_filter = "AND ftype = $ftype" if ftype else ""
        p = {"min_df": min_df, "max_df": max_df}
        if ftype:
            p["ftype"] = ftype
        if hosts:
            p["hosts"] = hosts
            p["n_hosts"] = len(hosts)
        # Candidate features, optionally only those on every one of `hosts`.
        host_join = """JOIN (SELECT f.ftype, f.h FROM features f JOIN sites s USING (site_id)
                              WHERE s.host IN (SELECT unnest($hosts))
                              GROUP BY f.ftype, f.h HAVING count(*) = $n_hosts) hf
                       USING (ftype, h)""" if hosts else ""
        cand = f"""SELECT ftype, h, df FROM df {host_join}
                   WHERE df BETWEEN $min_df AND $max_df {type_filter}"""

        if not detail:
            limit = 50 if limit is None else limit
            groups = self._grouped(f"""
                SELECT list(s.host ORDER BY s.host) AS grp, c.ftype, c.h,
                       min(f.value) AS value, c.df, ln($n / c.df) AS w
                FROM ({cand}) c JOIN features f ON f.ftype = c.ftype AND f.h = c.h
                JOIN sites s ON s.site_id = f.site_id
                GROUP BY c.ftype, c.h, c.df""", {**p, "n": self._n_sites()}, samples)
            totals = {}
            for g in groups.values():
                for t, entry in g["by_type"].items():
                    totals[t] = totals.get(t, 0) + entry["count"]
            return {
                "filters": {"type": ftype, "min_df": min_df, "max_df": max_df,
                            "hosts": hosts or None},
                "total_features": sum(totals.values()),
                "by_type": dict(sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))),
                "groups_total": len(groups),
                "groups": self._ranked_groups(groups, 0, limit),
            }

        limit = 100 if limit is None else limit
        p["limit"] = limit
        rank_filter = ""
        if per_type is not None:
            p["per_type"] = per_type
            rank_filter = "QUALIFY row_number() OVER (PARTITION BY ftype ORDER BY df, h) <= $per_type"
        total = self.con.execute(f"SELECT count(*) FROM ({cand} {rank_filter})",
                                 {k: v for k, v in p.items() if k != "limit"}).fetchone()[0]
        rows = self._tidy(self._rows(f"""
            WITH top AS ({cand} {rank_filter}
                         ORDER BY df, ftype, h LIMIT $limit)
            SELECT t.ftype, any_value(f.value) AS value, t.df, t.h,
                   bit_or(f.layers) AS layers_any, list(s.host) AS hosts
            FROM top t JOIN features f ON f.ftype = t.ftype AND f.h = t.h
            JOIN sites s ON s.site_id = f.site_id
            GROUP BY t.ftype, t.h, t.df ORDER BY t.df, t.ftype, value""", p))
        if total > len(rows):
            self.notes.append(f"showing {len(rows)} of {total} features; narrow with "
                              f"--type/--hosts/--per-type or raise --limit")
        return rows

    def clusters(self, max_df: int = 20, min_shared: int = 2, ftypes=None, limit: int = 50) -> list:
        """Groups of sites linked by rare features.

        Two sites are linked when they share at least min_shared features that
        each occur on at most max_df sites; clusters are the connected groups.
        """
        type_filter = "AND f.ftype IN (SELECT unnest($ftypes))" if ftypes else ""
        p = {"max_df": max_df, "min_shared": min_shared}
        if ftypes:
            p["ftypes"] = list(ftypes)
        edges = self.con.execute(f"""
            WITH rare AS (SELECT f.site_id, f.ftype, f.h FROM features f JOIN df d USING (ftype, h)
                          WHERE d.df BETWEEN 2 AND $max_df {type_filter})
            SELECT a.site_id, b.site_id
            FROM rare a JOIN rare b ON a.ftype = b.ftype AND a.h = b.h AND a.site_id < b.site_id
            GROUP BY 1, 2 HAVING count(*) >= $min_shared""", p).fetchall()

        parent = {}

        def find(x):
            parent.setdefault(x, x)
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for a, b in edges:
            parent[find(a)] = find(b)
        groups = {}
        for node in list(parent):
            groups.setdefault(find(node), []).append(node)
        biggest = sorted(groups.values(), key=lambda g: (-len(g), min(g)))[:limit]

        names = dict(self.con.execute("SELECT site_id, host FROM sites").fetchall())
        out = []
        for members in biggest:
            common = self._rows("""
                SELECT f.ftype, any_value(f.value) AS value, count(*) AS members_with_it,
                       any_value(d.df) AS df
                FROM features f JOIN df d USING (ftype, h)
                WHERE f.site_id IN (SELECT unnest($ids)) AND d.df BETWEEN 2 AND $max_df
                GROUP BY f.ftype, f.h ORDER BY members_with_it DESC, df, f.ftype, value LIMIT 10""",
                                {"ids": members, "max_df": max_df})
            out.append({"size": len(members), "hosts": sorted(names[m] for m in members)[:100],
                        "top_shared_features": common})
        return out
