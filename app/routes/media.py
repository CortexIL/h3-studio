"""Bytes in and bytes out: reference uploads, video playback.

Everything here is decided by the database row or by the caller's own key prefix,
never by the shape of a key the browser claims to own.
"""
from __future__ import annotations

import mimetypes
import subprocess
from pathlib import PurePosixPath
from urllib.parse import quote
from typing import Any

from fastapi import (APIRouter, Depends, File, HTTPException, Query, Request,
                     Response, UploadFile)
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool

from .. import batch, sequence, sequence_review
from .. import storage as storage_mod
from ..modes import NO_AUDIO_GUIDE
from ..sinks import (AUDIO_SUFFIXES, audio_track_bytes, clip_names,
                     reference_video_bytes, tail_clip_bytes)
from ..auth import current_user, is_developer
from ..store import jobs as jobs_store
from .jobs import _target_project, check_clip_preset, save_start_frame
from .projects import project_scope

router = APIRouter(prefix="/api", tags=["media"],
                   dependencies=[Depends(current_user)])

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
MAX_UPLOAD_BYTES = 32 * 1024 * 1024
MAX_BATCH_BYTES = 256 * 1024 * 1024

VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm"}
# Bigger than a reference image, because a phone clip is, and far smaller than a
# batch: only the last second is ever kept, so there is no reason to hold a whole
# film in memory to throw it away.
MAX_VIDEO_BYTES = 128 * 1024 * 1024

MAX_AUDIO_BYTES = 30 * 1024 * 1024


def owns_key(user_id: str, key: str) -> bool:
    return key.startswith(f"uploads/{user_id}/") and ".." not in key


@router.post("/upload")
async def upload(request: Request, file: UploadFile = File(...),
                 user: dict = Depends(current_user)) -> dict[str, Any]:
    suffix = PurePosixPath(file.filename or "ref.png").suffix.lower()
    if suffix not in IMAGE_SUFFIXES:
        raise HTTPException(400, f"{suffix or 'that file'} is not an image")
    data = await file.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "reference images are limited to 32 MB")
    key = storage_mod.upload_key(user["id"], suffix)
    await request.app.state.storage.put(key, data,
                                        file.content_type or "image/png")
    return {"key": key, "name": PurePosixPath(key).name}


@router.post("/upload/start-frame")
async def upload_start_frame(request: Request, file: UploadFile = File(...),
                             user: dict = Depends(current_user)) -> dict[str, Any]:
    """Use the original video, before the normal Extend route resamples its tail."""
    suffix = PurePosixPath(file.filename or "").suffix.lower()
    video = suffix in VIDEO_SUFFIXES
    if not video and suffix not in IMAGE_SUFFIXES:
        raise HTTPException(400, "Choose a picture or a video")
    limit = MAX_VIDEO_BYTES if video else MAX_UPLOAD_BYTES
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"File exceeds {limit // (1024*1024)} MB")
    return await save_start_frame(request, user["id"], data, video=video)


@router.post("/upload/scene-clip")
async def upload_scene_clip(request: Request, file: UploadFile = File(...), portrait: bool = False, fit: bool = False,
                            user: dict = Depends(current_user)) -> dict[str, Any]:
    if PurePosixPath(file.filename or "").suffix.lower() not in VIDEO_SUFFIXES:
        raise HTTPException(400, "Choose MP4, MOV, M4V or WebM")
    data = await file.read(MAX_VIDEO_BYTES + 1)
    if len(data) > MAX_VIDEO_BYTES:
        raise HTTPException(413, "Clip exceeds 128 MB")
    try:
        size: dict[str, int] = {}
        normalized, seconds = await run_in_threadpool(
            sequence.normalize_clip, data, None if fit else portrait, source_size=size if fit else None)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(400, "Choose a readable clip between 1 and 600 seconds") from exc
    tag = "fit" if fit else ("p" if portrait else "l")
    key = storage_mod.upload_key(user["id"], f".{tag}.{seconds}.scene.mp4")
    await request.app.state.storage.put(key, normalized, "video/mp4")
    return {"key": key, "seconds": seconds, **size}


@router.post("/upload/video")
async def upload_video(request: Request, file: UploadFile = File(...),
                       user: dict = Depends(current_user)) -> dict[str, Any]:
    """A video from the user's own machine, for a clip that continues it.

    Its own route rather than a wider /api/upload: that one's suffix check is the
    only thing stopping a video becoming a reference image, where it would reach
    LoadImage and fail on a rented GPU - a paid failure for a mistake catchable
    here.

    Only the tail is ever used, so only the tail is kept. What lands in the bucket
    is a fresh encode at the rate the model works at, which means nothing from the
    original file - container quirks, metadata, whatever a phone wrote into it -
    survives, the same argument the avatar route makes for pictures.
    """
    suffix = PurePosixPath(file.filename or "clip.mp4").suffix.lower()
    if suffix not in VIDEO_SUFFIXES:
        raise HTTPException(400, f"{suffix or 'that file'} is not a video")
    data = await file.read(MAX_VIDEO_BYTES + 1)
    if len(data) > MAX_VIDEO_BYTES:
        raise HTTPException(413, "videos are limited to 128 MB")

    tail = await run_in_threadpool(tail_clip_bytes, data)
    if tail is None:
        raise HTTPException(400, "that video could not be read")
    key = storage_mod.upload_key(user["id"], ".mp4")
    await request.app.state.storage.put(key, tail, "video/mp4")
    return {"key": key, "name": PurePosixPath(file.filename or key).name}


@router.post("/upload/refvideo")
async def upload_reference_video(request: Request, file: UploadFile = File(...),
                                 user: dict = Depends(current_user)) -> dict[str, Any]:
    """A whole short video as a reference: identity, style, motion, a camera move.

    Unlike /upload/video, which keeps only the tail a continuation needs, this
    keeps the clip - re-encoded at the size and rate the model reads references
    at, so nothing larger than that ever reaches the bucket or the pod.
    """
    suffix = PurePosixPath(file.filename or "ref.mp4").suffix.lower()
    if suffix not in VIDEO_SUFFIXES:
        raise HTTPException(400, f"{suffix or 'that file'} is not a video")
    data = await file.read(MAX_VIDEO_BYTES + 1)
    if len(data) > MAX_VIDEO_BYTES:
        raise HTTPException(413, "videos are limited to 128 MB")
    clip = await run_in_threadpool(reference_video_bytes, data)
    if clip is None:
        raise HTTPException(400, "that video could not be read")
    key = storage_mod.upload_key(user["id"], ".mp4")
    await request.app.state.storage.put(key, clip, "video/mp4")
    return {"key": key, "name": PurePosixPath(file.filename or key).name}


@router.post("/upload/audio")
async def upload_audio(request: Request, file: UploadFile = File(...),
                       user: dict = Depends(current_user)) -> dict[str, Any]:
    """A voice or audio track for the clip to follow.

    Re-encoded to one format at the clip's own length, for the same reasons the
    video route re-encodes: the pod meets a known file, and nothing from the
    original survives into the bucket.
    """
    suffix = PurePosixPath(file.filename or "track.wav").suffix.lower()
    if suffix not in AUDIO_SUFFIXES:
        raise HTTPException(400, f"{suffix or 'that file'} is not an audio file")
    data = await file.read(MAX_AUDIO_BYTES + 1)
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(413, "audio files are limited to 30 MB")
    track = await run_in_threadpool(audio_track_bytes, data)
    if track is None:
        raise HTTPException(400, "that audio could not be read")
    key = storage_mod.upload_key(user["id"], ".wav")
    await request.app.state.storage.put(key, track, "audio/wav")
    return {"key": key, "name": PurePosixPath(file.filename or key).name}


@router.get("/image/{key:path}")
async def get_image(key: str, request: Request,
                    user: dict = Depends(current_user)):
    """Serve one of this user's own uploads, or a picture a teammate attached.

    The prefix check authorizes your own: an upload is not attached to a job row
    until it is used, so there is nothing else to check it against. Someone
    else's is shown only once a clip in a project you belong to references it.
    """
    if ".." in key or not (owns_key(user["id"], key)
                           or await jobs_store.key_visible_to(user["id"], key)):
        raise HTTPException(404, "no such image")
    try:
        data = await request.app.state.storage.get(key)
    except storage_mod.ObjectMissing:
        raise HTTPException(404, "no such image")
    # Upload keys are random and never overwritten, so the browser may keep them
    # for good - the feed re-renders reference thumbnails on every change.
    return Response(data,
                    media_type=mimetypes.guess_type(key)[0] or "application/octet-stream",
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


@router.get("/jobs/{job_id}/takes/{number}/preview")
async def preview_take(job_id: str, number: int, request: Request, original: bool = False,
                       user: dict = Depends(current_user)):
    job = await jobs_store.get_for(user["id"], job_id)
    if not job or job["status"] == "done" or not 1 <= number <= (job.get("sequence_done") or 0):
        raise HTTPException(404, "No saved take")
    i = number - 1
    key = (sequence.part_key(job, i) if original and str(i) in job["sequence_fixes"]
           else sequence.input_key(job, i))
    try:
        data = await request.app.state.storage.get(key)
        data = await run_in_threadpool(sequence_review.preview, data, job, i)
    except storage_mod.ObjectMissing:
        raise HTTPException(404, "Take unavailable. Check the finished video.")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(422, "Preview unavailable") from exc
    return Response(data, media_type="video/mp4", headers={"Cache-Control": "private, no-store"})


@router.get("/video/{job_id}")
async def video(job_id: str, request: Request,
                download: bool = Query(default=False),
                user: dict = Depends(current_user)):
    job = await jobs_store.get_for(user["id"], job_id)
    if job is None or not job.get("output_key"):
        raise HTTPException(404, "no output for that job")
    store = request.app.state.storage
    byte_range = request.headers.get("range")
    try:
        chunks, size, content_range = await store.stream(job["output_key"],
                                                         byte_range)
    except storage_mod.ObjectMissing:
        raise HTTPException(404, "that clip is no longer stored")
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(size)}
    if download:
        # An ASCII fallback for old clients, and the clip's own name (Hebrew
        # included) for everything that reads filename*.
        pretty = quote(clip_names([job])[0])
        headers["Content-Disposition"] = (
            f'attachment; filename="h3-{job_id}.mp4"; filename*=UTF-8\'\'{pretty}')
    status_code = 200
    if content_range:
        headers["Content-Range"] = content_range
        status_code = 206
    return StreamingResponse(chunks, status_code=status_code,
                             media_type="video/mp4", headers=headers)


def _batch_preset(archive: str, named: str, cfg: Any, developer: bool = False) -> str:
    """The preset a batch job asked for, or this install's default if it asked
    for none.

    A job that names a preset the install does not have is refused, not quietly
    rendered at whatever the default happens to be. Naming one is a decision
    about cost: `turbo` is four steps and `final` is thirty, so falling through
    between them silently is a 7.5x bill the batch never asked for, discovered
    when the first clip has already been paid for.

    This is not a new rule, it is the batch route catching up. The composer has
    refused an unknown preset all along (`jobs.py`, twice), and only this path
    swapped one - so a name typed into the form was checked and the same name in
    a zip was not. A batch that names nothing is a different thing entirely and
    still takes the default.
    """
    if not named:
        return cfg.generation.default_preset
    if cfg.generation.allows(named, developer):
        return named
    offered = ", ".join(sorted(k for k, p in cfg.generation.presets.items()
                               if not getattr(p, "hidden", False) and not getattr(p, "lab", False)))
    raise HTTPException(400, f"{archive}: no preset called {named!r} on this install - "
                             f"it has {offered}")


def _batch_audio(archive: str, job: dict[str, Any], mode: str,
                 audios: dict[str, str]) -> str | None:
    """The stored track a batch job named, or None if it named none.

    A missing reference image is reported and the batch still runs - losing
    thirty clips over one filename is the worse outcome. A missing *track* is
    not the same thing: the audio is what the clip has to follow, so a job that
    queues without it renders the wrong mouth and costs the same rented minutes
    as a right one. That one is refused, before anything is queued.
    """
    want = job["audio_name"]
    if not want:
        return None
    key = audios.get(want)
    if key is None:
        raise HTTPException(400, f"{archive}: a job names {want} as its audio, "
                                 f"but the archive does not carry it")
    if reason := NO_AUDIO_GUIDE.get(mode):
        raise HTTPException(400, f"{archive}: {reason}")
    return key


@router.post("/inbox/upload")
async def upload_batch(request: Request, file: UploadFile = File(...),
                       scope: dict | None = Depends(project_scope),
                       user: dict = Depends(current_user)) -> dict[str, Any]:
    """Drop an image, a zip or a batch file onto the page.

    Queuing is what dropping a batch in is meant to do; the pod policy still
    governs whether a GPU actually starts, and the budget ceiling remains the
    backstop either way.
    """
    project_id = await _target_project(user, scope)
    name = PurePosixPath((file.filename or "dropped").replace("\\", "/")).name
    suffix = PurePosixPath(name).suffix.lower()
    accepted = batch.ARCHIVE_SUFFIXES | batch.BATCH_SUFFIXES | batch.IMAGE_SUFFIXES
    if suffix not in accepted:
        raise HTTPException(400, f"{name}: H3 Studio takes images, .zip archives, "
                                 f"or .txt/.json batch files")
    data = await file.read()
    if len(data) > MAX_BATCH_BYTES:
        raise HTTPException(413, "uploads are limited to 256 MB")
    store = request.app.state.storage
    cfg = request.app.state.cfg

    if suffix in batch.IMAGE_SUFFIXES:
        key = storage_mod.upload_key(user["id"], suffix)
        await store.put(key, data, file.content_type or "image/png")
        return {"queued": 0, "images": {name: key}, "audios": {},
                "missing_images": []}

    try:
        if suffix in batch.ARCHIVE_SUFFIXES:
            parsed, images, audios = await batch.unpack_zip(data, user["id"], store)
        else:
            parsed = batch.parse(data.decode("utf-8-sig", "replace"), suffix)
            images, audios = {}, {}
    except ValueError as e:
        raise HTTPException(400, f"{name}: {e}")

    missing: list[str] = []
    plans: list[tuple[dict[str, Any], list[str], str, str, str | None]] = []
    for job in parsed:
        refs = []
        for ref_name in job["ref_names"]:
            if key := images.get(ref_name):
                refs.append(key)
            else:
                missing.append(ref_name)
        preset = _batch_preset(name, job["preset"], cfg, is_developer(user))
        mode = batch.without_picture(job["mode"] or cfg.generation.default_mode, refs)
        check_clip_preset(preset, mode, refs)
        plans.append((job, refs, preset, mode, _batch_audio(name, job, mode, audios)))

    # Resolved in full before anything is queued: a batch that names a track it
    # does not carry is refused whole rather than half of it rendering.
    queued = 0
    for job, refs, preset, mode, audio_key in plans:
        for _ in range(job["takes"]):
            await jobs_store.add(user["id"], job["prompt"], seconds=job["seconds"],
                                 ref_images=refs, mode=mode, preset=preset,
                                 width=job["width"], height=job["height"],
                                 audio_key=audio_key,
                                 keep_audio=True if audio_key else None,
                                 label=job["label"], project_id=project_id)
            queued += 1
    return {"queued": queued, "images": images, "audios": audios,
            "missing_images": sorted(set(missing))}


@router.get("/poster/{job_id}")
async def poster(job_id: str, request: Request,
                 user: dict = Depends(current_user)):
    """One still frame of a finished clip, scoped exactly like the video."""
    job = await jobs_store.get_for(user["id"], job_id)
    if job is None or not job.get("poster_key"):
        raise HTTPException(404, "no poster for that clip")
    try:
        data = await request.app.state.storage.get(job["poster_key"])
    except storage_mod.ObjectMissing:
        raise HTTPException(404, "no poster for that clip")
    return Response(data, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=86400"})
