# lean-index: search over the Lean libraries

This repository is the lean-index project: a text-only search index over the
Lean 4 libraries.

- `lean-index/` (the `lidx` CLI): the index, with name, BM25 and vector
  search. Its history before the merge is the second parent of the merge
  commit (`git log <merge>^2`).

The repository holds code. It does not hold data. The index, the vectors and
the logs stay out of git (see `.gitignore`). The commands below make them
again.

## Layout

| Path | Contents |
| --- | --- |
| `lean-index/` | The search index and the `lidx` CLI. |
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
