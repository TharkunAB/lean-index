"""Scan Agda source text into declaration records.

The scanner reads text only. It does not type-check Agda.
See Note [Agda scanner approximations].
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from .scan import Decl, FileScan

# Note [Agda scanner approximations]
# ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
# Agda has no declaration keywords for functions and theorems, so the scanner
# follows the layout rule. It works on a copy of the code in which comments,
# pragmas, string contents and literate prose are blanked, so that line and
# column numbers do not change.
#
# * Literate files: `.lagda.md` code is in ```agda fences; `.lagda.tex` and
#   bare `.lagda` code is between `\begin{code}` and `\end{code}`.
# * A layout keyword (`where`, `postulate`, `field`, `private`, `abstract`,
#   `mutual`, `instance`, `variable`, `macro`, `opaque`) opens a block. The
#   block column is the column of the next token, as in Agda.
# * A signature is `x y : A`, or a line of names whose next line starts with
#   `:`. Names may contain `[` and `]`, as in `_[_]`.
# * A signature is a declaration only when it starts at the column
#   of a block that holds declarations: the file, a module, a `private` or
#   similar block, a `postulate`, a `data` or `record` body, or a `field`
#   block. A `where` after a definition clause opens no such block, so its
#   local signatures are not indexed. Signatures in `variable` blocks are not
#   indexed either.
# * Agda cannot tell a theorem from a definition. Every signature is `def`.
#   A `postulate` gives `axiom`, `data` gives `inductive` with `ctor`,
#   `record` gives `structure` with `field` (and `ctor` for its
#   `constructor`), an `instance` block gives `instance`, and a pattern
#   synonym gives `pattern`.
# * Names are qualified with nested module, `data` and `record` names. The
#   scanner returns the top-level module name separately; the builder puts it
#   in front of every name.
# * A declaration region ends at the next declaration of its block, or at the
#   end of the block. Clauses of a mixfix operator stay in the region.
# * A doc is the run of `--` comment lines just above a signature. In a
#   literate file, the first declaration of a code block also gets the prose
#   paragraph just before the block.

VERSION = 2

_MAX_STATEMENT = 1500
_MAX_DOC = 2000
_MAX_MODULE_DOC = 4000

_NOT_LINE = re.compile(r"[^\n]")
_MD_FENCE = re.compile(r"^\s*```+\s*(?P<tag>\S*)")
_TEX_OPEN = re.compile(r"\\begin\{code\}(\[[^\]]*\])?")
_TEX_CLOSE = re.compile(r"\\end\{code\}")

# A layout keyword at a declaration position, and the kind it gives.
_LAYOUT = re.compile(
    r"(?P<kw>private|abstract|interleaved[ \t]+mutual|mutual|instance|postulate|field|"
    r"variable|macro|opaque)(?=[ \t]|$)"
)
_LAYOUT_KIND = {"postulate": "axiom", "field": "field", "instance": "instance", "variable": None}
_HEADER_KW = re.compile(r"(?P<kw>module|data|record)(?=\s|$)")
_HEADER = re.compile(r"(?:module|data|record)\s+(?P<name>[^\s(){}]+)")
_PATTERN = re.compile(r"pattern[ \t]+(?P<name>[^\s(){}]+)")
_WHERE_END = re.compile(r"(?:^|\s)where\s*$")
_CTOR = re.compile(r"constructor[ \t]+(?P<names>[^\n]+)")
_IDENT = r"[^\s(){};\"@.:][^\s(){};\"@]*"
_SIG = re.compile(rf"(?:(?:@\S+|\.)[ \t]*)*(?P<names>{_IDENT}(?:[ \t]+{_IDENT})*)[ \t]+:(?=[ \t]|$)")
_NAMES_ONLY = re.compile(rf"(?:(?:@\S+|\.)[ \t]*)*(?P<names>{_IDENT}(?:[ \t]+{_IDENT})*)[ \t]*$")
_KEYWORDS = frozenset(
    "module data record where let in do with rewrite postulate field private abstract mutual "
    "instance variable macro opaque pattern constructor open import public tactic forall "
    "infix infixl infixr syntax using hiding renaming quote quoteTerm unquote".split()
) | {"=", "|", "→", "->", "λ", "\\", "∀", "...", "←", "<-"}


@dataclass
class _Block:
    """An open layout block."""

    col: int | None  # column of the block contents; None until the next token
    opener: int  # column of the line that opened the block
    kind: str | None  # kind of the signatures in the block; None skips them
    prefix: tuple[str, ...]  # qualification of names in the block
    private: bool = False


def literate_kind(path: str) -> str:
    """Return `md`, `tex` or the empty string (plain Agda) for a source path."""
    if path.endswith(".lagda.md"):
        return "md"
    if path.endswith((".lagda.tex", ".lagda")):
        return "tex"
    return ""


def _code_mask(lines: list[str], lit: str) -> list[bool]:
    """Return, for each line, whether it is Agda code."""
    if not lit:
        return [True] * len(lines)
    out: list[bool] = []
    state = "prose"  # or "code", or "other" for a fenced block in another language
    for ln in lines:
        if lit == "tex":
            if state == "prose":
                out.append(False)
                state = "code" if _TEX_OPEN.search(ln) else "prose"
            elif _TEX_CLOSE.search(ln):
                out.append(False)
                state = "prose"
            else:
                out.append(True)
            continue
        fence = _MD_FENCE.match(ln)
        if state == "prose":
            out.append(False)
            if fence:
                tag = fence.group("tag")
                state = "code" if not tag or tag.startswith("agda") else "other"
        elif fence and not fence.group("tag"):
            out.append(False)
            state = "prose"
        else:
            out.append(state == "code")
    return out


def _blank_comments(text: str) -> str:
    """Blank comments, pragmas and string contents. Keep newlines and columns."""
    out: list[str] = []
    i, n, depth = 0, len(text), 0
    while i < n:
        c = text[i]
        if depth:
            if text.startswith("{-", i):
                depth += 1
                out.append("  ")
                i += 2
            elif text.startswith("-}", i):
                depth -= 1
                out.append("  ")
                i += 2
            else:
                out.append("\n" if c == "\n" else " ")
                i += 1
        elif text.startswith("{-", i):
            depth = 1
            out.append("  ")
            i += 2
        elif text.startswith("--", i) and (i == 0 or text[i - 1] in " \t\n(){};"):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out.append(" " * (j - i))
            i = j
        elif c == '"':
            j = i + 1
            while j < n and text[j] not in '"\n':
                j += 2 if text[j] == "\\" else 1
            if j < n and text[j] == '"':
                out.append('"' + " " * (j - i - 1) + '"')
                i = j + 1
            else:
                out.append('"' + " " * (min(j, n) - i - 1))
                i = min(j, n)
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _squash(text: str, limit: int) -> str:
    """Collapse whitespace and cut the text to `limit` characters."""
    s = " ".join(text.split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _comment_doc(lines: list[str], i: int) -> str:
    """Return the `--` comment lines just above line `i` (0-based)."""
    got: list[str] = []
    j = i - 1
    while j >= 0:
        s = lines[j].strip()
        if not s.startswith("--"):
            break
        body = s.lstrip("-").strip().removeprefix("|").strip()
        if body:
            got.append(body)
        j -= 1
    return _squash(" ".join(reversed(got)), _MAX_DOC)


_PROSE_SKIP = ("```", "<!--", "-->", "\\begin{code}", "\\end{code}")


def _prose_before(lines: list[str], mask: list[bool], i: int) -> str:
    """Return the prose paragraph just before the code block of line `i`."""
    j = i
    while j > 0 and mask[j - 1]:
        j -= 1
    got: list[str] = []
    j -= 1  # the fence or the \begin{code} line
    while j > 0:
        j -= 1
        if mask[j]:
            break
        s = lines[j].strip()
        if not s or s.startswith(_PROSE_SKIP):
            if got:
                break
            continue
        got.append(s)
    return _squash(" ".join(reversed(got)), _MAX_DOC)


def _module_doc(lines: list[str], mask: list[bool], lit: str) -> str:
    """Return the prose before the code (literate) or the leading comments."""
    got: list[str] = []
    size = 0
    if lit:
        start = 0
        if lines and lines[0].strip() == "---":  # YAML front matter
            for k in range(1, len(lines)):
                if lines[k].strip() == "---":
                    start = k + 1
                    break
        for k in range(start, len(lines)):
            s = lines[k].strip()
            if mask[k] or not s or s.startswith(_PROSE_SKIP):
                continue
            got.append(s)
            size += len(s)
            if size > _MAX_MODULE_DOC:
                break
    else:
        for ln in lines:
            s = ln.strip()
            if s.startswith("--"):
                body = s.lstrip("-").strip()
                if body:
                    got.append(body)
            elif s and not s.startswith("{-#"):
                break
    return _squash(" ".join(got), _MAX_MODULE_DOC)


def _type_colon(text: str) -> int:
    """Return the offset of the first ` : ` at bracket depth 0, or -1."""
    depth = 0
    for k, c in enumerate(text):
        if c in "({":
            depth += 1
        elif c in ")}":
            depth -= 1
        elif (
            c == ":"
            and depth == 0
            and (k == 0 or text[k - 1] in " \t\n")
            and (k + 1 == len(text) or text[k + 1] in " \t\n")
        ):
            return k
    return -1


class _Scanner:
    """The state of one file scan."""

    def __init__(self, text: str, path: str) -> None:
        self.lit = literate_kind(path)
        self.raw = text.split("\n")
        self.mask = _code_mask(self.raw, self.lit)
        masked = "\n".join(
            ln if m else _NOT_LINE.sub(" ", ln) for ln, m in zip(self.raw, self.mask, strict=True)
        )
        self.code = _blank_comments(masked).split("\n")
        self.decls: list[Decl] = []
        self.open: list[tuple[int, int]] = []  # (block depth, index into decls)
        self.stack = [_Block(col=0, opener=-1, kind="def", prefix=())]
        self.top_module = ""
        self.block_first = True

    # -- regions and records -------------------------------------------------

    def close_regions(self, end: int, depth: int = 0, before: int | None = None) -> None:
        """End the open regions at `depth` or deeper at line `end` (0-based).

        With `before`, keep the regions that start on line `before` (0-based):
        the other names of one signature share its region.
        """
        keep: list[tuple[int, int]] = []
        for dep, k in self.open:
            d = self.decls[k]
            if dep < depth or (before is not None and d.line == before + 1):
                keep.append((dep, k))
            else:
                self.decls[k] = replace(d, end_line=max(d.line, end + 1))
        self.open = keep

    def add(self, kind: str, name: str, i: int, end: int, stmt: str) -> None:
        """Record a declaration that starts on line `i` and whose header ends on `end`."""
        doc = _comment_doc(self.raw, i)
        if not doc and self.lit and self.block_first:
            doc = _prose_before(self.raw, self.mask, i)
        mods = "private" if any(b.private for b in self.stack) else ""
        depth = len(self.stack)
        self.close_regions(i - 1, depth, before=i)
        self.decls.append(
            Decl(kind, name, i + 1, end + 1, _squash(stmt, _MAX_STATEMENT), doc, "", mods, "{!" in stmt)
        )
        self.open.append((depth, len(self.decls) - 1))
        self.block_first = False

    def header_end(self, i: int, col: int) -> int:
        """Return the last line of the item that starts on line `i` at column `col`."""
        j = i
        for k in range(i + 1, len(self.code)):
            s = self.code[k]
            if not s.strip():
                continue
            if not self.mask[k] or len(s) - len(s.lstrip(" ")) <= col:
                break
            j = k
        return j

    def where_end(self, i: int, col: int) -> int:
        """Return the line that ends a `module`, `data` or `record` header.

        The header ends at its first line that ends with `where`, or at the
        end of the item when it has no `where`.
        """
        last = self.header_end(i, col)
        for k in range(i, last + 1):
            if _WHERE_END.search(self.code[k]):
                return k
        return last

    def colon_next(self, i: int, col: int) -> bool:
        """Return whether the next code line is deeper than `col` and starts with `:`."""
        for k in range(i + 1, len(self.code)):
            s = self.code[k]
            if not s.strip():
                continue
            return self.mask[k] and len(s) - len(s.lstrip(" ")) > col and s.lstrip().startswith(": ")
        return False

    def text(self, i: int, j: int, col: int) -> str:
        return "\n".join(self.code[k][col:] if k == i else self.code[k] for k in range(i, j + 1))

    def qual(self, name: str, prefix: tuple[str, ...] | None = None) -> str:
        return ".".join((*(self.stack[-1].prefix if prefix is None else prefix), name))

    # -- the line handler ----------------------------------------------------

    def push(self, opener: int, kind: str | None, prefix: tuple[str, ...], rest_col: int | None, private: bool = False) -> None:
        self.stack.append(_Block(col=rest_col, opener=opener, kind=kind, prefix=prefix, private=private))

    def decl_line(self, i: int, col: int, s: str) -> int:
        """Handle a line that starts at the column of the current block. Return the next line."""
        top = self.stack[-1]
        line = self.code[i]

        m = _LAYOUT.match(s)
        if m:
            kw = m.group("kw")
            rest = s[m.end() :]
            kind = _LAYOUT_KIND.get(kw, top.kind) if top.kind is not None else None
            rest_col = col + m.end() + (len(rest) - len(rest.lstrip())) if rest.strip() else None
            self.close_regions(i - 1, len(self.stack))
            self.push(col, kind, top.prefix, rest_col, private=kw == "private")
            if rest_col is not None:
                return self.decl_line(i, rest_col, line[rest_col:].strip())
            return i + 1

        m = _HEADER_KW.match(s)
        if m:
            kw = m.group("kw")
            end = self.where_end(i, col)
            stmt = self.text(i, end, col)
            body = " ".join(stmt.split())
            hm = _HEADER.match(body)
            if not hm:
                return end + 1
            name = hm.group("name")
            opens = body.endswith(" where") or body == "where"
            if kw == "module":
                if " = " in f" {body} " and not opens:
                    return end + 1
                if not self.top_module and len(self.stack) == 1 and name != "_":
                    self.top_module = name
                    self.close_regions(i - 1, 1)
                    self.stack[0] = _Block(col=None, opener=-1, kind="def", prefix=())
                    return end + 1
                prefix = top.prefix if name == "_" else (*top.prefix, name)
                self.close_regions(i - 1, len(self.stack))
                if opens:
                    self.push(col, top.kind if top.kind != "axiom" else "def", prefix, None)
                return end + 1
            if top.kind is None:
                return end + 1
            has_type = _type_colon(body) >= 0
            if has_type:
                self.add("inductive" if kw == "data" else "structure", self.qual(name), i, end, body)
            else:
                self.close_regions(i - 1, len(self.stack))
            if opens:
                self.push(col, "ctor" if kw == "data" else "def", (*top.prefix, name), None)
            return end + 1

        if top.kind is None:
            return i + 1

        m = _PATTERN.match(s)
        if m:
            end = self.header_end(i, col)
            self.add("pattern", self.qual(m.group("name")), i, end, self.text(i, end, col))
            return end + 1

        m = _CTOR.match(s)
        if m:
            for nm in m.group("names").split():
                self.add("ctor", self.qual(nm), i, i, f"constructor {nm}")
            return i + 1

        m = _SIG.match(s)
        if not (m and _type_colon(s) == m.end() - 1):
            m = _NAMES_ONLY.match(s) if self.colon_next(i, col) else None
        if m:
            toks = [t.strip("⦃⦄") for t in m.group("names").split() if t != "overlap"]
            toks = [t for t in toks if t]
            names = [x for x in toks if x not in _KEYWORDS and x != "_"]
            if names and not any(t in _KEYWORDS for t in toks):
                end = self.header_end(i, col)
                stmt = " ".join(self.text(i, end, col).split())
                kind = top.kind
                for nm in names:
                    self.add(kind, self.qual(nm), i, end, stmt)
                return end + 1
        return i + 1

    def run(self) -> tuple[FileScan, str]:
        i, n = 0, len(self.code)
        while i < n:
            if not self.mask[i]:
                if i > 0 and self.mask[i - 1]:
                    self.block_first = True
                i += 1
                continue
            line = self.code[i]
            if not line.strip():
                i += 1
                continue
            ind = len(line) - len(line.lstrip(" "))
            while True:
                top = self.stack[-1]
                if top.col is None:
                    if ind > top.opener:
                        top.col = ind
                        break
                    self.stack.pop()
                    continue
                if ind < top.col and len(self.stack) > 1:
                    self.close_regions(i - 1, len(self.stack))
                    self.stack.pop()
                    continue
                break
            if ind != self.stack[-1].col:
                i += 1
                continue
            i = self.decl_line(i, ind, line.strip())
        self.close_regions(n - 1)
        return FileScan(_module_doc(self.raw, self.mask, self.lit), self.decls), self.top_module


def scan(text: str, path: str) -> tuple[FileScan, str]:
    """Scan one Agda source file. Return the scan and the top-level module name."""
    return _Scanner(text, path).run()
