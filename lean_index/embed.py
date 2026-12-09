"""Embed the pending texts of the index with ollama's llama-server.

See Note [Embedding job].
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import FrameType
from typing import Any, cast

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from .build import embed_text, text_hash
from .config import Config

# Note [Embedding job]
# ~~~~~~~~~~~~~~~~~~~~
# `ollama serve` runs an embedding-only model with one sequence per forward
# pass (it starts its runner with `-np 1`), so one server embeds about 30
# Lean texts per second. The job therefore starts the runner that ollama
# bundles, `llama-server`, by itself, on the port after `cfg.ollama`:
# * the model file is the GGUF blob of `cfg.model` in the ollama store;
# * `-np` slots (default 16) let one forward pass embed many texts;
# * the slots have 2048 tokens each, as ollama's runner has;
# * the audio projector of the model is not loaded.
# This embeds about 525 texts per second in about 600 MiB of VRAM. Its
# vectors agree with those of ollama's `/api/embed` (cosine at least 0.9998
# on a sample), so queries still go to the ollama server at `cfg.ollama`.
# The job truncates each vector to `cfg.dims` and normalizes it, as ollama
# does for `dimensions`.
#
# Resource limits (Matti, 2026-12-08):
# * Keep at least `--min-free-vram` MiB of VRAM free (default 4096). The job
#   does not start if less than that plus 1024 MiB is free. If free VRAM
#   falls below the limit during the run, the job stops.
# * Pause while the GPU is hotter than `--max-temp` degrees C.
#
# The job reads the pending texts from the live index (read-only) and
# writes vectors to Parquet shards in `cfg.shards`. It never writes the
# index. A shard is written to a temporary name and then renamed, so a kill
# loses at most one unwritten shard. SIGTERM to the Python process writes
# the current shard and stops the server. A restart skips
# every hash that a shard or the index already holds. `lidx build` loads
# the shards into the index.
#
# Order: module docs, then the nLab, cslib, cslib-frontier, the CS and logic areas of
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
         CASE WHEN repo IN ('nlab', 'cslib', 'cslib-frontier') THEN 1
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


def _model_file(models: Path, model: str) -> Path:
    """Return the GGUF blob of an ollama model such as `name:tag`."""
    name, _, tag = model.partition(":")
    manifest = models / "manifests/registry.ollama.ai/library" / name / (tag or "latest")
    layers: list[dict[str, str]] = json.loads(manifest.read_text())["layers"]
    digest = next(x["digest"] for x in layers if x["mediaType"] == "application/vnd.ollama.image.model")
    return models / "blobs" / digest.replace(":", "-")


def _start_server(cfg: Config, models: Path, slots: int, log: Path) -> subprocess.Popen[bytes]:
    """Start ollama's bundled llama-server and wait until it is ready."""
    ollama = shutil.which("ollama")
    if ollama is None:
        raise RuntimeError("ollama is not on PATH")
    lib = Path(ollama).resolve().parent.parent / "lib/ollama"
    cuda = sorted(lib.glob("cuda_v*/libggml-cuda.so"))[-1]
    env = os.environ | {
        "LD_LIBRARY_PATH": f"{lib}:{cuda.parent}",
        "GGML_BACKEND_PATH": str(cuda),
        "CUDA_VISIBLE_DEVICES": "0",
    }
    port = int(cfg.ollama.rsplit(":", 1)[1]) + 1
    args = [
        str(lib / "llama-server"),
        *("--model", str(_model_file(models, cfg.model))),
        *("--host", "127.0.0.1", "--port", str(port)),
        *("--no-webui", "--offline", "--embedding", "--flash-attn", "auto"),
        *("-np", str(slots), "-c", str(2048 * slots), "-b", "2048", "-ub", "2048"),
        *("-lv", "2"),  # warnings and errors only: info lines gave 1.5 GB in 3 hours
    ]
    with log.open("ab") as fh:
        proc = subprocess.Popen(args, env=env, stdout=fh, stderr=fh, start_new_session=True)
    for _ in range(120):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2):
                return proc
        except OSError:
            if proc.poll() is not None:
                break
            time.sleep(0.5)
    proc.kill()
    raise RuntimeError(f"llama-server on port {port} did not start; see {log}")


def _embed(url: str, dims: int, texts: list[str]) -> list[list[float]]:
    out = _post(f"{url}/v1/embeddings", {"input": texts}, 600)
    data = cast(list[dict[str, Any]], out["data"])
    vecs: list[list[float]] = []
    for d in sorted(data, key=lambda d: int(d["index"])):
        v = cast(list[float], d["embedding"])[:dims]
        n = sum(x * x for x in v) ** 0.5
        vecs.append([x / n for x in v])
    return vecs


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
    slots: int,
    workers: int,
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

    free, _ = _gpu()
    if free < min_free_vram + 1024:
        print(f"embed: only {free} MiB free VRAM; not starting", file=sys.stderr)
        return 0
    log = cfg.shards.parent / "llama-server.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    proc = _start_server(cfg, Path(models), slots, log)
    url = f"http://127.0.0.1:{int(cfg.ollama.rsplit(':', 1)[1]) + 1}"
    print(f"embed: {slots} slots, {workers} workers, free VRAM {_gpu()[0]} MiB", file=sys.stderr, flush=True)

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

    def worker() -> None:
        while not stop.is_set():
            if paused.is_set():
                time.sleep(5)
                continue
            try:
                lo, hi = work.get_nowait()
            except queue.Empty:
                return
            items = [(int(h), embed_text(t or "", b or "")) for h, t, b, _ in rows[lo:hi]]
            try:
                vecs = _embed(url, cfg.dims, [t for _, t in items])
            except Exception as e:  # noqa: BLE001 - requeue on any server failure
                with lock:
                    fails[lo] = fails.get(lo, 0) + 1
                    give_up = fails[lo] >= _MAX_TRIES
                if give_up:
                    print(f"embed: batch {lo}-{hi} failed {_MAX_TRIES} times; skipped", file=sys.stderr)
                    continue
                work.put((lo, hi))
                print(f"embed: {e!r}; retry", file=sys.stderr, flush=True)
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
            if free < min_free_vram or proc.poll() is not None:
                print(f"embed: {free} MiB free VRAM, server exit {proc.poll()}; stopping", file=sys.stderr)
                stop.set()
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
    threads = [threading.Thread(target=worker) for _ in range(workers)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        stop.set()
        flush(True)
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
    if skipped[0]:
        print(f"embed: skipped {skipped[0]} texts whose hash changed", file=sys.stderr)
    print(f"embed: wrote {done[0] - skipped[0]} vectors", file=sys.stderr, flush=True)
    return done[0] - skipped[0]
