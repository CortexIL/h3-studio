"""A single queue row, a chain of short H3 takes and a single archive entry."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import secrets
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .sinks import GUIDE_FPS as FPS, OVERLAP_FRAMES as OVERLAP
from . import controls

log = logging.getLogger("h3studio.sequence")

# The model rounds *up* to 17k+5. Use only the requested frames from every
# take, including for its tail, so the next anchor matches the actual cut.
PLANS = {60: (10, 10, 10, 10, 10, 10, 6), 9: (5, 5)}
LENGTHS = {"minute": 60, "preview": 9}
RATE = 48000
SAMPLES = RATE // FPS
QUALITIES = ("turbo", "balanced", "sharp", "final")


def render_size(width: int | None, height: int | None) -> dict:
    """Keep delivery dimensions on the job. H3 needs a 32-pixel sampling grid."""
    if width is None and height is None:
        return {}
    if not width or not height or min(width, height) < controls.SIZE[0] or width % 2 or height % 2:
        raise ValueError("Choose two even dimensions of at least 256 pixels")
    w, h = ((n + 31) // 32 * 32 for n in (width, height))
    controls.validate(None, None, None, w, h)
    return {"width": w, "height": h}


def output_filter(job: dict, index: int, *, anchor: bool = False) -> str:
    """Conform imported media without stretching, and trim only model grid padding."""
    w, h = job.get("width"), job.get("height")
    if not w or not h:
        return ""
    grid = render_size(w, h)
    inserted = job.get("sequence_board") and board_steps(job["sequence_board"])[index]["preset"] is None
    if inserted:
        fit = (f",scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
               f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1")
        if anchor:
            fit += f",pad={grid['width']}:{grid['height']}:(ow-iw)/2:(oh-ih)/2"
        return fit
    if not anchor and (w, h) != (grid["width"], grid["height"]):
        return f",crop={w}:{h}"
    return ""


def source_dimensions(png: bytes) -> dict:
    # PNG IHDR contains display dimensions after EXIF / video rotation.
    return {"width": int.from_bytes(png[16:20], "big"), "height": int.from_bytes(png[20:24], "big")}


def take_preset(preset: str | None, style: str | None, index: int) -> str:
    """Use the same adapter/step choice for dispatch and cost estimation."""
    if preset in ("turbo", "balanced", "final"):
        return preset
    return "balanced" if index and style == "reference" else "sharp"


def overlap(style: str | None) -> int:
    # A native first_frame consumes no video pre-roll.
    return 0 if style == "frame" else OVERLAP


def make_plan(seconds: int, segment_seconds: int = 10,
              lengths: list[int] | None = None, *, style: str = "extend") -> tuple[int, ...]:
    """Render whole takes. The final trim is measured in frames, never rounded seconds."""
    if not 1 <= seconds <= 600:
        raise ValueError("Choose a final duration of 1 to 600 seconds")
    lengths = lengths or []
    if not 8 <= segment_seconds <= 15 or any(not 8 <= n <= 15 for n in lengths):
        raise ValueError("Each take must be between 8 and 15 seconds")
    plan = []
    frames = 0
    while frames < seconds * FPS:
        i = len(plan)
        duration = lengths[i] if i < len(lengths) else segment_seconds
        plan.append(duration)
        frames += duration * FPS - (overlap(style) if i else 0)
    if len(lengths) > len(plan):
        raise ValueError("Extra segments after the requested video end")
    return tuple(plan)


def visible_frames(plan, seconds: int, style: str | None = None) -> list[int]:
    counts = [length * FPS - (overlap(style) if i else 0) for i, length in enumerate(plan)]
    counts[-1] -= sum(counts) - seconds * FPS
    if not 0 < counts[-1] <= plan[-1]*FPS - (overlap(style) if len(plan) > 1 else 0):
        raise ValueError("Inconsistent take lengths")
    # Avoid a near-invisible final shot when the target misses a boundary
    # by just a few frames. Shift the penultimate cut and guide together.
    if len(plan) > 1 and counts[-1] < 3 * FPS:
        counts[-2] -= 3 * FPS - counts[-1]
        counts[-1] = 3 * FPS
    return counts


def board_steps(board: list[dict]) -> list[dict]:
    """Lock cuts at scene boundaries. Clip steps use existing footage, never a GPU."""
    steps = []
    for scene, row in enumerate(board):
        seconds = row["seconds"]
        is_clip = row["kind"] == "clip"
        take = seconds if is_clip else row["take"]
        count = (seconds + take - 1) // take
        # Spread short tails across the scene instead of ending on a 1-frame beat.
        for i in range(count):
            visible = seconds // count + int(i < seconds % count)
            steps.append(dict(scene=scene, number=i+1, count=count, visible=visible,
                              length=visible if is_clip else max(8, visible),
                              preset=None if is_clip else row["preset"],
                              source=row.get("source") if i == 0 else None))
    return steps


def next_render(board: list[dict] | None, index: int) -> int:
    if board:
        steps = board_steps(board)
        while index < len(steps) and steps[index]["preset"] is None:
            index += 1
    return index


def job_counts(job: dict) -> list[int]:
    if job.get("sequence_board"):
        return [step["visible"] * FPS for step in board_steps(job["sequence_board"])]
    return visible_frames(job["sequence_plan"], job["seconds"], job.get("sequence_style"))


def input_key(job: dict, index: int) -> str:
    token = (job.get("sequence_fixes") or {}).get(str(index))
    if token:
        return repair_key(job, token)
    if job.get("sequence_board"):
        step = board_steps(job["sequence_board"])[index]
        if step["preset"] is None:
            return step["source"]
    return part_key(job, index)


def part_key(job: dict, index: int) -> str:
    return f"sequences/{job['user_id']}/{job['id']}/{index}.mp4"


def repair_key(job: dict, token: str) -> str:
    return f"sequences/{job['user_id']}/{job['id']}/repair-{token}.mp4"


def repair_running(job: dict) -> bool:
    return (job.get("sequence_repair") or {}).get("state") == "running"


def part_offset(job: dict, index: int) -> int:
    return overlap(job.get("sequence_style")) if index else 0


def repairable(job: dict, index: int) -> bool:
    done = job.get("sequence_done") or 0
    # Never change the predecessor of the current take or a user's inserted clip.
    return (job.get("status") in ("queued", "running")
            and 0 < index < done - 1 and done < len(job["sequence_plan"])
            and not (job.get("sequence_board") and
                     board_steps(job["sequence_board"])[index]["preset"] is None))


def repair_settings(job: dict, index: int) -> tuple[int, str]:
    duration = max(4, (job_counts(job)[index] + FPS - 1) // FPS)
    preset = (board_steps(job["sequence_board"])[index]["preset"]
              if job.get("sequence_board") else job.get("preset"))
    return duration, preset if preset in QUALITIES else "sharp"


def direction(job: dict) -> str:
    """Keep the user's story verbatim. Explicit transitions can mark timed beats."""
    i = job["sequence_done"]
    plan = job["sequence_plan"]
    story = job["prompt"].strip()
    if board := job.get("sequence_board"):
        step = board_steps(board)[i]
        action = job["sequence_scenes"][step["scene"]]
        anchor = ("Start with the supplied image and follow its framing."
                  if step["source"] else "Continue the motion of the preceding shot."
                  if i else "Establish the setting.")
        return (f"Scene {step['scene']+1}, take {step['number']} of {step['count']}. "
                f"{anchor} Show {step['visible']}s of new action without replaying earlier beats. "
                f"No captions or titles. {action}\nVisual continuity: {story}")
    beats = [s.strip() for s in re.split(
        r"(?:\s*->\s*|\s*→\s*|\s*\n+\s*|[,.;]\s+(?:then|finally|after that|ואז|לבסוף)\s+)",
        story, flags=re.I) if s.strip()]
    stage = ("Establish the characters clearly in the first moments and start the action."
             if not i else "Continue the exact motion and camera direction across the opening frames. "
             "Use <Picture 1> for the same characters, faces, hair, clothing, proportions and style. "
             "Do not restart the scene or replay earlier events.")
    if (i and job.get("sequence_style") == "frame") or (not i and job.get("ref_images")):
        stage = ("Begin from the supplied first frame. Preserve the subjects, proportions, "
                 "framing and lighting. Move forward naturally without a reset.")
    if i == len(plan) - 1:
        stage += " Resolve the action and settle into a natural ending."
    elif i:
        stage += " Advance the action naturally without concluding it yet."
    scenes = job.get("sequence_scenes")
    if scenes:
        scene = i * len(scenes) // len(plan)
        first = (scene * len(plan) + len(scenes) - 1) // len(scenes)
        end = ((scene + 1) * len(plan) + len(scenes) - 1) // len(scenes)
        stage += (f" Scene {scene+1}, take {i-first+1} of {end-first}. "
                  f"Play only this stage of the action: {scenes[scene]}")
        if i > first:
            stage += " Progress within this action without repeating its beginning."
    elif len(beats) > 1:
        a = i * len(beats) // len(plan)
        b = max(a + 1, (i + 1) * len(beats) // len(plan))
        stage += " Current action only: " + " ".join(beats[a:b])
    counts = visible_frames(plan, job["seconds"], job.get("sequence_style"))
    start = sum(counts[:i])
    if i and job.get("sequence_style") == "extend":
        stage = stage.replace("Use <Picture 1> for", "Preserve")
    if i and job.get("sequence_style") != "frame":
        stage += (" Continue the same score, tempo, instrumentation, voice timbre and ambience "
                  "from the opening audio. No restart or fade at this transition.")
    stage += f" Show {counts[i]/FPS:.2f}s of new action."
    return (f"One continuous shot, part {i+1} of {len(plan)}, starting at {start/FPS:.1f}s "
            f"of {job['seconds']}s. {stage} Maintain the same subjects, setting, lighting, "
            f"voices and ambient sound. No cuts, titles, captions or time displays.\n"
            f"Full scene for context: {story}")


def _run(*args: str, timeout: int = 120) -> bytes:
    p = subprocess.run(args, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    if p.returncode:
        raise ValueError(f"{args[0]} failed: {p.stderr.decode('utf8', 'replace')[-180:]}")
    return p.stdout


def _probe(path: Path) -> tuple[int, int, int, bool]:
    streams = json.loads(_run("ffprobe", "-v", "error", "-count_packets", "-show_entries",
                              "stream=codec_type,width,height,r_frame_rate,nb_read_packets",
                              "-of", "json", str(path)))["streams"]
    v = next((s for s in streams if s["codec_type"] == "video"), None)
    if v is None or v["r_frame_rate"] != f"{FPS}/1":
        raise ValueError("Expected H3 video at 24 fps")
    return (int(v["nb_read_packets"]), v["width"], v["height"],
            any(s["codec_type"] == "audio" for s in streams))


def check_take(data: bytes, seconds: int, width: int | None = None, height: int | None = None) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "part.mp4"
        path.write_bytes(data)
        frames, w, h, _ = _probe(path)
        if frames < seconds * FPS:
            raise ValueError("H3 returned a truncated take")
        grid = render_size(width, height)
        if grid and (w, h) != (grid["width"], grid["height"]):
            raise ValueError("H3 returned a take with unexpected dimensions")


def _identity(data: bytes) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "opening.mp4"
        path.write_bytes(data)
        # A stable full-resolution frame, never replaced with a later generation.
        return _run("ffmpeg", "-v", "error", "-ss", "1.5", "-i", str(path),
                    "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-")


def opening_png(data: bytes, *, video: bool) -> bytes:
    """Normalize a still or decode the last displayed frame before any fps conversion."""
    from PIL import Image, ImageOps
    if not video:
        try:
            img = Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP", "GIF", "TIFF", "BMP"])
        except Image.DecompressionBombError as exc:
            raise ValueError("Opening image too large") from exc
        with img:
            if img.width * img.height > 40_000_000:
                raise ValueError("Opening image too large")
            png = io.BytesIO()
            ImageOps.exif_transpose(img).convert("RGB").save(png, "PNG")
            return png.getvalue()

    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "source"
        src.write_bytes(data)
        # Count decoded frames, not packets. This also works for VFR, B-frames,
        # a one-frame clip, and an audio track that continues past the picture.
        args = ["-v", "error", "-protocol_whitelist", "file,pipe",
                "-format_whitelist", "mov,matroska,webm"]
        raw = _run("ffprobe", *args, "-select_streams", "V:0", "-count_frames",
                   "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0",
                   str(src), timeout=300)
        return _frame(src, int(raw.strip()), args)


def normalize_clip(data: bytes, portrait: bool | None, *, source_size: dict | None = None) -> tuple[bytes, int]:
    """Conform an inserted scene once, before any paid work. Never stretch its aspect."""
    w, h = (768, 1344) if portrait else (1344, 768)
    # New clients keep a reusable insert. The first clip never binds the
    # remaining uploads to its shape, and the user can change the output later.
    vf = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2" if portrait is not None else
          "scale='min(iw,2048)':'min(ih,2048)':force_original_aspect_ratio=decrease:force_divisible_by=2")
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / "input", Path(tmp) / "scene.mp4"
        src.write_bytes(data)
        options = ["-v", "error", "-protocol_whitelist", "file,pipe",
                   "-format_whitelist", "mov,matroska,webm", "-threads", "2"]
        if source_size is not None:
            # Measure the original displayed frame before scaling for storage.
            source_size.update(source_dimensions(_frame(src, 1, options)))
        _run("ffmpeg", *options, "-i", str(src),
             "-map", "0:V:0", "-map", "0:a:0?", "-map_metadata", "-1", "-map_chapters", "-1",
             "-vf", f"fps={FPS},{vf},setsar=1",
             "-t", "601", "-c:v", "libx264", "-threads", "3", "-preset", "veryfast",
             "-crf", "17", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ar", str(RATE),
             "-ac", "2", "-fs", "268435456", str(dst), timeout=600)
        frames, _, _, _ = _probe(dst)
        if not FPS <= frames <= 600 * FPS or dst.stat().st_size >= 256 * 1024 * 1024:
            raise ValueError("Scene duration or size out of range")
        return dst.read_bytes(), frames // FPS


def _frame(src: Path, end: int, options: list[str] | None = None, vf: str = "") -> bytes:
    """Read the last frame of [0, end). Never include unused H3 grid padding."""
    if end < 1:
        raise ValueError("No retained frame")
    image = _run("ffmpeg", *(options or ["-v", "error"]), "-i", str(src),
                 "-map", "0:V:0", "-vf", f"trim=start_frame={end-1}:end_frame={end}{vf}",
                 "-frames:v", "1", "-c:v", "png", "-f", "image2pipe", "-", timeout=300)
    if not image.startswith(b"\x89PNG"):
        raise ValueError("Could not extract the previous frame")
    return image


def retained_frame(data: bytes, end: int, vf: str = "") -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "take.mp4"
        src.write_bytes(data)
        return _frame(src, end, vf=vf)


def _anchor(data: bytes, end: int, *, still: bool = False) -> tuple[bytes, bytes | None]:
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / "take.mp4", Path(tmp) / "anchor.mp4"
        src.write_bytes(data)
        start = end - OVERLAP
        sound = _probe(src)[3]
        audio = [] if sound else ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        _run("ffmpeg", "-v", "error", "-i", str(src), *audio, "-vf",
             f"trim=start_frame={start}:end_frame={start+OVERLAP},setpts=PTS-STARTPTS",
             "-af", f"aresample={RATE},apad,atrim=start_sample={start*SAMPLES}:"
             f"end_sample={(start+OVERLAP)*SAMPLES},asetpts=PTS-STARTPTS",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "192k", str(dst))
        n, _, _, has_audio = _probe(dst)
        if n != OVERLAP or not has_audio:
            raise ValueError("Continuation needs 22 frames with audio")
        image = None
        if still:
            # Decode the retained source frame directly to PNG, before the
            # guide is recompressed and without seeking to rounded seconds.
            image = _frame(src, end)
        return dst.read_bytes(), image


async def prepare(job: dict, store: Any, backend: Any) -> dict:
    """Only this short-lived copy reaches ComfyUI. No private keys in the feed."""
    i = job["sequence_done"]
    plan = job["sequence_plan"]
    part = {**job, "seconds": plan[i], "prompt": direction(job),
            "seed": (int(job["seed"]) + i) % (2**63)}
    style = job.get("sequence_style")
    part["preset"] = take_preset(job.get("preset"), style, i)
    part.update(render_size(job.get("width"), job.get("height")))
    prefix = f"h3-{job['id']}-{i}-{secrets.token_hex(4)}"
    if board := job.get("sequence_board"):
        step = board_steps(board)[i]
        if step["preset"] is None:
            raise ValueError("An existing clip cannot be rendered")
        part["preset"] = step["preset"]
        part.pop("sequence_board", None)
        if step["source"]:
            png = await backend.upload_image(await store.get(step["source"]), prefix + ".png")
            part.update(mode="i2v", ref_images=[png], keyframes=[])
            return part
    if not i and job.get("ref_images"):
        opening = await store.get(job["ref_images"][0])
        png = await backend.upload_image(opening, prefix + ".png")
        part.update(mode="i2v", ref_images=[png])
    elif i:
        last = await store.get(input_key(job, i-1))
        end = job_counts(job)[i-1] + (overlap(style) if i > 1 else 0)
        if style == "frame":
            picture = await asyncio.to_thread(retained_frame, last, end, output_filter(job, i-1, anchor=True))
            png = await backend.upload_image(picture, prefix + ".png")
            part.update(mode="i2v", ref_images=[png], keyframes=[])
            return part
        extend = style == "extend"
        guide, picture = await asyncio.to_thread(_anchor, last, end, still=extend)
        if not extend:
            first = last if i == 1 else await store.get(part_key(job, 0))
            picture = await asyncio.to_thread(_identity, first)
        if not picture:
            raise ValueError("The opening reference is empty")
        png = await backend.upload_image(picture, prefix + ".png")
        video = await backend.upload_image(guide, prefix + ".mp4")
        if extend:
            # Frames 0..21 carry previous motion and sound. Anchor the first
            # frame actually kept (22) to the exact last image of the prior take.
            part.update(mode="extend", ref_images=[video],
                        keyframes=[{"at": OVERLAP / FPS, "name": png}])
        else:
            part.update(mode="r2v", ref_images=[png], continuation=video)
    return part


def _batch(files, counts, offset, audio, dst, size, style=None, job=None):
    """Bound concurrent decoders and filter graph size even at 85 takes."""
    args = ["ffmpeg", "-v", "error", "-filter_complex_threads", "2"]
    stages, links = [], []
    for i, (path, n) in enumerate(zip(files, counts, strict=True)):
        frames, w, h, sound = _probe(path)
        fit = output_filter(job, i + offset) if job else ""
        actual = (job["width"], job["height"]) if fit else (w, h)
        if job and job.get("width") and not fit.startswith(",scale="):
            grid = render_size(job["width"], job["height"])
            if (w, h) != (grid["width"], grid["height"]):
                raise ValueError("H3 returned an unexpected canvas")
        if size and size != actual:
            raise ValueError("H3 changed resolution between takes")
        size = actual
        args += ["-threads", "2", "-i", str(path)]
        start = overlap(style) if i + offset else 0
        if frames < start + n or n <= 0:
            raise ValueError("Incomplete H3 take")
        stages.append(f"[{i}:v]trim=start_frame={start}:end_frame={start+n},"
                      f"setpts=N/({FPS}*TB){fit},setsar=1[v{i}]")
        links.append(f"[v{i}]")
        if audio:
            src = (f"[{i}:a]aresample={RATE},aformat=channel_layouts=stereo,apad"
                   if sound else f"anullsrc=r={RATE}:cl=stereo")
            stages.append(f"{src},atrim=start_sample={start*SAMPLES}:end_sample={(start+n)*SAMPLES},"
                          f"asetpts=N/SR/TB,afade=t=in:ns=144,afade=t=out:ss={n*SAMPLES-144}:ns=144[a{i}]")
            links.append(f"[a{i}]")
    stages.append("".join(links) + f"concat=n={len(files)}:v=1:a={int(audio)}[v]" +
                  ("[a]" if audio else ""))
    args += ["-filter_complex", ";".join(stages), "-map", "[v]"]
    if audio:
        args += ["-map", "[a]", "-c:a", "pcm_s16le"]
    _run(*args, "-c:v", "libx264", "-threads", "4", "-preset", "veryfast", "-crf", "17",
         "-pix_fmt", "yuv420p", "-video_track_timescale", "24000", "-r", str(FPS), str(dst), timeout=600)
    return size


def _join(files: list[Path], seconds: int, audio: bool, plan, style=None, counts=None, job=None) -> bytes:
    """Encode groups once, concatenate without video re-encoding or AAC priming at seams."""
    counts = counts if counts is not None else visible_frames(plan, seconds, style)
    if len(files) != len(counts):
        raise ValueError("Missing sequence input")
    folder = files[0].parent
    size, entries = None, []
    for start in range(0, len(files), 5):
        group = folder / f"group-{start}.mov"
        spans = counts[start:start+5]
        size = _batch(files[start:start+5], spans, start, audio, group, size, style, job)
        entries.extend([f"file '{group.name}'", f"duration {sum(spans)/FPS:.9f}"])
    listing = folder / "groups.txt"
    listing.write_text("\n".join(entries) + "\n", encoding="ascii")
    dst = folder / "complete.mp4"
    sound_args = (["-map", "0:a:0", "-af", "asetpts=N/SR/TB", "-c:a", "aac", "-b:a", "192k"]
                  if audio else ["-an"])
    _run("ffmpeg", "-v", "error", "-f", "concat", "-safe", "1", "-i", str(listing),
         "-map", "0:v:0", "-c:v", "copy", *sound_args, "-movflags", "+faststart",
         str(dst), timeout=600)
    frames, _, _, sound = _probe(dst)
    if frames != seconds * FPS or sound != audio:
        raise ValueError("Output length or soundtrack failed verification")
    return dst.read_bytes()


async def assemble(job: dict, store: Any) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for i in range(len(job["sequence_plan"])):
            path = Path(tmp) / f"{i}.mp4"
            await asyncio.to_thread(path.write_bytes, await store.get(input_key(job, i)))
            paths.append(path)
        return await asyncio.to_thread(_join, paths, job["seconds"],
                                       job["keep_audio"] is not False, job["sequence_plan"],
                                       job.get("sequence_style"), job_counts(job), job)


async def cleanup(job: dict, store: Any) -> None:
    for token in (job.get("sequence_fixes") or {}).values():
        try:
            await store.delete(repair_key(job, token))
        except Exception:
            log.warning("Could not remove repair for %s", job["id"], exc_info=True)
    for i in range(job.get("sequence_done") or 0):
        try:
            await store.delete(part_key(job, i))
        except Exception:
            log.warning("Could not remove sequence part %d of %s", i, job["id"], exc_info=True)
