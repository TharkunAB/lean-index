"""Queries over the index: hybrid search, name lookup, source, references.

See Note [Hybrid ranking].
"""

from __future__ import annotations

import json
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

import duckdb

from .config import Config

# Note [Hybrid ranking]
# ~~~~~~~~~~~~~~~~~~~~~
# `search` merges three ranked lists with reciprocal rank fusion
# (Cormack et al., SIGIR 2009): score = sum over lists of 1 / (60 + rank).
#
# 1. Exact and suffix name matches, when the query is one identifier.
# 2. BM25 over name tokens, doc comments, and statements (`fts` extension).
# 3. Cosine similarity between the query embedding and the stored
#    embeddings. The query gets the model's retrieval prefix; documents got
#    the `title: ... | text: ...` form (see `build.embed_text`).
#
# The vector list is empty when no embeddings exist or ollama does not
# answer. Rows with the same `text_hash` (identical name, doc, and
# statement, for example copies across paperlib papers) collapse into one
# hit with a copy count.

_RRF_K = 60
_POOL = 100
_QUERY_PREFIX = "task: search result | query: "


@dataclass(frozen=True, slots=True)
class Hit:
    """One search result."""

    id: int
    repo: str
    path: str
    line: int
    kind: str
    name: str
    statement: str
    flags: str
    copies: int
    score: float


def connect(cfg: Config) -> duckdb.DuckDBPyConnection:
    """Open the index read-only."""
    if not cfg.db.exists():
        raise SystemExit(f"no index at {cfg.db}; run `lidx build`")
    # A small buffer is enough: the vector scan streams the file, and the OS
    # page cache keeps the file for all query processes. A 1 GB limit gives
    # about 1.1 GB RSS and the same speed as 6 GB (6.3M vectors, 2026-12-08).
    con = duckdb.connect(
        str(cfg.db), read_only=True, config={"threads": 8, "memory_limit": "1GB"}
    )
    con.execute("LOAD fts")
    return con


def embed_query(cfg: Config, query: str) -> list[float] | None:
    """Embed a query with ollama. Return None if ollama does not answer."""
    body = {
        "model": cfg.model,
        "input": [_QUERY_PREFIX + query],
        "dimensions": cfg.dims,
        "keep_alive": "30m",
    }
    req = urllib.request.Request(
        f"{cfg.ollama}/api/embed",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            vec: list[float] = json.loads(r.read())["embeddings"][0]
    except (OSError, KeyError, IndexError, ValueError):
        return None
    return vec


def _filters(
    repo: str | None, kind: str | None, module: str | None, lang: str | None = None
) -> tuple[str, list[object]]:
    sql: list[str] = []
    params: list[object] = []
    if lang == "agda":
        sql.append("d.repo LIKE 'agda/%'")
    elif lang == "nlab":
        sql.append("d.repo = 'nlab'")
    elif lang == "lean":
        sql.append("d.repo NOT LIKE 'agda/%' AND d.repo <> 'nlab'")
    elif lang is None and repo != "nlab":  # code only by default; "all" keeps everything
        sql.append("d.repo <> 'nlab'")
    if repo:
        sql.append("d.repo = ?")
        params.append(repo)
    if kind:
        kinds = kind.split(",")
        sql.append(f"d.kind IN ({','.join('?' * len(kinds))})")
        params += kinds
    if module:
        sql.append("d.module LIKE ?")
        params.append(module + "%")
    return (" AND ".join(sql) or "TRUE"), params


def _has_embeddings(con: duckdb.DuckDBPyConnection, table: str = "embeddings") -> bool:
    try:
        return bool(con.execute(f"SELECT count(*) > 0 FROM {table}").fetchall()[0][0])
    except duckdb.CatalogException:
        return False


def search(
    con: duckdb.DuckDBPyConnection,
    cfg: Config,
    query: str,
    k: int = 10,
    repo: str | None = None,
    kind: str | None = None,
    module: str | None = None,
    mode: str = "hybrid",
    lang: str | None = None,
) -> list[Hit]:
    """Rank declarations for `query`. See Note [Hybrid ranking]."""
    where, params = _filters(repo, kind, module, lang)
    lists: list[list[int]] = []
    q = query.strip()
    if " " not in q and mode != "vec":
        rows = con.execute(
            f"""SELECT id FROM decls d WHERE {where} AND (d.name = ? OR ends_with(d.name, ?))
                ORDER BY d.name = ? DESC, length(d.name) LIMIT {_POOL}""",
            [*params, q, "." + q, q],
        ).fetchall()
        lists.append([r[0] for r in rows])
    if mode in ("hybrid", "text"):
        rows = con.execute(
            f"""SELECT id FROM (
                  SELECT d.id, fts_main_decls.match_bm25(d.id, ?) AS s FROM decls d WHERE {where})
                WHERE s IS NOT NULL ORDER BY s DESC LIMIT {_POOL}""",
            [q, *params],
        ).fetchall()
        lists.append([r[0] for r in rows])
    if mode in ("hybrid", "vec") and _has_embeddings(con):
        vec = embed_query(cfg, q)
        if vec is not None:
            vtype = f"FLOAT[{cfg.dims}]"
            if where == "TRUE":
                sql = f"""SELECT d.id FROM (
                            SELECT text_hash, array_cosine_similarity(vec, ?::{vtype}) AS s
                            FROM embeddings ORDER BY s DESC LIMIT {_POOL}) e
                          JOIN decls d USING (text_hash) ORDER BY e.s DESC"""
                rows = con.execute(sql, [vec]).fetchall()
            else:
                sql = f"""SELECT d.id FROM decls d JOIN embeddings e USING (text_hash)
                          WHERE {where}
                          ORDER BY array_cosine_similarity(e.vec, ?::{vtype}) DESC LIMIT {_POOL}"""
                rows = con.execute(sql, [*params, vec]).fetchall()
            lists.append([r[0] for r in rows])
    scores: dict[int, float] = {}
    for ranked in lists:
        for rank, i in enumerate(ranked):
            scores[i] = scores.get(i, 0.0) + 1.0 / (_RRF_K + rank)
    top = sorted(scores, key=lambda i: -scores[i])[: k * 4]
    if not top:
        return []
    rows = con.execute(
        f"""SELECT id, repo, path, line, kind, name, statement, flags, text_hash,
                   count(*) OVER (PARTITION BY text_hash) AS copies
            FROM decls WHERE id IN ({",".join(map(str, top))})"""
    ).fetchall()
    by_id = {r[0]: r for r in rows}
    seen: set[int] = set()
    hits: list[Hit] = []
    for i in top:
        r = by_id[i]
        if r[8] in seen:
            continue
        seen.add(r[8])
        hits.append(Hit(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[9], scores[i]))
    return hits[:k]


def search_modules(
    con: duckdb.DuckDBPyConnection, cfg: Config, query: str, k: int = 10, repo: str | None = None
) -> list[tuple[str, str, str, str]]:
    """Rank modules by their module doc. Returns `(repo, path, module, doc)`."""
    rf = "AND repo = ?" if repo else ""
    rp: list[object] = [repo] if repo else []
    lists: list[list[str]] = []
    rows = con.execute(
        f"""SELECT module FROM (
              SELECT module, fts_main_files.match_bm25(module, ?) AS s FROM files WHERE TRUE {rf})
            WHERE s IS NOT NULL ORDER BY s DESC LIMIT {_POOL}""",
        [query, *rp],
    ).fetchall()
    lists.append([r[0] for r in rows])
    if _has_embeddings(con, "module_embeddings"):
        vec = embed_query(cfg, query)
        if vec is not None:
            rows = con.execute(
                f"""SELECT f.module FROM files f JOIN module_embeddings e ON e.text_hash = f.doc_hash
                    WHERE f.doc_hash <> 0 {rf}
                    ORDER BY array_cosine_similarity(e.vec, ?::FLOAT[{cfg.dims}]) DESC
                    LIMIT {_POOL}""",
                [*rp, vec],
            ).fetchall()
            lists.append([r[0] for r in rows])
    scores: dict[str, float] = {}
    for ranked in lists:
        for rank, m in enumerate(ranked):
            scores[m] = scores.get(m, 0.0) + 1.0 / (_RRF_K + rank)
    top = sorted(scores, key=lambda m: -scores[m])[:k]
    if not top:
        return []
    rows = con.execute(
        f"SELECT repo, path, module, module_doc FROM files WHERE module IN ({','.join('?' * len(top))})",
        top,
    ).fetchall()
    by_mod = {r[2]: (r[0], r[1], r[2], r[3]) for r in rows}
    return [by_mod[m] for m in top if m in by_mod]


def lookup(con: duckdb.DuckDBPyConnection, pattern: str, k: int = 20) -> list[Hit]:
    """Find declarations by name: exact, `.suffix`, or a glob with `*`."""
    if "*" in pattern or "%" in pattern:
        glob = pattern.replace("\\", "\\\\").replace("_", "\\_").replace("*", "%")
        cond, params = "name ILIKE ? ESCAPE '\\'", [glob]
    else:
        cond, params = "(name = ? OR ends_with(name, ?))", [pattern, "." + pattern]
    rows = con.execute(
        f"""SELECT id, repo, path, line, kind, name, statement, flags,
                   count(*) OVER (PARTITION BY text_hash) AS copies, text_hash
            FROM decls WHERE {cond}
            QUALIFY row_number() OVER (PARTITION BY text_hash ORDER BY id) = 1
            ORDER BY name = ? DESC, length(name), name LIMIT {k}""",
        [*params, pattern],
    ).fetchall()
    return [Hit(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], 0.0) for r in rows]


def resolve(con: duckdb.DuckDBPyConnection, ident: str) -> tuple[str, str, int, int, str] | None:
    """Find one declaration by id or name. Returns `(repo, path, line, end_line, doc)`."""
    if ident.isdigit():
        rows = con.execute(
            "SELECT repo, path, line, end_line, doc FROM decls WHERE id = ?", [int(ident)]
        ).fetchall()
    else:
        rows = con.execute(
            """SELECT repo, path, line, end_line, doc FROM decls
               WHERE name = ? OR ends_with(name, ?) ORDER BY name = ? DESC, length(name), id LIMIT 1""",
            [ident, "." + ident, ident],
        ).fetchall()
    return rows[0] if rows else None


def source(con: duckdb.DuckDBPyConnection, ident: str, max_lines: int = 60) -> str:
    """Return the source lines of one declaration, read from the working tree."""
    hit = resolve(con, ident)
    if hit is None:
        return f"not found: {ident}"
    repo, path, line, end_line, doc = hit
    if repo == "nlab":  # wiki text: the doc is the cleaned section text
        body = "\n".join(doc.split("\n")[:max_lines])
        return f"{repo}:{path}:{line}-{end_line}\n{body}"
    root = con.execute("SELECT path FROM repos WHERE repo = ?", [repo]).fetchall()[0][0]
    lines = (Path(root) / path).read_text(encoding="utf-8", errors="replace").split("\n")
    start = line - 1
    while start > 0:  # include the attributes and the doc comment above
        above = lines[start - 1].strip()
        if above.startswith("@["):
            start -= 1
        elif above.endswith("-/"):
            j = start - 1
            while j > 0 and "/--" not in lines[j] and "/-" not in lines[j]:
                j -= 1
            if "/--" not in lines[j]:
                break
            start = j
        else:
            break
    stop = min(end_line, start + max_lines)
    body = "\n".join(lines[start:stop])
    more = f"\n… ({end_line - stop} more lines)" if end_line > stop else ""
    return f"{repo}:{path}:{start + 1}-{end_line}\n{body}{more}"


def refs(con: duckdb.DuckDBPyConnection, ident: str, k: int = 20) -> list[tuple[str, ...]]:
    """Return literature links for a declaration or module (paperlib only)."""
    rows = con.execute(
        f"""SELECT coalesce(l.decl, l.module), l.role, l.relation, c.title, c.authors,
                   CAST(c.year AS VARCHAR), coalesce(c.arxiv, c.doi, c.uri), l.note
            FROM links l LEFT JOIN citations c USING (cite_key)
            WHERE l.decl = ? OR ends_with(l.decl, ?) OR (l.decl IS NULL AND l.module = ?)
            LIMIT {k}""",
        [ident, "." + ident, ident],
    ).fetchall()
    return [tuple("" if v is None else str(v) for v in r) for r in rows]


def module_decls(con: duckdb.DuckDBPyConnection, module: str) -> tuple[str, list[tuple[int, str, str]]]:
    """Return the module doc and the `(line, kind, name)` list of a module."""
    doc = con.execute("SELECT module_doc FROM files WHERE module = ?", [module]).fetchall()
    rows = con.execute(
        "SELECT line, kind, name FROM decls WHERE module = ? ORDER BY line", [module]
    ).fetchall()
    return (doc[0][0] if doc else ""), [(r[0], r[1], r[2]) for r in rows]


def hit_dict(h: Hit) -> dict[str, object]:
    """Return a hit as a JSON-ready dict."""
    return asdict(h)
