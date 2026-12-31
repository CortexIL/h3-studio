"""The queue, from the browser's side. Every read is scoped to the caller."""
from __future__ import annotations

import shutil
import re
import subprocess
import time
from pathlib import PurePosixPath
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .. import controls, sequence
from .. import storage as storage_mod
from ..auth import current_user, is_developer
from ..sinks import tail_clip_bytes, video_frame_count
from ..estimate import estimate_batch, extra_download_gb
from .. import effects as effects_mod
from ..modes import OFFERED as MODES
from ..modes import NO_AUDIO_GUIDE, REF_COUNTS, REF_ERRORS, without_picture
from ..store import jobs as jobs_store
from ..store import projects
from .projects import project_scope, require
from .shapes import public_job, rights

router = APIRouter(prefix="/api", tags=["jobs"],
                   dependencies=[Depends(current_user)])

MAX_TAKES = 10
# A ceiling on how many clips one press can queue. Re-running a selection is the
# cheapest way in this whole app to spend a lot of money by accident.
MAX_AGAIN = 200


def split_prompts(text: str, mode: str | None) -> list[str]:
    """Turn the prompt box into one or more prompts.

    Single is the default because the two mistakes are not symmetrical: splitting
    a paragraph that happened to contain a line break silently produces extra
    clips from half-sentences and bills for them, while failing to split merely
    produces one job you can see and fix.
    """
    if (mode or "single") == "lines":
        return [ln.strip() for ln in text.splitlines() if ln.strip()]
    text = text.strip()
    return [text] if text else []


class BoardScene(BaseModel, extra="forbid"):
    kind: Literal["generate", "image", "clip"]
    seconds: int = Field(ge=1, le=600, strict=True)
    take: int = Field(default=10, ge=8, le=15, strict=True)
    preset: Literal["sharp", "turbo", "balanced", "final"] = "sharp"
    source: str | None = Field(default=None, max_length=256)


class NewJobs(BaseModel):
    prompts: str = ""
    sequence: Literal["minute", "preview", "custom"] | None = None
    segment_seconds: int | None = None
    segment_lengths: list[int] = Field(default_factory=list, max_length=85)
    continuity: Literal["frame", "extend", "reference"] | None = None
    scenes: list[str] = Field(default_factory=list, max_length=85)
    storyboard: list[BoardScene] | None = Field(default=None, min_length=1, max_length=85)
    split: str | None = None          # "single" (default) or "lines"
    seconds: int | None = None
    preset: str | None = None
    seed: int | None = None
    mode: str | None = None
    ref_images: list[str] = Field(default_factory=list)
    count: int = 1                    # takes per prompt, each with its own seed
    # None leaves it to the install's own setting, which is what every clip
    # queued before the composer had a sound switch was rendered under.
    keep_audio: bool | None = None
    # Sound direction, kept apart from the shot: H3 reads a separate soundscape
    # and music description far better than sound words inside the prompt.
    sound: str | None = None
    music: str | None = None
    # Render controls on top of the preset. None = the preset's own value.
    steps: int | None = None
    shift_video: float | None = None
    shift_audio: float | None = None
    width: int | None = None
    height: int | None = None
    # Images pinned at a moment inside the clip, in seconds from its start.
    keyframes: list["Keyframe"] = Field(default_factory=list)
    # A voice or audio track the clip must follow (an upload key).
    audio: str | None = None
    # References mode only: reference videos and standalone audio clips.
    ref_videos: list[str] = Field(default_factory=list)
    ref_audios: list[str] = Field(default_factory=list)
    # Effect presets by name (app/effects.py); unknown names are dropped, not refused.
    effects: list[str] = Field(default_factory=list)


MAX_REF_MEDIA = 3


async def _reference_media(user_id: str, project_id: str, body: "NewJobs", mode: str,
                           images: list[str]) -> tuple[list[str], list[str]]:
    """The reference videos and audio a References job carries."""
    videos = (await allowed_keys(user_id, project_id, body.ref_videos))[:MAX_REF_MEDIA]
    audios = (await allowed_keys(user_id, project_id, body.ref_audios))[:MAX_REF_MEDIA]
    if mode != "r2v":
        if videos or audios:
            raise HTTPException(400, "reference videos and audio are for the References mode")
        return [], []
    if not (images or videos or audios):
        raise HTTPException(400, "references need at least one image, video or audio clip")
    if body.keyframes or body.audio:
        raise HTTPException(400, "references cannot be combined with keyframes or an "
                                 "audio track to follow - use them as references instead")
    return videos, audios


async def _audio_guide(user_id: str, project_id: str, body: "NewJobs",
                       mode: str) -> str | None:
    if not body.audio:
        return None
    if not await allowed_keys(user_id, project_id, [body.audio]):
        raise HTTPException(400, "that audio track is not one of yours or this project's")
    if reason := NO_AUDIO_GUIDE.get(mode):
        # r2v never reaches this - _reference_media refuses the pair first, and
        # says so in the language of references rather than of audio.
        raise HTTPException(400, reason)
    if body.keep_audio is False:
        raise HTTPException(400, "an audio track needs the sound switch on, or it would be "
                                 "stripped from the finished clip")
    return body.audio


class Keyframe(BaseModel):
    key: str
    at: float


MAX_KEYFRAMES = 6
# Two anchors closer than this fight over the same frames.
MIN_KEYFRAME_GAP = 0.25


async def _keyframes(user_id: str, project_id: str, body: "NewJobs",
                     seconds: int) -> list[dict[str, Any]]:
    """The clip's keyframes: allowed keys only, strictly inside the clip, in order."""
    if len(body.keyframes) > MAX_KEYFRAMES:
        raise HTTPException(400, f"at most {MAX_KEYFRAMES} keyframes")
    owned = set(await allowed_keys(user_id, project_id, [k.key for k in body.keyframes]))
    kept = sorted(({"key": k.key, "at": round(float(k.at), 2)}
                   for k in body.keyframes if k.key in owned), key=lambda k: k["at"])
    for k in kept:
        # 0 is the start frame's job and the last frame is Start to end's.
        if not 0 < k["at"] < seconds:
            raise HTTPException(400, f"a keyframe must sit inside the clip: 0 < at < {seconds}")
    for a, b in zip(kept, kept[1:]):
        if b["at"] - a["at"] < MIN_KEYFRAME_GAP:
            raise HTTPException(400, "keyframes need at least a quarter second between them")
    return kept


def _controls(body: "NewJobs") -> dict[str, Any]:
    """The clip's overrides, validated, as keyword arguments for the store."""
    try:
        grid = sequence.render_size(body.width, body.height) if body.sequence else {}
        controls.validate(body.steps, body.shift_video, body.shift_audio,
                          grid.get("width", body.width), grid.get("height", body.height))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"steps": body.steps, "shift_video": body.shift_video,
            "shift_audio": body.shift_audio, "width": body.width, "height": body.height}


class JobPatch(BaseModel):
    """Every field optional - the editor sends only what changed."""
    prompt: str | None = None
    seconds: int | None = None
    preset: str | None = None
    mode: str | None = None
    ref_images: list[str] | None = None


class AgainAllBody(BaseModel):
    status: str = "done"


class AgainMany(BaseModel):
    """The clips to queue fresh takes of."""
    ids: list[str] = Field(default_factory=list)


async def allowed_keys(user_id: str, project_id: str, keys: list[str]) -> list[str]:
    """Keep only the object keys this caller may put on a clip in `project_id`.

    The list arrives from the browser, so anything else is dropped here rather
    than trusted into a job row. Allowed: the caller's own uploads, and keys a
    clip in this same project already uses - which is what "Use again" on a
    teammate's clip sends. The project is the one the clip is going into, never
    "any project I am in": that would let an editor of two projects carry a
    picture out of one and into the other.
    """
    keys = [k for k in keys if ".." not in k]
    prefix = f"uploads/{user_id}/"
    shared = await jobs_store.keys_in_project(
        project_id, [k for k in keys if not k.startswith(prefix)])
    return [k for k in keys if k.startswith(prefix) or k in shared]


def check_refs(mode: str, refs: list[str]) -> None:
    """Refuse a mode whose inputs are missing, rather than rendering the wrong thing.

    Counted after allowed_keys(), deliberately. That filter *drops* a key belonging
    to someone else rather than refusing it, so a start-to-end job sent with
    another person's end frame would arrive here with a single image - and bind it
    as the start frame. Counting afterwards turns that into a 400 instead of a clip
    nobody asked for.
    """
    span = REF_COUNTS.get(mode)
    if span is not None and not (span[0] <= len(refs) <= span[1]):
        raise HTTPException(400, REF_ERRORS[mode])


def check_clip_preset(preset: str, mode: str, refs: list[str]) -> None:
    """Reject incompatible Sharp+ jobs before they reach a paid worker."""
    if preset == "sharp_plus" and (mode not in ("t2v", "i2v") or len(refs) > 1):
        raise HTTPException(400, "Sharp+ supports text or a single start image")


def _direction(text: str | None) -> str | None:
    """A sound or music description, or None when the field was left empty."""
    cleaned = (text or "").strip()[:1000]
    return cleaned or None


MANAGE_DENIED = ("Only the person who made this clip, or the project's owner, "
                 "can change it.")


async def _job_or_404(user: dict, job_id: str,
                      need: Literal["view", "make", "manage"] = "view") -> dict[str, Any]:
    """A clip the caller may see, and (for `make` / `manage`) may also act on.

    404 for a non-member: a 403 would confirm that somebody else's job with this
    id exists. A member who lacks the right already sees the clip, so they get
    the 403 and the reason.
    """
    job = await jobs_store.get_for(user["id"], job_id)
    if job is None:
        raise HTTPException(404, "no such job")
    if need == "make":
        require(job, "make")
    elif need == "manage" and not rights(user["id"], job["user_id"],
                                         job["my_role"])["can_manage"]:
        raise HTTPException(403, MANAGE_DENIED)
    return job


async def _target_project(user: dict, scope: dict | None) -> str:
    """Where a new clip goes: the scoped project (if they may make there), else My clips."""
    if scope is None:
        return await projects.personal_for(user["id"])
    require(scope, "make")
    return scope["id"]


async def _again(user_id: str, job: dict[str, Any]) -> str:
    """Queue a fresh copy of `job` for `user_id`, in the clip's own project."""
    return await jobs_store.add(
        user_id, job["prompt"], seconds=job["seconds"],
        sequence=job.get("sequence_done") is not None,
        sequence_plan=job.get("sequence_plan"), sequence_style=job.get("sequence_style"),
        sequence_scenes=job.get("sequence_scenes"), sequence_board=job.get("sequence_board"),
        ref_images=job["ref_images"], mode=job["mode"], preset=job["preset"],
        keep_audio=job.get("keep_audio"),
        sound=job.get("sound"), music=job.get("music"),
        keyframes=job.get("keyframes") or [], audio_key=job.get("audio_key"),
        upscale_factor=job.get("upscale_factor"), source_frames=job.get("source_frames"),
        source_job_id=job.get("source_job_id"),
        ref_videos=job.get("ref_videos") or [], ref_audios=job.get("ref_audios") or [],
        effects=job.get("effects") or [], label=job.get("label"),
        project_id=job["project_id"],
        **{k: job.get(k) for k in controls.FIELDS})


@router.get("/jobs")
async def list_jobs(request: Request, limit: int = Query(default=jobs_store.FEED_LIMIT, ge=1,
                                       le=jobs_store.MAX_FEED_LIMIT),
                    scope: dict | None = Depends(project_scope),
                    user: dict = Depends(current_user)) -> dict[str, Any]:
    """A page of this caller's feed, and the true size of the whole of it.

    Paged because this is polled every few seconds and an unbounded feed would
    be sent again and again. `counts` is what stops the page pretending to be
    the total: the browser can say "300 of 812" and ask for the rest, instead of
    quietly showing a number that is really just the ceiling.
    """
    pid = scope["id"] if scope else None
    rows = await jobs_store.list_for(user["id"], limit, project_id=pid)
    positions = await jobs_store.queue_positions_for(user["id"], project_id=pid)
    counts = await jobs_store.feed_counts_for(user["id"], project_id=pid)
    return {"jobs": [public_job(r, positions.get(r["id"]),
                                rendering_slot=request.app.state.orch.rendering_slot(r["id"]),
                                rights=rights(user["id"], r["user_id"], scope["my_role"])
                                if scope else None) for r in rows],
            "counts": counts, "shown": len(rows), "limit": limit,
            "has_more": len(rows) < counts["all"]}


async def _shaped(user: dict, job: dict[str, Any], request: Request) -> dict[str, Any]:
    position = (await jobs_store.queue_position(job["id"])
                if job["status"] == "queued" else None)
    return public_job(job, position,
                      rendering_slot=request.app.state.orch.rendering_slot(job["id"]),
                      rights=rights(user["id"], job["user_id"], job["my_role"]))


def _board_rows(body: NewJobs) -> list[dict] | None:
    return [s.model_dump() for s in body.storyboard] if body.storyboard else None


async def _check_board(body: NewJobs, request: Request, user: dict, project: str):
    rows = body.storyboard or []
    if not rows:
        return
    if len(rows) != len(body.scenes):
        raise HTTPException(400, "Every scene needs its own description")
    keys = [s.source for s in rows if s.source]
    if await allowed_keys(user["id"], project, keys) != keys:
        raise HTTPException(400, "Scene media unavailable")
    available = request.app.state.cfg.generation
    for i, scene in enumerate(rows, 1):
        if scene.kind != "clip" and not available.allows(scene.preset, is_developer(user)):
            raise HTTPException(400, f"Scene {i}: unavailable preset")
        if scene.kind == "generate":
            if scene.source is not None:
                raise HTTPException(400, f"Scene {i}: unexpected media")
            continue
        key = scene.source or ""
        if scene.kind == "image":
            if not key.endswith(".frame.png"):
                raise HTTPException(400, f"Scene {i}: choose an opening image")
        else:
            match = re.fullmatch(r"uploads/[^/]+/[0-9a-f]{16}\.([pl]|fit)\.(\d{1,3})\.scene\.mp4", key)
            if (not match or int(match[2]) < scene.seconds or
                    (match[1] == "fit" and not (body.width and body.height)) or
                    (match[1] != "fit" and match[1] != ("p" if (body.width or 1344) < (body.height or 768) else "l"))):
                raise HTTPException(400, f"Scene {i}: clip is too short or has a different orientation")
        if not await request.app.state.storage.head(key):
            raise HTTPException(400, f"Scene {i}: source file unavailable")


def _sequence_options(body: NewJobs):
    if board := _board_rows(body):
        total = sum(r["seconds"] for r in board)
        if (body.sequence != "custom" or body.continuity != "frame" or body.ref_images
                or body.segment_seconds is not None or body.segment_lengths
                or body.seconds != total or total > 600 or body.preset not in sequence.QUALITIES
                or body.mode not in (None, "t2v")):
            raise HTTPException(400, "Check storyboard duration, aspect ratio and frame continuity")
        steps = sequence.board_steps(board)
        if len(steps) > 85:
            raise HTTPException(400, "A storyboard can have up to 85 parts")
        if any(not s.strip() or len(s.strip()) > 900 for s in body.scenes):
            raise HTTPException(400, "Use 1 to 900 characters per scene")
        return total, tuple(step["length"] for step in steps), "frame"
    if not body.sequence:
        if body.segment_seconds is not None or body.segment_lengths or body.scenes or body.continuity:
            raise HTTPException(400, "Choose continuous video to set scenes or take lengths")
        return None
    if body.preset is not None and body.preset not in sequence.QUALITIES:
        raise HTTPException(400, "Choose Quick, Balanced, Sharp or Best")
    # Keep the timing of older clients. New composer requests frame explicitly.
    style = body.continuity or ("reference" if body.sequence == "minute" else "extend")
    if len(body.ref_images) > 1 or body.mode not in (None, "i2v" if body.ref_images else "t2v"):
        raise HTTPException(400, "Choose one opening frame or text only")
    if body.sequence == "custom":
        seconds = 60 if body.seconds is None else body.seconds
        try:
            plan = sequence.make_plan(seconds, 10 if body.segment_seconds is None
                                      else body.segment_seconds, body.segment_lengths, style=style)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    else:
        seconds = sequence.LENGTHS[body.sequence]
        if body.seconds not in (None, seconds) or body.segment_seconds is not None or body.segment_lengths:
            raise HTTPException(400, "Choose custom for adjustable lengths")
        plan = ((10,) * 6 if style == "frame" and seconds == 60 else sequence.PLANS[seconds])
    if (len(body.scenes) > len(plan) or
            any(not x.strip() or len(x.strip()) > 900 for x in body.scenes)):
        raise HTTPException(400, "Use up to one non-empty scene per take, 900 characters per scene")
    return seconds, plan, style


@router.post("/jobs")
async def add_jobs(body: NewJobs, request: Request,
                   scope: dict | None = Depends(project_scope),
                   user: dict = Depends(current_user)) -> dict[str, Any]:
    project_id = await _target_project(user, scope)
    cfg = request.app.state.cfg
    prompts = split_prompts(body.prompts, body.split)
    if not prompts:
        raise HTTPException(400, "no prompts given")
    options = _sequence_options(body)
    if options:
        if (body.split not in (None, "single") or body.count != 1 or len(prompts) != 1
                or body.keyframes
                or body.audio or body.ref_videos or body.ref_audios):
            raise HTTPException(400, "Use one story and the continuous video controls")
        if body.seed is not None and not 0 <= body.seed < 2**63:
            raise HTTPException(400, "Invalid seed")
        limit = 800 if body.scenes else 1800
        if len(prompts[0]) > limit or max(len(body.music or ""), len(body.sound or "")) > 400:
            raise HTTPException(400, f"Use up to {limit} prompt characters and 400 per sound field")
        if not all(shutil.which(tool) for tool in ("ffmpeg", "ffprobe")):
            raise HTTPException(503, "Continuous video needs FFmpeg and ffprobe")
        body.mode = "i2v" if body.ref_images else "t2v"
        body.preset = body.preset or "sharp"
    takes = max(1, min(MAX_TAKES, body.count))
    preset = body.preset or cfg.generation.default_preset
    if not cfg.generation.allows(preset, is_developer(user)):
        raise HTTPException(400, f"unknown preset {preset!r}")
    mode = body.mode or cfg.generation.default_mode
    if mode not in MODES:
        raise HTTPException(400, f"unknown mode {mode!r}")
    refs = await allowed_keys(user["id"], project_id, body.ref_images)
    await _check_board(body, request, user, project_id)
    if options and body.ref_images:
        if (refs != body.ref_images or not refs[0].endswith(".frame.png")
                or not await request.app.state.storage.head(refs[0])):
            raise HTTPException(400, "Opening frame unavailable. Choose the source again.")
    mode = without_picture(mode, refs)
    check_refs(mode, refs)
    check_clip_preset(preset, mode, refs)
    seconds = (options[0] if options
               else controls.clip_seconds(preset, body.seconds or cfg.generation.default_seconds))
    knobs = _controls(body)
    ref_videos, ref_audios = await _reference_media(user["id"], project_id, body, mode, refs)
    keyframes = await _keyframes(user["id"], project_id, body, seconds)
    audio_key = await _audio_guide(user["id"], project_id, body, mode)
    created: list[str] = []
    for prompt in prompts:
        for _ in range(takes):
            # Only pin the seed for a single take; several takes sharing one seed
            # would come out identical, which is never what "3 takes" means.
            seed = body.seed if (body.seed is not None and takes == 1) else None
            created.append(await jobs_store.add(
                user["id"], prompt[:2000], seconds=seconds, ref_images=refs,
                seed=seed, mode=mode, preset=preset, keep_audio=body.keep_audio,
                sequence=bool(options), sequence_plan=options[1] if options else None,
                sequence_style=options[2] if options else None,
                sequence_scenes=[s.strip() for s in body.scenes] or None,
                sequence_board=_board_rows(body),
                sound=_direction(body.sound), music=_direction(body.music),
                keyframes=keyframes, audio_key=audio_key, ref_videos=ref_videos,
                ref_audios=ref_audios, effects=effects_mod.clean(body.effects),
                project_id=project_id, **knobs))
    return {"created": created, "count": len(created)}


class UpscaleBody(BaseModel):
    # "2x": twice the render size. "1080p": that, conformed to an exact 1920x1080.
    deliver: str = "2x"


UPSCALE_PRESETS = {"2x": "up2x", "1080p": "hd1080up"}


@router.post("/jobs/{job_id}/upscale")
async def upscale(job_id: str, body: UpscaleBody, request: Request,
                  user: dict = Depends(current_user)) -> dict[str, Any]:
    """Enlarge a finished clip: a new job whose input is the clip itself.

    Twice the size through Real-ESRGAN on the same pod, frame by frame, the
    sound carried across. The source stays exactly as it was.
    """
    preset = UPSCALE_PRESETS.get(body.deliver)
    if preset is None:
        raise HTTPException(400, "deliver must be 2x or 1080p")
    src = await _job_or_404(user, job_id, "make")
    if src["status"] != "done" or not src.get("output_key"):
        raise HTTPException(404, "that clip has nothing to upscale yet")
    if src.get("mode") == "upscale":
        raise HTTPException(400, "that clip is already an upscale")
    try:
        data = await request.app.state.storage.get(src["output_key"])
    except storage_mod.ObjectMissing:
        raise HTTPException(404, "that clip's file is no longer stored")
    frames = await run_in_threadpool(video_frame_count, data)
    new_id = await jobs_store.add(
        user["id"], f"Upscale ×2 · {src['prompt']}"[:2000], seconds=src["seconds"],
        ref_images=[src["output_key"]], mode="upscale", preset=preset,
        keep_audio=src.get("keep_audio"), upscale_factor=2, source_frames=frames,
        source_job_id=src["id"], label=src.get("label"),
        project_id=src["project_id"])
    return {"ok": True, "job_id": new_id, "frames": frames}


async def save_start_frame(request: Request, user_id: str, data: bytes, *, video: bool):
    """Convert before queueing, so an unreadable source never starts a paid job."""
    try:
        frame = await run_in_threadpool(sequence.opening_png, data, video=video)
    except (ValueError, OSError, subprocess.SubprocessError, SyntaxError, OverflowError) as exc:
        raise HTTPException(400, "Could not read the opening frame") from exc
    key = storage_mod.upload_key(user_id, ".frame.png")
    await request.app.state.storage.put(key, frame, "image/png")
    return {"key": key, "name": PurePosixPath(key).name, **sequence.source_dimensions(frame)}


@router.post("/jobs/{job_id}/extend-source")
async def extend_source(job_id: str, request: Request, last_frame: bool = False,
                        user: dict = Depends(current_user)) -> dict[str, Any]:
    """Cut the tail off a finished clip I may make from, ready for a job to continue it.

    The tail is stored as a new upload of the caller's own, so the job that
    continues it carries an `uploads/{me}/` key like every other input and
    allowed_keys stays the single place a browser-supplied key is judged. Copying
    rather than pointing at the archived clip also means deleting that clip later
    cannot break a job still waiting in the queue.

    The cut happens here rather than at dispatch on purpose: this leaves the
    orchestrator - the one loop that owns a billing GPU - carrying about a second
    of video instead of a whole clip.
    """
    job = await _job_or_404(user, job_id, "make")
    if job["status"] != "done" or not job.get("output_key"):
        raise HTTPException(404, "that clip has no video to continue")

    store = request.app.state.storage
    try:
        data = await store.get(job["output_key"])
    except storage_mod.ObjectMissing:
        raise HTTPException(404, "that clip's video is gone") from None

    if last_frame:
        return await save_start_frame(request, user["id"], data, video=True)
    tail = await run_in_threadpool(tail_clip_bytes, data)
    if tail is None:
        raise HTTPException(400, "that clip could not be read")

    key = storage_mod.upload_key(user["id"], ".mp4")
    await store.put(key, tail, "video/mp4")
    # The preset comes back so the new clip can be rendered at the size the old
    # one was: the guide is centre-cropped to fit, so a mismatch would continue a
    # cropped version of the source.
    return {"key": key, "name": PurePosixPath(key).name,
            "preset": job["preset"], "seconds": job["seconds"]}


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, request: Request, user: dict = Depends(current_user)) -> dict[str, Any]:
    return await _shaped(user, await _job_or_404(user, job_id), request)


class RepairTake(BaseModel, extra="forbid"):
    prompt: str = Field(min_length=1, max_length=900)


async def _editable_take(user: dict, job_id: str, number: int) -> dict:
    job = await _job_or_404(user, job_id, "manage")
    require(job, "make")
    if not sequence.repairable(job, number-1):
        raise HTTPException(409, "Choose a generated middle take with two saved neighbors before assembly")
    return job


@router.post("/jobs/{job_id}/takes/{number}/repair")
async def repair_take(job_id: str, number: int, body: RepairTake, request: Request,
                      user: dict = Depends(current_user)):
    job = await _editable_take(user, job_id, number)
    prompt = body.prompt.strip()
    if not prompt:
        raise HTTPException(400, "Describe the replacement action")
    _, preset = sequence.repair_settings(job, number-1)
    if not request.app.state.cfg.generation.allows(preset, is_developer(user)):
        raise HTTPException(400, "Take quality unavailable")
    if not await jobs_store.request_repair(job_id, number-1, prompt):
        raise HTTPException(409, "A repair is in progress or this take is locked")
    return {"ok": True}


@router.delete("/jobs/{job_id}/takes/{number}/repair")
async def restore_take(job_id: str, number: int, request: Request, user: dict = Depends(current_user)):
    job = await _editable_take(user, job_id, number)
    token = job["sequence_fixes"].get(str(number-1))
    if not token or not await jobs_store.restore_checkpoint(job_id, number-1, token):
        raise HTTPException(409, "Take is locked or already original")
    await request.app.state.storage.delete(sequence.repair_key(job, token))
    return {"ok": True}


@router.patch("/jobs/{job_id}")
async def patch_job(job_id: str, body: JobPatch, request: Request,
                    user: dict = Depends(current_user)) -> dict[str, Any]:
    """Edit a job.

    A running job is refused rather than silently edited: it is already on the
    GPU, so a change could not take effect and pretending otherwise would be
    worse than saying no. Editing a finished one puts it back in the queue,
    because the only reason to edit a finished job is to run it again.
    """
    cfg = request.app.state.cfg
    job = await _job_or_404(user, job_id, "manage")
    if job.get("sequence_done") is not None:
        raise HTTPException(409, "Copy a continuous video into the form to change it")
    if job["status"] == "running":
        raise HTTPException(409, "that job is generating right now - cancel it first")

    fields: dict[str, Any] = {}
    if body.prompt is not None:
        if not body.prompt.strip():
            raise HTTPException(400, "prompt cannot be empty")
        fields["prompt"] = body.prompt.strip()[:2000]
    if body.preset is not None:
        if not cfg.generation.allows(body.preset, is_developer(user)):
            raise HTTPException(400, f"unknown preset {body.preset!r}")
        fields["preset"] = body.preset
    if body.mode is not None:
        if body.mode not in MODES:
            raise HTTPException(400, f"unknown mode {body.mode!r}")
        fields["mode"] = body.mode
    if body.ref_images is not None:
        fields["ref_images"] = await allowed_keys(user["id"], job["project_id"],
                                                  body.ref_images)

    # A patch may change the mode, the references, or only one of them, so this has
    # to judge the row as it will be afterwards rather than what arrived.
    refs = fields.get("ref_images", list(job.get("ref_images") or []))
    mode = fields.get("mode", job["mode"])
    preset = fields.get("preset", job["preset"])
    check_refs(mode, refs)
    check_clip_preset(preset, mode, refs)
    if body.seconds is not None or body.preset is not None:
        seconds = controls.clip_seconds(preset, job["seconds"] if body.seconds is None else body.seconds)
        if any(k["at"] >= seconds for k in job.get("keyframes") or []):
            raise HTTPException(400, "A keyframe would be outside the new clip duration")
        fields["seconds"] = seconds

    requeued = job["status"] in {"done", "failed", "cancelled"}
    if requeued:
        # Editing a finished clip renders it again, which a viewer never does.
        require(job, "make")
        fields.update(status="queued", attempts=0, error=None, remote_id=None,
                      output_key=None, finished_at=None)
    await jobs_store.update(job_id, **fields)
    return {"ok": True, "requeued": requeued,
            "job": await _shaped(user, await jobs_store.get_for(user["id"], job_id), request)}


@router.post("/jobs/again-all")
async def run_all_again(body: AgainAllBody,
                        user: dict = Depends(current_user)) -> dict[str, Any]:
    """Re-queue every job of mine matching a status - the 'that batch again' case.

    Asked of the store by status rather than by filtering the feed page, which
    is capped: filtering a page re-ran "everything" that happened to be on the
    first screen and silently skipped the rest. The same MAX_AGAIN ceiling as a
    hand-picked selection still applies - this spends money - and the reply says
    whether that ceiling is what stopped it.
    """
    wanted = body.status or "done"
    if wanted not in {"done", "failed", "cancelled"}:
        raise HTTPException(400, "status must be done, failed or cancelled")
    created = 0
    matching = await jobs_store.list_for(user["id"], MAX_AGAIN, statuses=(wanted,))
    # One lookup of the caller's roles: a clip made before they were demoted to
    # viewer must not be re-run into a project they may only watch.
    makers = {p["id"] for p in await projects.list_for(user["id"])
              if p["my_role"] in projects.MAKERS}
    for job in matching:
        if job["project_id"] not in makers:
            continue
        await _again(user["id"], job)
        created += 1
    # Whether the ceiling is what stopped it, rather than a guess at how many
    # are left: the caller can press again, and a wrong number would be worse
    # than none.
    return {"queued": created, "capped": len(matching) == MAX_AGAIN}


@router.post("/jobs/clear-finished")
async def clear_finished(scope: dict | None = Depends(project_scope),
                         user: dict = Depends(current_user)) -> dict[str, Any]:
    return {"removed": await jobs_store.clear_finished_for(
        user["id"], project_id=scope["id"] if scope else None)}


@router.post("/jobs/clear-queued")
async def clear_queued(scope: dict | None = Depends(project_scope),
                       user: dict = Depends(current_user)) -> dict[str, Any]:
    """Empty the backlog. A running job keeps rendering; cancel it separately."""
    return {"removed": await jobs_store.clear_queued_for(
        user["id"], project_id=scope["id"] if scope else None)}


class QueueOrder(BaseModel):
    """Queued job ids, first to render, last."""
    ids: list[str] = Field(default_factory=list)


# A queue this long is a mis-send rather than a drag; the store would happily
# take it, but there is no reason to read an unbounded list off the wire. It
# tracks the feed's own ceiling: the browser sends the order of every waiting
# clip it has, so anything it can show it must also be able to reorder.
MAX_REORDER = jobs_store.MAX_FEED_LIMIT


@router.post("/jobs/order")
async def reorder_queue(body: QueueOrder,
                        user: dict = Depends(current_user)) -> dict[str, Any]:
    """Set the order this caller's queued clips are rendered in.

    `ids` arrives in render order, first to last; the browser holds the reversal
    because its feed reads newest-first while the queue drains oldest-first.

    Ids that are not this user's queued jobs are skipped rather than refused.
    The dispatcher may have claimed one while the drag was in flight, and
    another user's id is simply not theirs to move - which is also why the reply
    counts what moved instead of naming what did not.
    """
    if not body.ids:
        raise HTTPException(400, "no job ids given")
    moved = await jobs_store.reorder_for(user["id"], body.ids[:MAX_REORDER])
    return {"ok": True, "reordered": moved}


@router.post("/jobs/{job_id}/retry")
async def retry(job_id: str, user: dict = Depends(current_user)) -> dict[str, Any]:
    """Put a failed or cancelled job back in the queue.

    Refused for a running job (it is on the GPU) and for a finished one:
    retrying a finished job used to wipe its output_key and drop a paid-for clip
    out of the archive. Re-rolling a finished prompt is what "again" is for.
    """
    require(await _job_or_404(user, job_id, "manage"), "make")   # a retry renders again
    ok = await jobs_store.update_if(
        job_id, ("failed", "cancelled"), status="queued", attempts=0, error=None,
        remote_id=None, output_key=None, started_at=None, finished_at=None)
    if not ok:
        raise HTTPException(409, "only failed or cancelled jobs can be retried")
    return {"ok": True}


@router.post("/jobs/{job_id}/again")
async def run_again(job_id: str, user: dict = Depends(current_user)) -> dict[str, Any]:
    """Queue a fresh copy of a finished job.

    A clone rather than a reset, so the earlier take and its file stay on record -
    re-rolling a prompt is how this is used, and comparing takes is the point. The
    seed is deliberately not copied: reusing it would reproduce the same clip.
    """
    job = await _job_or_404(user, job_id, "make")
    new_id = await _again(user["id"], job)
    return {"ok": True, "job_id": new_id}


@router.post("/jobs/again")
async def run_many_again(body: AgainMany,
                         user: dict = Depends(current_user)) -> dict[str, Any]:
    """Queue a fresh take of several clips at once.

    Ids the caller cannot see, or can only watch, are skipped rather than
    refused. A selection is a list of things somebody pointed at, and one clip deleted in
    another tab should not cost them the other twenty-nine - the same reasoning
    the bulk download follows.

    As with a single re-run, the seed is deliberately not copied: reusing it
    would reproduce the clip they already have.
    """
    if not body.ids:
        raise HTTPException(400, "no clips given")
    queued: list[str] = []
    for job_id in list(dict.fromkeys(body.ids))[:MAX_AGAIN]:
        job = await jobs_store.get_for(user["id"], job_id)
        if job is None or job["my_role"] not in projects.MAKERS:
            continue
        queued.append(await _again(user["id"], job))
    if not queued:
        raise HTTPException(404, "none of those clips are available")
    return {"queued": len(queued), "created": queued}


@router.post("/jobs/{job_id}/cancel")
async def cancel(job_id: str, user: dict = Depends(current_user)) -> dict[str, Any]:
    """Cancel a queued or running job.

    Guarded on the current state in one statement, so it cannot race the queue
    claim. A finished job is refused: cancelling it used to flip a done clip to
    cancelled and take it out of the archive.
    """
    await _job_or_404(user, job_id, "manage")
    ok = await jobs_store.update_if(job_id, ("queued", "running"),
                                    status="cancelled", finished_at=time.time())
    if not ok:
        raise HTTPException(409, "that job has already finished")
    return {"ok": True}


@router.delete("/jobs/{job_id}")
async def delete_job(job_id: str, user: dict = Depends(current_user)) -> dict[str, Any]:
    """Remove one entry from the list.

    A finished clip is only hidden from the feed: the archive is these same
    rows, so deleting it would take something the user waited and paid for out
    of their archive. Anything that never produced a clip is deleted outright.
    """
    job = await _job_or_404(user, job_id, "manage")
    if job["status"] == "running":
        raise HTTPException(409, "that job is generating right now - cancel it first")
    # The store scopes these by the maker, who may not be the caller (an owner
    # removing an editor's clip).
    if job["status"] == "done" and job.get("output_key"):
        await jobs_store.dismiss_for(job["user_id"], job_id)
        return {"ok": True, "hidden": True}
    await jobs_store.delete_for(job["user_id"], job_id)
    return {"ok": True, "hidden": False}


@router.get("/sequence/resources")
async def sequence_resources(request: Request):
    return {"pods": await request.app.state.orch.sequence_resources()}


@router.post("/estimate")
async def estimate(body: NewJobs, request: Request) -> dict[str, Any]:
    cfg = request.app.state.cfg
    prompts = split_prompts(body.prompts, body.split)
    clips = max(1, len(prompts)) * max(1, min(MAX_TAKES, body.count))
    # Priced on what will actually render: the preset with the clip's overrides.
    overrides = _controls(body)
    if body.sequence:
        overrides.update(sequence.render_size(body.width, body.height))
    preset = controls.effective(cfg.generation.preset(body.preset), overrides)
    seconds = body.seconds or cfg.generation.default_seconds
    gpu = cfg.runpod.gpu_preference[0] if cfg.runpod.gpu_preference else ""
    if options := _sequence_options(body):
        target, plan, style = options
        if board := _board_rows(body):
            steps = sequence.board_steps(board)
            rendered = [s for s in steps if s["preset"]]
            # Weight each take by its actual step count. Imported footage adds no GPU time.
            equivalent = sum(s["length"] * (body.steps or cfg.generation.preset(s["preset"]).steps)
                             for s in rendered) / preset.steps
            extra = extra_download_gb(cfg, body.preset, False, body.effects) if rendered else 0
            quote = estimate_batch(gpu, 1, preset, equivalent, cfg, max_pods=1, extra_gb=extra)
            if not rendered:
                for field in ("cost_usd", "cost_per_clip_usd", "render_minutes", "startup_minutes",
                              "minutes_per_clip", "total_minutes", "pods"):
                    quote[field] = 0
            return {**quote, "clips": 1, "renders": len(rendered), "sequence_plan": plan,
                    "seconds": target, "continuity": style, "preset": body.preset,
                    "board_presets": [s["preset"] for s in steps],
                    "visible_frames": [s["visible"] * sequence.FPS for s in steps]}
        quality = sequence.take_preset(body.preset, style, 0)
        following = sequence.take_preset(body.preset, style, 1)
        opening = controls.effective(cfg.generation.preset(quality), overrides)
        rest = controls.effective(cfg.generation.preset(following), overrides)
        # estimate_batch scales linearly in seconds. Charge boot only once and
        # account for the extra steps of the reference model on later takes.
        equivalent = plan[0] + sum(plan[1:]) * rest.steps / opening.steps
        extra = extra_download_gb(cfg, following, style == "reference" and len(plan) > 1, body.effects)
        return {"clips": 1, "renders": len(plan), "sequence_plan": plan, "seconds": target,
                "continuity": style, "preset": quality,
                "visible_frames": sequence.visible_frames(plan, target, style),
                **estimate_batch(gpu, 1, opening, equivalent, cfg, max_pods=1, extra_gb=extra)}
    name = body.preset or cfg.generation.default_preset
    check_clip_preset(name, body.mode or cfg.generation.default_mode, body.ref_images)
    seconds = controls.clip_seconds(name, seconds)
    max_pods = await request.app.state.orch.max_pods()
    extra = extra_download_gb(cfg, name, body.mode == "r2v", body.effects)
    return {"clips": clips,
            **estimate_batch(gpu, clips, preset, seconds, cfg, max_pods=max_pods, extra_gb=extra)}
