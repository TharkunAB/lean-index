# Agent guide: lean-index

`CLAUDE.md` is a symbolic link to this file. Both are tracked here on purpose (the global gitignore lists `AGENTS.md`).

This repository holds `lidx`, a search index over Lean 4 and Agda libraries.
`README.md` gives the commands. This file gives the setup and the rules.

## Layout

| Path | Contents |
| --- | --- |
| `lean_index/` | The package: scanner, DuckDB build, embedding job, search CLI. |
| `skill/SKILL.md` | The skill for agents that use the index. |
| `mathlib4/`, `TauCeti/`, `cslib/`, `paperlib/`, ... | The Lean libraries (git submodules at the root). |
| `agda/` | The Agda libraries (git submodules). |
| `data/` | The index (`lean.duckdb`) and the embedding shards (`emb/`). Not tracked. |
| `tests/` | The search acceptance check (`probe.py`, `probes.tsv`). |

## Set up

1. `git submodule update --init --depth 1`.
2. Install `uv`. Then `uv tool install --editable .` puts `lidx` on `PATH`.
3. Install ollama and pull the embedding model:
   `ollama pull embeddinggemma-2:570m`. Search needs ollama only for the query
   vector. Without ollama, `lidx s` uses names and BM25 only.
4. Get the index:
   - copy an existing `data/` directory (about 17 GB with the shards), or
   - build it: `lidx build` (about 4 to 8 minutes, peak RAM about 16 GB),
     then `lidx embed` (many hours on one GPU; it can stop and restart).
5. Check: `lidx stats`, then `uv run python tests/probe.py hybrid`. The
   probe must find at least 19 of 20 known pairs in the top 10.
6. Make the skill available to agents. Link `skill/` as
   `~/.claude/skills/lean-index` and as `~/.codex/skills/lean-index`.

The index is DuckDB 2.0.1 storage. The `duckdb` 1.5 CLI cannot read it. Use
`lidx sql`, or the DuckDB 2.0.1 Python package that `uv` installs.

## Rules

- Do not build Lean or Agda, and do not download `.olean` or `.agdai` files.
  The index reads source text only.
- Add a library as a shallow submodule (`shallow = true` in `.gitmodules`):
  a Lean library at the root, an Agda library in `agda/`.
- Run heavy jobs (`lidx build`, `lidx embed`) through Pueue with a memory
  cap of at most 24 GB. Look at any job that runs longer than 15 minutes.
- Embed with ollama or its bundled `llama-server`. Do not load models with
  torch on this machine. Keep 4 GB of GPU memory free.
- Search with `lidx`. Do not grep the submodules.
- Paperlib is AI-generated. Read a paperlib definition (`lidx show`) before
  you rely on its module doc, and check the flags: `sorry`, `axiom` and
  `megatheorem` mark statements without a proof.
- Write documentation in ASD-STE100 style: short sentences, active voice, one
  idea in each sentence.
- Commit in small steps. Do not push unless the owner asks.
- A code base that you compare with the index, and the notes about it, stay
  outside the tracked files.

## Compare another code base with the Lean libraries

An agent reads the code base and asks `lidx` about each concept.
`skill/SKILL.md`, section "Find Lean references for a code base", gives the
method.
