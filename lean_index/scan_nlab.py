"""Scan one nLab page (Markdown with itex) into page and section records.

See Note [nLab scanner].
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .scan import Decl, FileScan

# Note [nLab scanner]
# ~~~~~~~~~~~~~~~~~~~
# The `nlab` repository is the file mirror of the nLab wiki. Each page is a
# directory `pages/<digits>/<id>/` with two files: `name` (the page title)
# and `content.md` (Markdown with itex math). The scanner gives one `page`
# record for each page and one `section` record for each level-2 heading
# (`## Idea`, `## Definition`, ...). A section runs to the next level-2
# heading. Its subsections stay in it.
#
# * The cleaner keeps TeX math as it is. It drops include lines, tables of
#   contents, `{: ...}` attribute lines, the `+--` and `=--` div wrappers,
#   category lines, and the whole context sidebar (a `rightHandSide` div).
#   It keeps the text of every other div. The wrapper of a numbered
#   definition or theorem gives a label such as `Definition.`.
#   Wiki links `[[a|b]]` become `b`, `[[a]]` becomes `a`, and `[t](url)`
#   becomes `t`.
# * The `statement` is the first `_STATEMENT` characters of the cleaned text.
#   The `doc` is the cleaned text itself, cut at `_MAX_DOC` for a section and
#   at `_MAX_PAGE_DOC` for a page (the sections hold the rest of the page).
#   The cleaner drops `{#anchor}` and `{: ...}` marks from heading text.
#   Lines in `$$ ... $$` and in code fences are not read as headings.
# * `line` and `end_line` are the 1-based lines of the heading and of the
#   last line of the section in `content.md`. For a page they are the first
#   and the last line of the file.
# * A page with fewer than `_MIN_TEXT` characters of cleaned text is skipped.
#   A page without cleaned text that has a `[[!redirects ...]]` line, or
#   that has no text at all, counts as a redirect. The other skipped pages
#   count as tiny.

VERSION = 2

_STATEMENT = 600
_MAX_DOC = 50_000
_MAX_PAGE_DOC = 6_000
_MIN_TEXT = 100

_DIV_OPEN = re.compile(r"^\s*\+--\s*(?:\{:\s*(?P<attrs>[^}]*)\})?")
_DIV_CLOSE = re.compile(r"^\s*=--\s*$")
_LABELS = {
    "num_defn": "Definition.",
    "num_prop": "Proposition.",
    "num_lemma": "Lemma.",
    "num_theorem": "Theorem.",
    "num_cor": "Corollary.",
    "num_example": "Example.",
    "num_remark": "Remark.",
    "proof": "Proof.",
}
_ATTR_LINE = re.compile(r"^\s*\{:[^}]*\}\s*$")
_INCLUDE = re.compile(r"\[\[![^\]]*\]\]")
_REDIRECT = re.compile(r"\[\[!redirects")
_WIKILINK = re.compile(r"\[\[([^\]|]*\|)?([^\]]*)\]\]")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HEADING = re.compile(r"^(#+)\s*(.*?)\s*#*\s*$")
_ANCHOR = re.compile(r"\s*\{[:#][^}]*\}")
_BLANKS = re.compile(r"\n{3,}")
_HEADING_LINE = re.compile(r"^#+[ \t]*(.*?)[ \t]*#*[ \t]*$", re.M)


@dataclass(frozen=True, slots=True)
class Section:
    """One level-2 section, or the whole page: cleaned text and source lines."""

    heading: str
    text: str
    line: int
    end_line: int


def _clean_line(s: str) -> str:
    s = _INCLUDE.sub("", s)
    s = _WIKILINK.sub(lambda m: m.group(2), s)
    s = _LINK.sub(lambda m: m.group(1), s)
    return s.replace("**", "").replace("\\tableofcontents", "").rstrip()


def _clean(text: str) -> tuple[list[tuple[int, str]], bool]:
    """Return the kept lines as `(line number, text)`, and whether the page has a redirect line."""
    out: list[tuple[int, str]] = []
    divs: list[bool] = []  # one flag for each open div: is it dropped?
    dropping = 0
    fence = math = False
    redirect = False
    for n, raw in enumerate(text.split("\n"), 1):
        if _REDIRECT.search(raw):
            redirect = True
        if not (fence or math):
            m = _DIV_OPEN.match(raw)
            if m:
                attrs = m.group("attrs") or ""
                drop = "rightHandSide" in attrs
                divs.append(drop)
                dropping += drop
                label = next((v for k, v in _LABELS.items() if re.search(rf"\.{k}\b", attrs)), "")
                if label and not dropping:
                    out.append((n, label))
                continue
            if _DIV_CLOSE.match(raw):
                if divs:
                    dropping -= divs.pop()
                continue
        if dropping:
            continue
        if raw.lstrip().startswith("```"):
            fence = not fence
        elif not fence and raw.count("$$") % 2 == 1:
            math = not math
        if fence or math:
            out.append((n, raw.rstrip()))
            continue
        if _ATTR_LINE.match(raw) or raw.strip() in ("* table of contents", "category:") or raw.startswith("category:"):
            continue
        out.append((n, _clean_line(raw)))
    return out, redirect


def _join(lines: list[tuple[int, str]]) -> str:
    return _BLANKS.sub("\n\n", "\n".join(t for _, t in lines)).strip()


def _plain(text: str) -> str:
    """Drop the `#` marks of the headings in `text`."""
    return _BLANKS.sub("\n\n", _HEADING_LINE.sub(r"\1", text)).strip()


def sections(text: str) -> tuple[str, list[Section], bool]:
    """Split a page into its cleaned text and its level-2 sections."""
    lines, redirect = _clean(text)
    whole = _join(lines)
    secs: list[Section] = []
    cur: list[tuple[int, str]] | None = None
    head, start = "", 0
    fence = math = False
    for n, t in lines:
        if t.lstrip().startswith("```"):
            fence = not fence
        elif not fence and t.count("$$") % 2 == 1:
            math = not math
        m = None if fence or math else _HEADING.match(t)
        if m and len(m.group(1)) == 2:
            if cur is not None:
                secs.append(Section(head, _join(cur), start, cur[-1][0] if cur else start))
            cur, head, start = [], _ANCHOR.sub("", m.group(2)).strip() or "(untitled)", n
        elif cur is not None:
            cur.append((n, t))
    if cur is not None:
        secs.append(Section(head, _join(cur), start, cur[-1][0] if cur else start))
    return whole, secs, redirect


def scan(text: str, title: str) -> tuple[FileScan, str]:
    """Scan one page. Return its records and the skip reason ("" if kept)."""
    whole, secs, redirect = sections(text)
    body = _plain(re.sub(r"^\s*#[^#\n].*\n?", "", whole, count=1))  # the h1 repeats the title
    if len(body) < _MIN_TEXT:
        return FileScan("", []), ("redirect" if redirect or not body else "tiny")
    last = max(len(text.split("\n")), 1)
    decls = [Decl("page", title, 1, last, body[:_STATEMENT], body[:_MAX_PAGE_DOC], "", "", False)]
    for s in secs:
        text = _plain(s.text)
        if len(text) < 20:
            continue
        decls.append(
            Decl("section", f"{title} / {s.heading}", s.line, s.end_line, text[:_STATEMENT],
                 text[:_MAX_DOC], "", "", False)
        )  # fmt: skip
    return FileScan("", decls), ""
