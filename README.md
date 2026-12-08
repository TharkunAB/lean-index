# Lean libraries: search index workspace

This repository holds the Lean 4 libraries (as submodules) and `lean-index`,
a text-only search index over them with name, BM25 and vector search (the
`lidx` CLI).

The repository holds code. It does not hold data. The index, the vectors and
the logs stay out of git (see `.gitignore`). The commands below make them
again.

## Layout

| Path | Contents |
| --- | --- |
| `lean-index/` | The search index and the `lidx` CLI (submodule). |
| `mathlib4/`, `TauCeti/`, `cslib/`, `cslib-frontier/`, `paperlib/`, `cryptids/` | The Lean libraries (submodules, at the indexed commits). |
| `analysis/` | The search acceptance check. |

## Reproduce

```sh
git submodule update --init
uv tool install --editable lean-index        # puts lidx on PATH
lidx build && lidx embed                     # index, then vectors (hours)
uv run --project lean-index python analysis/probe.py hybrid   # search check
```

Run heavy steps through Pueue with a memory cap. `lean-index/README.md` gives
the details of the index.
