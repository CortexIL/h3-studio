"""The Lab: developers try the add-ons that are not in the studio yet.

Every route here carries `require_developer` - admins, plus anyone an admin
switched Developer on for. A Lab clip is an ordinary job in the caller's own
"My clips", labelled "Lab <run> · <version>" so the page can put the versions
of one run side by side; the label is also what the clip downloads as.
"""
from __future__ import annotations

import random
import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .. import storage as storage_mod
from ..auth import require_developer
from ..sinks import video_frame_count
from ..store import jobs as jobs_store
from ..store import projects
from ..workflows import REGEN_PRESET, REGEN_PROMPT_PREFIX
from .jobs import _job_or_404, allowed_keys
from .shapes import public_job

router = APIRouter(prefix="/api/lab")

# The versions a comparison may ask for, in the order the page shows them, and
# the name each one's clip carries. Balanced and Sharp are the studio's own,
# there to compare against.
VERSIONS = {
    "balanced": "Balanced (today)",
    "sharp": "Sharp",
    "sharp_plus": "Sharp+",
    "lab_vdn": "VDN",
    "lab_pika": "Pika Flex",
}


def _label(run: str, name: str) -> str:
    return f"{jobs_store.LAB_LABEL}{run} · {name}"


class Compare(BaseModel):
    prompt: str
    image: str | None = None
    seconds: int = 5
    # Adding a new experiment must not increase the cost of an existing request.
    versions: list[str] = ["balanced", "sharp", "lab_vdn", "lab_pika"]
    keep_audio: bool = True


@router.post("/compare")
async def compare(body: Compare, request: Request,
                  user: dict = Depends(require_developer)) -> dict[str, Any]:
    """One clip per version, all from the same picture, words and seed - the
    only difference between them is the version."""
    cfg = request.app.state.cfg
    prompt = body.prompt.strip()
    if not prompt:
        raise HTTPException(400, "write what should happen in the clip")
    versions = [v for v in VERSIONS if v in set(body.versions)]
    if not versions:
        raise HTTPException(400, f"pick at least one of {', '.join(VERSIONS)}")
    for v in versions:
        if v not in cfg.generation.presets:
            raise HTTPException(400, f"unknown preset {v!r}")
    project_id = await projects.personal_for(user["id"])
    refs = await allowed_keys(user["id"], project_id, [body.image] if body.image else [])
    if body.image and not refs:
        raise HTTPException(400, "that picture is not one of your uploads")
    run = secrets.token_hex(2)
    seed = random.randint(0, 2**31 - 1)
    seconds = max(4, min(15, body.seconds))
    created = [await jobs_store.add(
        user["id"], prompt[:2000], seconds=seconds, ref_images=refs, seed=seed,
        mode="i2v" if refs else "t2v", preset=v, keep_audio=body.keep_audio,
        label=_label(run, VERSIONS[v]), project_id=project_id) for v in versions]
    return {"run": run, "created": created, "seed": seed}


class Redraw(BaseModel):
    # Also queue today's "Enlarge to 1080p" of the same clip, to compare.
    with_enlarge: bool = True


@router.post("/redraw/{job_id}")
async def redraw(job_id: str, body: Redraw, request: Request,
                 user: dict = Depends(require_developer)) -> dict[str, Any]:
    """NVIDIA's 1080p redraw of a finished clip, beside today's enlargement."""
    src = await _job_or_404(user, job_id, "make")
    if src["status"] != "done" or not src.get("output_key"):
        raise HTTPException(404, "that clip has nothing to redraw yet")
    if src.get("mode") == "upscale":
        raise HTTPException(400, "that clip is already an enlargement")
    run = secrets.token_hex(2)
    common = dict(seconds=src["seconds"], ref_images=[src["output_key"]], mode="upscale",
                  keep_audio=src.get("keep_audio"), source_job_id=src["id"],
                  project_id=src["project_id"])
    created = [await jobs_store.add(
        user["id"], f"{REGEN_PROMPT_PREFIX}{src['prompt']}"[:2000], preset=REGEN_PRESET,
        label=_label(run, "1080p redraw"), **common)]
    if body.with_enlarge:
        try:
            data = await request.app.state.storage.get(src["output_key"])
        except storage_mod.ObjectMissing:
            raise HTTPException(404, "that clip's file is no longer stored")
        frames = await run_in_threadpool(video_frame_count, data)
        created.append(await jobs_store.add(
            user["id"], f"Upscale ×2 · {src['prompt']}"[:2000], preset="hd1080up",
            upscale_factor=2, source_frames=frames,
            label=_label(run, "1080p enlarge (today)"), **common))
    return {"run": run, "created": created}


@router.get("/jobs")
async def lab_jobs(user: dict = Depends(require_developer)) -> dict[str, Any]:
    """My Lab clips, newest first; the page groups them by run."""
    rows = await jobs_store.lab_for(user["id"])
    return {"jobs": [public_job(r) for r in rows]}
