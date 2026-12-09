# lean-index

A search index over Lean 4 and Agda libraries. The Lean libraries are
submodules at the root: mathlib4, TauCeti, cslib, cslib-frontier, paperlib,
cryptids, and smaller libraries on type theory, substitution and
realizability. The Agda libraries are submodules in `agda/`: the standard
library, agda-categories, cubical, 1lab, agda-unimath, TypeTopology, and
metatheory developments. The `nlab/` submodule is the nLab wiki, with one
record for each page and each section. A plain search returns code only. The index reads the source text only. It does not
build Lean or Agda and does not need `.olean` or `.agdai` files.

The index is one DuckDB file. It holds every declaration, constructor and
structure field, with its qualified name, statement (without the proof), doc
comment, attributes, and file and line range. It also holds the module docs and
the paperlib literature annotations. Search ranks by name match, BM25 and
embedding similarity.

## Install

```sh
git submodule update --init --depth 1      # the Lean and Agda libraries
uv tool install --editable ~/Code/Lean     # puts `lidx` on PATH
```

Or run it in place with `uv run lidx ...` from this directory. The skill for
agents is `skill/SKILL.md`.

## Query

Each hit is one line: `repo:path:line kind name [flags] (+copies) — statement`.
The `flags` field shows `sorry`, `axiom`, `megatheorem` (an axiom-backed
paperlib result) or `private`. `(+N)` counts the other declarations that have
the same name, doc and statement, for example copies in other paperlib papers.

```sh
lidx s strong normalization of System T          # hybrid search, 10 hits
lidx s -l agda logical relation                  # Agda libraries only (-l lean: Lean only)
lidx s -l nlab subobject classifier              # nLab pages and sections only (-l all: code and nLab)
lidx s -r paperlib -m PaperLib.Computability confluence -k 20
lidx s -t theorem,lemma --mode text church rosser # BM25 only
lidx s --modules logical relations                # rank modules by module doc
lidx n Relation.ReflTransGen                      # exact or .suffix name
lidx n '*ChurchRosser*'                           # glob
lidx show Relation.church_rosser                  # source from the working tree
lidx refs PaperLib.Order.WellFoundedSum           # paperlib citations (decl or module)
lidx mod Mathlib.Logic.Relation                   # module doc and declarations
lidx sql "SELECT kind, count(*) FROM decls GROUP BY ALL"
lidx --json s ...                                 # JSON output
```

`search` queries ollama for the query vector. If ollama does not answer, it
uses name and BM25 matches only.

## Update

```sh
lidx build        # rescan the files whose git blob changed; reload annotations
lidx embed        # embed the new texts (long-running), then build
```

`build` takes about 4 to 8 minutes from scratch (peak RAM about 16 GB) and
seconds when little changed. A
build writes a copy of the index and renames it over the live file. Queries can
run during a build. `embed` writes Parquet shards to `data/emb/` and can be
stopped and started again: send SIGTERM to its Python process (not to the
Pueue wrapper), and it writes the current shard and stops its server. The job
runs the `llama-server` that ollama bundles, on the model file in the ollama
store, because `ollama serve` embeds one text at a time.
Its resource limits are in `lean_index/embed.py` (see `Note [Embedding job]`).

## Tables

`repos`, `files` (module docs), `decls`, `embeddings`, `links` and `citations`
(paperlib annotations). See `Note [Index layout]` in `lean_index/build.py`. Use
`lidx sql` for anything the commands do not cover. The file is DuckDB 2.0.1
storage: open it directly with `duckdb-2.0.1 -readonly data/lean.duckdb` (the
1.5 `duckdb` CLI cannot read it).

## Limits

The scanner uses regular expressions, not a Lean parser. `Note [Scanner
approximations]` in `lean_index/scan.py` lists what it gets wrong. Notably, it
does not compute names that attributes generate (except explicit
`@[to_additive name]` and `@[to_dual name]`) or names of anonymous instances.

## Settings

| Variable | Default |
| --- | --- |
| `LEAN_INDEX_ROOT` | this directory |
| `LEAN_INDEX_DB` | `data/lean.duckdb` |
| `LEAN_INDEX_OLLAMA` | `http://127.0.0.1:11434` |
| `LEAN_INDEX_MODEL` | `embeddinggemma-2:570m` |

Every Git repository directly under the root, and every Git repository in
`agda/`, is indexed. The builder reads `.lean` files, and `.agda`,
`.lagda.md`, `.lagda.tex` and `.lagda` files. An Agda repository is named
`agda/<directory>`. An Agda name is qualified with its module, for example
`Cat.Base.Functor.F₀`. The Agda scanner reads the layout of the text only; see
Note [Agda scanner approximations] in `lean_index/scan_agda.py`.
Top-level test, script and doc directories are skipped.

## Check the search

`tests/probe.py` is the acceptance check for search. Each of its 25 queries
must find its target in the top 10.

```sh
uv run python tests/probe.py hybrid
```
