"""Search acceptance check: each probe query must find its target in the top 10.

Usage: python tests/probe.py [hybrid|text|vec]  (run with `uv run` in the repository)
"""

import re
import sys
from pathlib import Path

from lean_index import search as S
from lean_index.config import Config

mode = sys.argv[1] if len(sys.argv) > 1 else "hybrid"
cfg = Config()
con = S.connect(cfg)
rows = [line.rstrip("\n").split("\t") for line in open(Path(__file__).with_name("probes.tsv"))]
ok = 0
for q, want, *lang in rows:
    hits = S.search(con, cfg, q, 10, mode=mode, lang=lang[0] if lang else None)
    rank = next((i + 1 for i, h in enumerate(hits) if re.search(want, (h.path + h.name).lower())), None)
    ok += rank is not None
    top = hits[0] if hits else None
    print(f"{'ok ' if rank else 'MISS'} r={rank} | {q[:50]:50} | top: {top.repo + ':' + top.name if top else '-'}"[:170])
print(f"{ok}/{len(rows)} found in top 10 ({mode})")
