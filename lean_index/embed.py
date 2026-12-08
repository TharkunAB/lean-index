"""Embed the pending texts of the index with ollama.

See Note [Embedding job].
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import FrameType

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from .build import embed_text, text_hash
from .config import Config

# Note [Embedding job]
# ~~~~~~~~~~~~~~~~~~~~
# One ollama server embeds about 100 texts per second, and one server does
# not run requests in parallel. So the job starts several `ollama serve`
# processes ("streams") on the ports after `cfg.ollama`. They read the same
# model store. Each stream holds one copy of the model in VRAM. The job does
# not use the server at `cfg.ollama`, so that queries do not wait behind
# batches.
#
# Resource limits (Matti, 2026-12-08):
# * Keep at least `--min-free-vram` MiB of VRAM free (default 4096). The job
#   starts an extra server only if enough VRAM stays free. If free VRAM
#   falls below the limit during the run, the job stops its newest extra
#   server.
# * Pause while the GPU is hotter than `--max-temp` degrees C.
#
# The job reads the pending texts from the live index (read-only) and
# writes vectors to Parquet shards in `cfg.shards`. It never writes the
# index. A shard is written to a temporary name and then renamed, so a kill
# loses at most one unwritten shard. SIGTERM (for example `pueue kill`)
# writes the current shard and stops the extra servers. A restart skips
# every hash that a shard or the index already holds. `lidx build` loads
# the shards into the index.
#
# Order: module docs, then cslib, cslib-frontier, the CS and logic areas of
# paperlib and the Cryptids library, then mathlib4, then TauCeti, then the
# rest (the rest of paperlib, and the per-machine BusyBeaver proofs).

_SHARD_ROWS = 16_384
_MAX_TRIES = 5
_PENDING_SQL = """
WITH done AS (
  SELECT text_hash FROM embeddings
  UNION ALL SELECT text_hash FROM module_embeddings
  {shards}
), pending AS (
  SELECT doc_hash AS text_hash, module AS title, module_doc AS body, 0 AS prio
  FROM files WHERE doc_hash <> 0
  UNION ALL
  SELECT text_hash, name AS title,
         CASE WHEN doc <> '' THEN doc || ' ' || statement ELSE statement END AS body,
         CASE WHEN repo IN ('cslib', 'cslib-frontier') THEN 1
              WHEN regexp_matches(module, '^PaperLib\\.(Computability|Logic|CategoryTheory|Order)')
                THEN 1
              WHEN regexp_matches(module, '^(Cryptids|Challenge)(\\.|$)') THEN 1
              WHEN repo = 'mathlib4' THEN 2
              WHEN repo = 'TauCeti' THEN 3
              ELSE 4 END AS prio
  FROM decls
)
SELECT text_hash, any_value(title), any_value(body), min(prio) AS p
FROM pending ANTI JOIN done USING (text_hash)
GROUP BY text_hash ORDER BY p, text_hash
"""


def _on_sigterm(signum: int, frame: FrameType | None) -> None:
    raise SystemExit(128 + signum)


def _gpu() -> tuple[int, int]:
    """Return (free VRAM in MiB, temperature in degrees C)."""
    out = subprocess.run(
        ["nvidia-smi", "--query-gpu=memory.free,temperature.gpu", "--format=csv,noheader,nounits"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split(",")
    return int(out[0]), int(out[1])


def _post(url: str, body: dict[str, object], timeout: float) -> dict[str, object]:
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        out: dict[str, object] = json.loads(r.read())
        return out


class _Server:
    """One ollama endpoint, and its process if the job started it."""

    def __init__(self, url: str, proc: subprocess.Popen[bytes] | None) -> None:
        self.url = url
        self.proc = proc
        self.alive = True

    def stop(self) -> None:
        self.alive = False
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def _start_server(port: int, models: str, log: Path) -> _Server:
    env = os.environ | {
        "OLLAMA_HOST": f"127.0.0.1:{port}",
        "OLLAMA_MODELS": models,
        "OLLAMA_NUM_PARALLEL": "1",
        "OLLAMA_NOPRUNE": "1",
        "OLLAMA_KEEP_ALIVE": "2h",
    }
    with log.open("ab") as fh:
        proc = subprocess.Popen(
            ["ollama", "serve"], env=env, stdout=fh, stderr=fh, start_new_session=True
        )
    url = f"http://127.0.0.1:{port}"
    for _ in range(60):
        try:
            _post(f"{url}/api/show", {"model": "none"}, 2)
        except urllib.error.HTTPError:
            return _Server(url, proc)
        except OSError:
            time.sleep(0.5)
    proc.kill()
    raise RuntimeError(f"ollama on port {port} did not start")


def _embed(server: _Server, cfg: Config, texts: list[str]) -> list[list[float]]:
    body: dict[str, object] = {
        "model": cfg.model,
        "input": texts,
        "dimensions": cfg.dims,
        "options": {"num_ctx": 512},
        "keep_alive": "2h",
    }
    out = _post(f"{server.url}/api/embed", body, 600)
    vecs = out["embeddings"]
    assert isinstance(vecs, list)
    return vecs  # pyright: ignore[reportUnknownVariableType]


def _write_shard(cfg: Config, hashes: list[int], vecs: list[list[float]]) -> None:
    cfg.shards.mkdir(parents=True, exist_ok=True)
    vec_type = pa.list_(pa.float32(), cfg.dims)
    tbl = pa.Table.from_arrays(  # pyright: ignore[reportUnknownMemberType]
        [pa.array(hashes, pa.int64()), pa.array(vecs, vec_type)],  # pyright: ignore[reportUnknownMemberType]
        names=["text_hash", "vec"],
    )
    name = f"part-{time.strftime('%Y%m%d-%H%M%S')}-{len(list(cfg.shards.glob('*.parquet'))):05d}"
    tmp = cfg.shards / f".{name}.tmp"
    pq.write_table(tbl, tmp)  # pyright: ignore[reportUnknownMemberType]
    tmp.rename(cfg.shards / f"{name}.parquet")


def run(
    cfg: Config,
    streams: int,
    batch: int,
    limit: int | None,
    min_free_vram: int,
    max_temp: int,
    models: str,
) -> int:
    """Embed pending texts. Return the number of new vectors."""
    con = duckdb.connect(str(cfg.db), read_only=True)
    shards = (
        f"UNION ALL SELECT text_hash FROM read_parquet('{cfg.shards}/*.parquet')"
        if any(cfg.shards.glob("*.parquet"))
        else ""
    )
    sql = _PENDING_SQL.format(shards=shards) + (f" LIMIT {limit}" if limit else "")
    rows = con.execute(sql).fetchall()
    con.close()
    total = len(rows)
    print(f"embed: {total} pending texts", file=sys.stderr, flush=True)
    if not total:
        return 0
    work: queue.Queue[tuple[int, int]] = queue.Queue()
    for i in range(0, total, batch):
        work.put((i, min(i + batch, total)))
    signal.signal(signal.SIGTERM, _on_sigterm)

    log = cfg.shards.parent / "ollama-embed.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    servers: list[_Server] = []
    port = int(cfg.ollama.rsplit(":", 1)[1]) + 1
    while len(servers) < streams:
        free, _ = _gpu()
        if free < min_free_vram + 1536:
            print(f"embed: {free} MiB free VRAM; no more streams", file=sys.stderr)
            break
        srv = _start_server(port, models, log)
        _embed(srv, cfg, ["warm up"])
        servers.append(srv)
        port += 1
    print(f"embed: {len(servers)} streams, free VRAM {_gpu()[0]} MiB", file=sys.stderr, flush=True)

    lock = threading.Lock()
    out_h: list[int] = []
    out_v: list[list[float]] = []
    done = [0]
    skipped = [0]
    fails: dict[int, int] = {}
    paused = threading.Event()
    stop = threading.Event()

    def flush(force: bool) -> None:
        with lock:
            if out_h and (force or len(out_h) >= _SHARD_ROWS):
                _write_shard(cfg, out_h[:], out_v[:])
                out_h.clear()
                out_v.clear()

    def worker(srv: _Server) -> None:
        while srv.alive and not stop.is_set():
            if paused.is_set():
                time.sleep(5)
                continue
            try:
                lo, hi = work.get_nowait()
            except queue.Empty:
                return
            items = [(int(h), embed_text(t or "", b or "")) for h, t, b, _ in rows[lo:hi]]
            try:
                vecs = _embed(srv, cfg, [t for _, t in items])
            except Exception as e:  # noqa: BLE001 - requeue on any server failure
                with lock:
                    fails[lo] = fails.get(lo, 0) + 1
                    give_up = fails[lo] >= _MAX_TRIES
                if give_up:
                    print(f"embed: batch {lo}-{hi} failed {_MAX_TRIES} times; skipped", file=sys.stderr)
                    continue
                work.put((lo, hi))
                print(f"embed: {srv.url}: {e!r}; retry", file=sys.stderr, flush=True)
                time.sleep(10)
                continue
            with lock:
                for (h, t), v in zip(items, vecs, strict=True):
                    if text_hash(t) != h:
                        skipped[0] += 1  # the index changed under the job; skip
                        continue
                    out_h.append(h)
                    out_v.append(v)
                done[0] += len(items)
            flush(False)

    def monitor() -> None:
        t0 = time.time()
        last = 0.0
        while not stop.wait(15):
            try:
                free, temp = _gpu()
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                print(f"embed: nvidia-smi failed: {e!r}; pausing", file=sys.stderr, flush=True)
                paused.set()
                continue
            if temp > max_temp:
                paused.set()
            elif paused.is_set():
                paused.clear()
            extra = [s for s in servers if s.proc is not None and s.alive]
            if free < min_free_vram and extra:
                print(f"embed: {free} MiB free VRAM; stopping {extra[-1].url}", file=sys.stderr)
                extra[-1].stop()
            if time.time() - last >= 60:
                last = time.time()
                rate = done[0] / max(time.time() - t0, 1)
                eta = (total - done[0]) / max(rate, 1e-9) / 3600
                print(
                    f"embed: {done[0]}/{total} ({rate:.0f}/s, eta {eta:.1f} h) "
                    f"vram free {free} MiB, {temp} C{', paused' if paused.is_set() else ''}",
                    file=sys.stderr,
                    flush=True,
                )

    mon = threading.Thread(target=monitor, daemon=True)
    mon.start()
    threads = [threading.Thread(target=worker, args=(s,)) for s in servers]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        stop.set()
        flush(True)
        for s in servers:
            if s.proc is not None:
                s.stop()
    if skipped[0]:
        print(f"embed: skipped {skipped[0]} texts whose hash changed", file=sys.stderr)
    print(f"embed: wrote {done[0] - skipped[0]} vectors", file=sys.stderr, flush=True)
    return done[0] - skipped[0]
