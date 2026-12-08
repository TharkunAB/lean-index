---
name: lean-index
description: Search the local Lean 4 libraries (mathlib4, TauCeti, cslib, cslib-frontier, paperlib, cryptids under ~/Code/Lean) for theorems, definitions, structures and their literature references with the `lidx` CLI. Use when you need a Lean formalization of a concept, want to compare a definition with a Lean one, or need a declaration's source or citations. Do not grep the Lean repositories directly.
---

# lean-index (`lidx`)

`lidx` queries a DuckDB index of about 6M declarations. It answers in about a
second and prints one line per hit:

`repo:path:line kind name [flags] (+copies) — statement`

- `flags`: `sorry`, `axiom`, `megatheorem` (paperlib: an unproved, axiom-backed
  statement of a literature result), `private`. Do not treat a `megatheorem`
  as a proof. In cryptids, `Challenge.lean` and `BusyBeaverChallenge.lean`
  state the target theorems with `sorry`; the proofs are in `Cryptids/` and
  `BusyBeaver/`.
- `(+N)`: N more declarations with the same name, doc and statement (often
  paperlib copies).

## Commands

| Need | Command |
| --- | --- |
| Find by meaning or words | `lidx s <words>` (add `-k 20`, `-r paperlib`, `-m PaperLib.Logic`, `-t theorem,def`) |
| Words only (no embeddings) | `lidx s --mode text <words>` |
| Find modules on a topic | `lidx s --modules <words>` |
| Find by name | `lidx n Relation.ReflTransGen`, `lidx n church_rosser`, `lidx n '*ChurchRosser*'` |
| Read the source | `lidx show <name or id>` (`-n 120` for more lines) |
| Literature references | `lidx refs <decl or module>` (paperlib only) |
| A module's contents | `lidx mod <Module.Name>` |
| Anything else | `lidx sql "SELECT ... FROM decls ..."` (tables: repos, files, decls, embeddings, links, citations) |

`--json` before the command gives JSON. Search first, then `show` only the hits
you need: `show` prints whole proofs.

## Notes

- The index is built from source text. Names that attributes generate (for
  example `@[to_additive]` without an explicit name) are missing; search for
  the multiplicative name.
- Update after `git pull` in a Lean repository: `lidx build` (incremental).
  New text needs `lidx embed` for vector search; until then, name and BM25
  search still find it.
- Paperlib content is AI-generated and less curated than Mathlib. Check
  statements before you rely on them.
- While an embedding job runs (`pueue status` shows `lean-index-embed`), run
  queries with `LEAN_INDEX_OLLAMA=http://127.0.0.1:11435` so that they do not
  load a second model copy into VRAM.
