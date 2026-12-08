"""Paths and settings. Environment variables override the defaults."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

_HOME = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Config:
    """Settings for the index, the embedding job, and queries."""

    root: Path = field(default_factory=lambda: Path(os.environ.get("LEAN_INDEX_ROOT", _HOME)))
    db: Path = field(
        default_factory=lambda: Path(os.environ.get("LEAN_INDEX_DB", _HOME / "data" / "lean.duckdb"))
    )
    shards: Path = _HOME / "data" / "emb"
    memory_limit: str = "16GB"
    # Top-level directories that hold tests, scripts, or docs, not library code.
    exclude: re.Pattern[str] = re.compile(
        r"(?:[^/]*Tests?|[^/]*Test[A-Z][^/]*|scripts|docs|docbuild|Cache|test|tests)/"
    )
    ollama: str = os.environ.get("LEAN_INDEX_OLLAMA", "http://127.0.0.1:11434")
    model: str = os.environ.get("LEAN_INDEX_MODEL", "embeddinggemma-2:570m")
    dims: int = 256

    def repos(self) -> Iterator[tuple[str, Path]]:
        """Yield `(name, path)` for each library: every git repository in `root`
        (Lean), and in `root/agda` (Agda, named `agda/<dir>`).

        The builder selects the files by extension, so a repository with its
        `lean-toolchain` in a subdirectory is not skipped.
        """
        for d in sorted(self.root.iterdir()):
            if (d / ".git").exists():
                yield d.name, d
        agda = self.root / "agda"
        if agda.is_dir():
            for d in sorted(agda.iterdir()):
                if (d / ".git").exists():
                    yield f"agda/{d.name}", d
