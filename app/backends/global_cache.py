"""Standalone worker helper for RunPod's object-backed Global Volume.

The launcher appends a trusted list of core weights. Nothing from the mount
is imported or executed. Every inference uses a local copy so the first render
does not silently pay for a deferred read of the remote models.
"""
from __future__ import annotations

import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import shutil
import tempfile
import time


MOUNT = "/h3-global"
PREFIX = "h3-core-v1"
BLOCK = 8 * 1024 * 1024


def _verify(source: Path, size: int, digest: str, output=None) -> bool:
    """Bound both RAM and the number of bytes accepted from an object."""
    sha = hashlib.sha256()
    remaining = size
    with source.open("rb") as incoming:
        while remaining:
            chunk = incoming.read(min(remaining, BLOCK))
            if not chunk:
                return False
            sha.update(chunk)
            if output is not None:
                output.write(chunk)
            remaining -= len(chunk)
        return not incoming.read(1) and sha.hexdigest() == digest


def restore(remote: Path, local: Path, size: int, digest: str) -> bool:
    if remote.is_symlink() or not remote.is_file() or remote.stat().st_size != size:
        return False
    # Atomic rename is only needed on the worker's own filesystem. Interrupted
    # copies never become models, even if they already have the expected size.
    out = tempfile.NamedTemporaryFile(dir=local.parent, suffix=".partial", delete=False)
    tmp = Path(out.name)
    try:
        with out:
            if not _verify(remote, size, digest, out):
                return False
        os.replace(tmp, local)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def seed(remote: Path, local: Path, size: int, digest: str) -> bool:
    # An explicitly designated single writer. Never copy a folder, its HF
    # metadata, or a model that differs from the pinned bytes.
    if local.is_symlink() or not local.is_file() or local.stat().st_size != size:
        return False
    if not _verify(local, size, digest) or remote.is_symlink():
        return False
    remote.parent.mkdir(exist_ok=True)
    with local.open("rb") as source, remote.open("wb") as out:
        shutil.copyfileobj(source, out, length=BLOCK)
    return True


def run(mode: str, plan: dict, stage: Path, mount: Path, hits: Path, status: Path) -> None:
    started = time.monotonic()
    if not os.path.ismount(mount) or (mount / PREFIX).is_symlink():
        print("[h3studio] Global Volume unavailable, skipping cache", flush=True)
        return
    operation = {"restore": restore, "seed": seed}[mode]
    restored = set(json.loads(hits.read_text())) if mode == "seed" and hits.is_file() else set()
    todo = {name: spec for name, spec in plan.items() if name not in restored}
    completed = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        tasks = {}
        for name, (size, digest, _) in todo.items():
            remote = mount / PREFIX / (digest + ".safetensors")
            tasks[pool.submit(operation, remote, stage / name, size, digest)] = name
        for i, task in enumerate(as_completed(tasks), 1):
            name = tasks[task]
            try:
                if task.result():
                    completed.append(name)
                else:
                    print(f"[h3studio] cache {mode} skipped: {name}", flush=True)
            except OSError as exc:
                print(f"[h3studio] cache {mode} {type(exc).__name__}: {name}", flush=True)
            status.write_text(f"Global Volume {mode} {i}/{len(todo)} ({len(completed)} verified)")
    if mode == "restore":
        hits.write_text(json.dumps(completed))
    elapsed = time.monotonic() - started
    total = sum(plan[name][0] for name in completed)
    print(f"[h3studio] cache {mode} files={len(completed)}/{len(todo)} "
          f"bytes={total} seconds={elapsed:.2f}", flush=True)
