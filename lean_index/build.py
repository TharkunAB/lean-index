"""Build and update the DuckDB index from the Lean repositories.

See Note [Index layout] and Note [Atomic updates].
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import duckdb
import pyarrow as pa

from .config import Config
from .scan import VERSION as SCAN_VERSION
from .scan import FileScan, scan
from .scan_agda import VERSION as AGDA_SCAN_VERSION
from .scan_agda import scan as scan_agda
from .scan_nlab import VERSION as NLAB_SCAN_VERSION
from .scan_nlab import scan as scan_nlab

# Note [Index layout]
# ~~~~~~~~~~~~~~~~~~~
# The index is one DuckDB file with these tables:
#
# * `repos`: one row for each indexed repository, with its HEAD commit.
# * `files`: one row for each `.lean`, Agda or nLab page file, with its git blob id and the
#   scanner version (for incremental updates) and its module doc.
# * `decls`: one row for each declaration, constructor, or field. It holds
#   the qualified name, the statement without the proof, the doc comment,
#   and the file and line range. Proofs are not stored: `lidx show` reads
#   them from the working tree.
# * `links` and `citations`: the paperlib literature annotations.
# * `embeddings`: one vector for each distinct declaration text, keyed by
#   `text_hash`. Duplicate statements share one vector.
# * `module_embeddings`: one vector for each module doc, keyed by
#   `files.doc_hash`. It is separate so that module docs do not take places
#   in declaration search.
#
# The `fts` extension indexes `decls` (name tokens, doc, statement) and
# `files` (module doc) for BM25 search.

# Note [Atomic updates]
# ~~~~~~~~~~~~~~~~~~~~~
# A DuckDB file has one writer and no readers while the writer is open. So
# `lidx build` copies the live file to `<db>.new`, updates the copy, and
# renames it over the live file. Readers that started before the rename
# keep the old file. The embedding job writes Parquet shards and never opens
# the live file for writing; `lidx build` loads the shards.

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos(
  repo VARCHAR, path VARCHAR, commit VARCHAR, n_files INTEGER,
  indexed_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS files(
  id BIGINT, repo VARCHAR, path VARCHAR, module VARCHAR, blob VARCHAR,
  module_doc VARCHAR, doc_hash BIGINT);
CREATE TABLE IF NOT EXISTS decls(
  id BIGINT, repo VARCHAR, module VARCHAR, path VARCHAR, line INTEGER,
  end_line INTEGER, kind VARCHAR, name VARCHAR, statement VARCHAR,
  doc VARCHAR, attrs VARCHAR, modifiers VARCHAR, flags VARCHAR,
  name_tokens VARCHAR, text_hash BIGINT);
CREATE TABLE IF NOT EXISTS embeddings(text_hash BIGINT, vec FLOAT[256]);
CREATE TABLE IF NOT EXISTS module_embeddings(text_hash BIGINT, vec FLOAT[256]);
"""

_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+|[^\W\d_]+")
_SPLIT = re.compile(r"[._'!?«»\s]+")
_EMBED_CHARS = 1200
_BATCH_ROWS = 200_000


def name_tokens(name: str) -> str:
    """Split a Lean name into lower-case words for full-text search."""
    toks: list[str] = []
    for part in _SPLIT.split(name):
        sub = _CAMEL.findall(part)
        toks += [t.lower() for t in sub]
        if len(sub) > 1:
            toks.append(part.lower())
    return " ".join(toks)


def embed_text(title: str, body: str) -> str:
    """Return the document text that the embedding model sees."""
    return f"title: {title or 'none'} | text: {body}"[:_EMBED_CHARS]


def text_hash(text: str) -> int:
    """Return a signed 64-bit hash of `text`."""
    return int.from_bytes(hashlib.blake2b(text.encode(), digest_size=8).digest(), "little", signed=True)


def _flags(kind: str, attrs: str, mods: str, has_sorry: bool) -> str:
    out: list[str] = []
    if has_sorry:
        out.append("sorry")
    if kind == "axiom":
        out.append("axiom")
    if kind == "megatheorem" or "megatheorem_corollary" in attrs:
        out.append("megatheorem")
    if "private" in mods.split():
        out.append("private")
    return ",".join(out)


type FileRow = tuple[str, str, str, str, str, int]
type DeclRow = tuple[str, str, str, int, int, str, str, str, str, str, str, str, str, int]


def _scan_file(job: tuple[str, Path, str, str]) -> tuple[FileRow, list[DeclRow]]:
    """Scan one file. Runs in a worker process."""
    repo, root, path, blob = job
    text = (root / path).read_text(encoding="utf-8", errors="replace")
    if repo == "nlab":
        title = (root / path).with_name("name").read_text(encoding="utf-8", errors="replace").strip()
        res, _ = scan_nlab(text, title)
        module = title
    elif path.endswith(".lean"):
        module = path.removesuffix(".lean").replace("/", ".")
        res = scan(text)
    else:
        res, top = scan_agda(text, path)
        stem = next(path.removesuffix(e) for e in _AGDA_EXTS if path.endswith(e))
        module = top or stem.replace("/", ".")
        # Agda names are qualified with the module, as Agda's own qualified names
        # are, so that they rank like the namespaced Lean names.
        res = FileScan(res.module_doc, [replace(d, name=f"{module}.{d.name}") for d in res.decls])
    doc_hash = text_hash(embed_text(module, res.module_doc)) if res.module_doc else 0
    rows: list[DeclRow] = []
    for d in res.decls:
        body = f"{d.doc} {d.statement}" if d.doc else d.statement
        rows.append(
            (
                repo,
                module,
                path,
                d.line,
                d.end_line,
                d.kind,
                d.name,
                d.statement,
                d.doc,
                d.attrs,
                d.modifiers,
                _flags(d.kind, d.attrs, d.modifiers, d.has_sorry),
                name_tokens(d.name),
                text_hash(embed_text(d.name, body)),
            )
        )
    return (repo, path, module, blob, res.module_doc, doc_hash), rows


_DECL_COLS = [
    "repo", "module", "path", "line", "end_line", "kind", "name", "statement",
    "doc", "attrs", "modifiers", "flags", "name_tokens", "text_hash",
]  # fmt: skip
_FILE_COLS = ["repo", "path", "module", "blob", "module_doc", "doc_hash"]


def _one(con: duckdb.DuckDBPyConnection, sql: str, params: list[object] | None = None) -> tuple[object, ...] | None:
    """Run a query and return its first row. Reads the whole result."""
    rows = con.execute(sql, params or []).fetchall()
    return rows[0] if rows else None


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


_AGDA_EXTS = (".lagda.md", ".lagda.tex", ".lagda", ".agda")


def _nlab_blobs(repo: Path) -> dict[str, str]:
    """Map each nLab `content.md` to its blob id, the blob id of its `name` file, and the scanner version."""
    tree: dict[str, str] = {}
    for ln in _git(repo, "ls-tree", "-r", "HEAD", "--format=%(objectname) %(path)").splitlines():
        blob, path = ln.split(" ", 1)
        tree[path] = blob
    return {
        p: f"{b}.{tree.get(p.removesuffix('content.md') + 'name', '')}.n{NLAB_SCAN_VERSION}"
        for p, b in tree.items()
        if p.startswith("pages/") and p.endswith("/content.md")
    }


def _source_blobs(repo: Path, exclude: re.Pattern[str], name: str = "") -> dict[str, str]:
    """Map each Lean, Agda or nLab source path to its blob id and scanner version."""
    if name == "nlab":
        return _nlab_blobs(repo)
    out: dict[str, str] = {}
    for ln in _git(repo, "ls-tree", "-r", "HEAD", "--format=%(objectname) %(path)").splitlines():
        blob, path = ln.split(" ", 1)
        if exclude.match(path):
            continue
        if path.endswith(".lean"):
            out[path] = f"{blob}.{SCAN_VERSION}"
        elif path.endswith(_AGDA_EXTS):
            out[path] = f"{blob}.a{AGDA_SCAN_VERSION}"
    return out


def _insert_decls(con: duckdb.DuckDBPyConnection, rows: list[DeclRow], next_id: int) -> int:
    cols: list[list[object]] = [list(c) for c in zip(*rows, strict=True)]
    data: dict[str, list[object]] = {"id": list(range(next_id, next_id + len(rows)))}
    data |= dict(zip(_DECL_COLS, cols, strict=True))
    tbl = pa.Table.from_pydict(data)  # pyright: ignore[reportUnknownMemberType]
    con.register("decl_batch", tbl)
    con.execute("INSERT INTO decls BY NAME SELECT * FROM decl_batch")
    con.unregister("decl_batch")
    return next_id + len(rows)


def _insert_files(con: duckdb.DuckDBPyConnection, rows: list[FileRow], next_id: int) -> None:
    cols: list[list[object]] = [list(c) for c in zip(*rows, strict=True)]
    data: dict[str, list[object]] = {"id": list(range(next_id, next_id + len(rows)))}
    data |= dict(zip(_FILE_COLS, cols, strict=True))
    tbl = pa.Table.from_pydict(data)  # pyright: ignore[reportUnknownMemberType]
    con.register("file_batch", tbl)
    con.execute("INSERT INTO files BY NAME SELECT * FROM file_batch")
    con.unregister("file_batch")


def update_repo(
    con: duckdb.DuckDBPyConnection, name: str, root: Path, cfg: Config, pool: ProcessPoolExecutor
) -> bool:
    """Rescan the changed files of one repository. Return True if anything changed."""
    commit = _git(root, "rev-parse", "HEAD").strip()
    prev = _one(con, "SELECT commit FROM repos WHERE repo = ?", [name])
    blobs = _source_blobs(root, cfg.exclude, name)
    old = dict(con.execute("SELECT path, blob FROM files WHERE repo = ?", [name]).fetchall())
    stale = [p for p, b in old.items() if blobs.get(p) != b]
    fresh = [p for p, b in blobs.items() if old.get(p) != b]
    t0 = time.time()
    if stale:
        con.register("stale", pa.Table.from_pydict({"path": stale}))  # pyright: ignore[reportUnknownMemberType]
        con.execute("DELETE FROM decls WHERE repo = ? AND path IN (SELECT path FROM stale)", [name])
        con.execute("DELETE FROM files WHERE repo = ? AND path IN (SELECT path FROM stale)", [name])
        con.unregister("stale")
    top = (_one(con, "SELECT max(id) FROM decls") or (None,))[0]
    next_id = 0 if top is None else int(str(top)) + 1
    top_file = (_one(con, "SELECT max(id) FROM files") or (None,))[0]
    next_file_id = 0 if top_file is None else int(str(top_file)) + 1
    jobs = [(name, root, p, blobs[p]) for p in fresh]
    decl_buf: list[DeclRow] = []
    file_buf: list[FileRow] = []
    n_decls = 0
    for frow, drows in pool.map(_scan_file, jobs, chunksize=64):
        file_buf.append(frow)
        decl_buf += drows
        if len(decl_buf) >= _BATCH_ROWS:
            next_id = _insert_decls(con, decl_buf, next_id)
            n_decls += len(decl_buf)
            decl_buf = []
    if decl_buf:
        next_id = _insert_decls(con, decl_buf, next_id)
        n_decls += len(decl_buf)
    if file_buf:
        _insert_files(con, file_buf, next_file_id)
    con.execute("DELETE FROM repos WHERE repo = ?", [name])
    con.execute(
        "INSERT INTO repos VALUES (?, ?, ?, ?, now())", [name, str(root), commit, len(blobs)]
    )
    print(
        f"{name}: {len(fresh)} files rescanned, {len(stale)} dropped, "
        f"{n_decls} decls added in {time.time() - t0:.0f}s",
        file=sys.stderr,
    )
    return bool(stale or fresh) or prev is None or prev[0] != commit


_LINKS_SQL = """
CREATE OR REPLACE TABLE links AS
WITH raw AS (
  SELECT unnest(subject) AS s, object, relation, kind, note
  FROM read_json(?, format = 'newline_delimited', union_by_name = true,
                 maximum_object_size = 67108864)
), rows AS (
  SELECT s, unnest(object) AS o, relation, kind, note FROM raw
)
SELECT o.location.module AS module, o.location.declaration AS decl,
       coalesce(s.uri, s.citation.DOI, s.citation.id) AS cite_key,
       s.role AS role, relation, kind, note
FROM rows
"""
_CITATIONS_SQL = """
CREATE OR REPLACE TABLE citations AS
WITH raw AS (
  SELECT unnest(subject) AS s
  FROM read_json(?, format = 'newline_delimited', union_by_name = true,
                 maximum_object_size = 67108864)
)
SELECT coalesce(s.uri, s.citation.DOI, s.citation.id) AS cite_key,
       any_value(s.citation.title) AS title,
       any_value(array_to_string(
         list_transform(s.citation.author, lambda a: coalesce(a.family, a.literal, '')), ', '))
         AS authors,
       any_value(s.citation.issued."date-parts"[1][1]) AS year,
       any_value(s.citation.DOI) AS doi,
       any_value(s.identifiers.arxiv) AS arxiv,
       any_value(s.uri) AS uri
FROM raw GROUP BY ALL
"""


def load_annotations(con: duckdb.DuckDBPyConnection, root: Path) -> None:
    """Load the paperlib literature annotations into `links` and `citations`."""
    glob = str(root / "annotations" / "**" / "*.jsonl")
    t0 = time.time()
    con.execute(_LINKS_SQL, [glob])
    con.execute(_CITATIONS_SQL, [glob])
    n = (_one(con, "SELECT count(*) FROM links") or (0,))[0]
    print(f"annotations: {n} links in {time.time() - t0:.0f}s", file=sys.stderr)


def load_embeddings(con: duckdb.DuckDBPyConnection, shard_dir: Path) -> None:
    """Add new vectors from the embedding shards and drop unused vectors."""
    con.execute("DELETE FROM embeddings WHERE text_hash NOT IN (SELECT text_hash FROM decls)")
    con.execute(
        """DELETE FROM module_embeddings
           WHERE text_hash NOT IN (SELECT doc_hash FROM files)"""
    )
    if not any(shard_dir.glob("*.parquet")):
        return
    t0 = time.time()
    con.execute(
        """CREATE TEMP TABLE new_vecs AS
           SELECT DISTINCT ON (s.text_hash) s.text_hash, s.vec::FLOAT[256] AS vec
           FROM read_parquet(?) s
           ANTI JOIN (SELECT text_hash FROM embeddings
                      UNION ALL SELECT text_hash FROM module_embeddings) e USING (text_hash)""",
        [str(shard_dir / "*.parquet")],
    )
    con.execute("INSERT INTO embeddings SELECT * FROM new_vecs SEMI JOIN decls USING (text_hash)")
    con.execute(
        """INSERT INTO module_embeddings
           SELECT n.* FROM new_vecs n SEMI JOIN files f ON f.doc_hash = n.text_hash"""
    )
    n = (_one(con, "SELECT count(*) FROM new_vecs") or (0,))[0]
    con.execute("DROP TABLE new_vecs")
    print(f"embeddings: {n} new vectors in {time.time() - t0:.0f}s", file=sys.stderr)


def build_fts(con: duckdb.DuckDBPyConnection) -> None:
    """Rebuild the BM25 indexes."""
    t0 = time.time()
    con.execute(
        "PRAGMA create_fts_index('decls', 'id', 'name_tokens', 'doc', 'statement', overwrite = 1)"
    )
    con.execute("PRAGMA create_fts_index('files', 'id', 'module_doc', overwrite = 1)")
    print(f"fts: rebuilt in {time.time() - t0:.0f}s", file=sys.stderr)


def build(cfg: Config, only: list[str] | None, workers: int) -> None:
    """Update the index for all (or `only` the named) repositories."""
    live = cfg.db
    tmp = live.with_name(live.name + ".new")
    live.parent.mkdir(parents=True, exist_ok=True)
    if live.exists():
        shutil.copyfile(live, tmp)
    elif tmp.exists():
        tmp.unlink()
    con = duckdb.connect(str(tmp))
    con.execute(f"SET memory_limit = '{cfg.memory_limit}'; SET threads = {workers}")
    con.execute("INSTALL fts; LOAD fts")
    con.execute(SCHEMA)
    changed = False
    if "id" not in {r[0] for r in con.execute("DESCRIBE files").fetchall()}:
        con.execute("CREATE OR REPLACE TABLE files AS SELECT row_number() OVER () - 1 AS id, * FROM files")
        changed = True
    with ProcessPoolExecutor(workers) as pool:
        for name, root in cfg.repos():
            if only and name not in only:
                continue
            if update_repo(con, name, root, cfg, pool):
                changed = True
                if (root / "annotations").is_dir():
                    load_annotations(con, root)
    load_embeddings(con, cfg.shards)
    if changed:
        build_fts(con)
    con.execute("CHECKPOINT")
    con.close()
    os.replace(tmp, live)
    print(f"index: {live} ({live.stat().st_size / 1e9:.2f} GB)", file=sys.stderr)
