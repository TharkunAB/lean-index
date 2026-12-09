"""Command-line interface: `lidx <command>`. Run `lidx -h` for the commands."""

from __future__ import annotations

import argparse
import json
import sys

from . import search as S
from .config import Config

_WIDTH = 150


def _sig(stmt: str, name: str) -> str:
    """Drop the modifiers, keyword, and name from the front of a statement."""
    short = name.rsplit(".", 1)[-1]
    i = stmt.find(short) if short else -1
    return stmt[i + len(short) :].strip() if 0 <= i < 80 else stmt


def _line(h: S.Hit, width: int) -> str:
    flags = f" [{h.flags}]" if h.flags else ""
    copies = f" (+{h.copies - 1})" if h.copies > 1 else ""
    head = f"{h.repo}:{h.path}:{h.line} {h.kind} {h.name or '<anon>'}{flags}{copies}"
    sig = " ".join(_sig(h.statement, h.name).split())
    room = max(width - len(head) - 3, 40)
    sig = sig if len(sig) <= room else sig[: room - 1] + "…"
    return f"{head} — {sig}" if sig else head


def _print_hits(hits: list[S.Hit], as_json: bool, width: int) -> None:
    if as_json:
        print(json.dumps([S.hit_dict(h) for h in hits], ensure_ascii=False))
    else:
        for h in hits:
            print(_line(h, width))


def main(argv: list[str] | None = None) -> None:
    """Parse the arguments and run one command."""
    p = argparse.ArgumentParser(
        prog="lidx",
        description="Search Lean 4 and Agda libraries and the nLab (text-only index). One line per hit: "
        "repo:path:line kind name [flags] (+copies) — statement.",
    )
    p.add_argument("--json", action="store_true", help="print JSON")
    p.add_argument("-w", "--width", type=int, default=_WIDTH, help="line width (default 150)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", aliases=["s"], help="hybrid search: names, BM25, vectors")
    s.add_argument("query", nargs="+")
    s.add_argument("-k", type=int, default=10)
    s.add_argument("-r", "--repo", help="repository name, e.g. paperlib or agda/1lab")
    s.add_argument("-l", "--lang", choices=["lean", "agda", "nlab", "all"],
                   help="only Lean, only Agda, only the nLab, or all (default: code, without the nLab)")
    s.add_argument("-t", "--kind", help="kinds, comma-separated, e.g. theorem,lemma")
    s.add_argument("-m", "--module", help="module prefix, e.g. PaperLib.Computability")
    s.add_argument("--mode", choices=["hybrid", "text", "vec"], default="hybrid")
    s.add_argument("--modules", action="store_true", help="rank modules by module doc instead")

    n = sub.add_parser("name", aliases=["n"], help="look up by name: exact, .suffix, or glob with *")
    n.add_argument("pattern")
    n.add_argument("-k", type=int, default=20)

    sh = sub.add_parser("show", help="print the source of a declaration (name or id)")
    sh.add_argument("ident")
    sh.add_argument("-n", "--lines", type=int, default=60)

    rf = sub.add_parser("refs", help="literature references of a declaration or module")
    rf.add_argument("ident")

    md = sub.add_parser("module", aliases=["mod"], help="module doc and declarations")
    md.add_argument("module")
    md.add_argument("--doc", type=int, default=600, help="characters of module doc")

    q = sub.add_parser("sql", help="run SQL on the index (read-only)")
    q.add_argument("sql")

    sub.add_parser("stats", help="row counts and size")

    b = sub.add_parser("build", help="scan changed files and update the index")
    b.add_argument("repos", nargs="*", help="only these repositories")
    b.add_argument("-j", "--workers", type=int, default=8)

    e = sub.add_parser("embed", help="embed pending texts with ollama's llama-server (long-running)")
    e.add_argument("--slots", type=int, default=16, help="texts that the server embeds at once")
    e.add_argument("--workers", type=int, default=4, help="concurrent requests")
    e.add_argument("--batch", type=int, default=64)
    e.add_argument("--limit", type=int)
    e.add_argument("--min-free-vram", type=int, default=4096, help="MiB of VRAM to keep free")
    e.add_argument("--max-temp", type=int, default=80, help="pause above this GPU temperature")
    e.add_argument("--models", default="/usr/share/ollama/.ollama/models")
    e.add_argument("--no-load", action="store_true", help="do not run `build` at the end")

    a = p.parse_args(argv)
    cfg = Config()
    if a.cmd == "build":
        from .build import build

        build(cfg, a.repos or None, a.workers)
        return
    if a.cmd == "embed":
        from .build import build
        from .embed import run

        if run(cfg, a.slots, a.workers, a.batch, a.limit, a.min_free_vram, a.max_temp, a.models) and not a.no_load:
            build(cfg, [], 4)
        return

    con = S.connect(cfg)
    if a.cmd in ("search", "s"):
        query = " ".join(a.query)
        if a.modules:
            for repo, path, module, doc in S.search_modules(con, cfg, query, a.k, a.repo):
                d = " ".join(doc.split())
                print(f"{repo}:{path} {module} — {d[: max(a.width - len(module) - len(path) - 15, 40)]}")
            return
        hits = S.search(con, cfg, query, a.k, a.repo, a.kind, a.module, a.mode, a.lang)
        _print_hits(hits, a.json, a.width)
    elif a.cmd in ("name", "n"):
        _print_hits(S.lookup(con, a.pattern, a.k), a.json, a.width)
    elif a.cmd == "show":
        print(S.source(con, a.ident, a.lines))
    elif a.cmd == "refs":
        for r in S.refs(con, a.ident):
            target, role, rel, title, authors, year, ident, note = r
            print(f"{target} {role}/{rel}: {title} ({authors[:60]}, {year}) {ident}")
            if note:
                print(f"    {note[:300]}")
    elif a.cmd in ("module", "mod"):
        doc, decls = S.module_decls(con, a.module)
        if doc:
            print(" ".join(doc.split())[: a.doc])
        for line, kind, name in decls:
            print(f"{line} {kind} {name}")
    elif a.cmd == "sql":
        cur = con.execute(a.sql)
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchall()
        if a.json:
            print(json.dumps([dict(zip(cols, r, strict=True)) for r in rows], default=str))
        else:
            print("\t".join(cols))
            for r in rows:
                print("\t".join("" if v is None else str(v) for v in r))
    elif a.cmd == "stats":
        for t in ("repos", "files", "decls", "embeddings", "module_embeddings", "links", "citations"):
            try:
                n_rows = con.execute(f"SELECT count(*) FROM {t}").fetchall()[0][0]
            except Exception:  # noqa: BLE001 - a table may not exist yet
                n_rows = "-"
            print(f"{t}\t{n_rows}")
        for r in con.execute("SELECT repo, n_files, commit[:10], indexed_at FROM repos").fetchall():
            print("\t".join(map(str, r)))
        print(f"size\t{cfg.db.stat().st_size / 1e9:.2f} GB")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
