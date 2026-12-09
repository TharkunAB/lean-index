---
name: lean-index
description: Search the local Lean 4 libraries (mathlib4, TauCeti, cslib, paperlib, cryptids and smaller type-theory libraries), Agda libraries (agda-stdlib, agda-categories, cubical, 1lab, agda-unimath, TypeTopology, metatheory developments) and the nLab wiki under ~/Code/Lean for theorems, definitions, structures and their literature references with the `lidx` CLI. Use when you need a Lean or Agda formalization of a concept, want to compare a definition with a Lean or Agda one, look for references for the concepts of a code base (any language), or need a declaration's source or citations. Do not grep the repositories directly.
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
| Find by meaning or words | `lidx s <words>` (add `-k 20`, `-r paperlib`, `-r agda/1lab`, `-l agda`, `-l nlab`, `-l all`, `-m PaperLib.Logic`, `-t theorem,def`) |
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
- Agda repositories are named `agda/<dir>`. Agda names are qualified with
  their module (`Cat.Base.Functor.F₀`); `lidx n F₀` finds them by suffix.
  The Agda scanner reads layout only: `def` covers every Agda function and
  `axiom` every `postulate`.
- The nLab is the repository `nlab`. Its `page` and `section` records hold wiki text, not
  declarations. `lidx show` prints the section text. A plain search returns code only. Use `-l nlab` for the wiki and `-l all` for both.
- Update after `git pull` in a repository: `lidx build` (incremental).
  New text needs `lidx embed` for vector search; until then, name and BM25
  search still find it.
- Paperlib content is AI-generated and less curated than Mathlib. Check
  statements before you rely on them.

## Find Lean references for a code base

Use this method when you read a code base (in any language) and want the Lean
formalizations of its concepts: to reuse a proof, to check a definition for a
missing law, or to find the literature.

1. List the concepts. Take the definitions that carry the design: types,
   laws, judgments, main theorems. Skip helpers.
2. For each concept, search in the words of a doc comment, not with the
   identifier only. The ranking uses the meaning of the text:
   - `lidx s <one-sentence description of the concept>`;
   - `lidx n '*Name*'` when you know the usual name (`ChurchRosser`,
     `Sieve`, `GrothendieckTopology`);
   - `lidx s --modules <topic>` to find the module that develops a topic;
   - translate your terms into Lean's terms (for example "right ideal of
     arrows" into "sieve", "renaming" into "thinning" or "order embedding").
3. Read before you claim a match: `lidx show <name>` for the definition,
   `lidx mod <Module>` for the context. Compare the fields and the laws, not
   the names.
4. Check the source:
   - prefer mathlib4 and TauCeti (curated) to paperlib (AI-generated);
   - a `megatheorem`, `sorry` or `axiom` flag means "stated, not proved";
   - `lidx refs <decl or module>` gives the paperlib literature.
5. Report each match with: your definition (file and line), the Lean
   declaration (`repo:path:line` and name), the relation (same notion,
   stronger, weaker, different), and what to take (a proof idea, a missing
   law, a reference). Say "not found" with the queries that you tried.

A search with no good hit is also a result. The libraries do not contain
everything; for example, they have no strong normalization proof for
System F (checked 2026-12-08).
