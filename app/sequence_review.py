"""Private take previews and constrained replacements. Never mutate a checkpoint."""
from __future__ import annotations

import asyncio
import secrets
import tempfile
from pathlib import Path

from . import sequence as seq
from .sequence import FPS, RATE, SAMPLES, _probe, _run
from .workflows import frame_count


def preview(data: bytes, job: dict, index: int) -> bytes:
    """Strip motion pre-roll and the model's surplus frames before serving the take."""
    start = seq.part_offset(job, index)
    count = seq.job_counts(job)[index]
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / "take.mp4", Path(tmp) / "preview.mp4"
        src.write_bytes(data)
        frames, _, _, audio = _probe(src)
        if frames < start + count:
            raise ValueError("Incomplete take")
        sound = (["-map", "0:a:0", "-af",
                  f"aresample={RATE},apad,atrim=start_sample={start*SAMPLES}:"
                  f"end_sample={(start+count)*SAMPLES},asetpts=N/SR/TB", "-c:a", "aac"]
                 if audio and job.get("keep_audio") is not False else ["-an"])
        _run("ffmpeg", "-v", "error", "-threads", "2", "-i", str(src), "-map", "0:v:0",
             "-vf", f"trim=start_frame={start}:end_frame={start+count},setpts=N/({FPS}*TB){seq.output_filter(job, index)},"
                    "scale=640:640:force_original_aspect_ratio=decrease:force_divisible_by=2",
             "-c:v", "libx264", "-preset", "veryfast", "-threads", "2", "-crf", "21",
             *sound, "-movflags", "+faststart", str(dst), timeout=300)
        return dst.read_bytes()


def _guide(data: bytes, start: int, count: int, target: int) -> bytes | None:
    """Retiming is for model guidance only. The finished track is never stretched."""
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "sound.mp4"
        src.write_bytes(data)
        if not _probe(src)[3]:
            return None
        # Even the shortest supported visible take can be mapped to the H3 grid.
        speed = (count / target) ** (1/3)
        return _run("ffmpeg", "-v", "error", "-i", str(src), "-map", "0:a:0", "-af",
                    f"aresample={RATE},apad,atrim=start_sample={start*SAMPLES}:"
                    f"end_sample={(start+count)*SAMPLES},asetpts=N/SR/TB,"
                    f"atempo={speed},atempo={speed},atempo={speed},apad,atrim=end_sample={target*SAMPLES}",
                    "-ac", "2", "-c:a", "pcm_s16le", "-f", "wav", "-")


async def _boundaries(job: dict, store, i: int):
    counts = seq.job_counts(job)
    left = await store.get(seq.input_key(job, i-1))
    first = await asyncio.to_thread(seq.retained_frame, left, seq.part_offset(job, i-1) + counts[i-1],
                                    seq.output_filter(job, i-1, anchor=True))
    right = await store.get(seq.input_key(job, i+1))
    last = await asyncio.to_thread(seq.retained_frame, right, seq.part_offset(job, i+1) + 1,
                                   seq.output_filter(job, i+1, anchor=True))
    return first, last


async def prepare_repair(job: dict, store, backend) -> dict:
    repair = job["sequence_repair"]
    i = repair["index"]
    seconds, preset = seq.repair_settings(job, i)
    first, last = await _boundaries(job, store, i)
    prefix = "h3-fix-" + secrets.token_hex(10)
    refs = [await backend.upload_image(first, prefix+"-start.png"),
            await backend.upload_image(last, prefix+"-end.png")]
    track = None
    if job.get("keep_audio") is not False:
        wav = await asyncio.to_thread(_guide, await store.get(seq.part_key(job, i)),
                                      seq.part_offset(job, i), seq.job_counts(job)[i], frame_count(seconds))
        if wav:
            track = await backend.upload_image(wav, prefix+".wav")
    # The transient graph sees only the two boundary images and the local
    # audio guide. The checkpoint cursor belongs to the main story.
    part = {**job, "seconds": seconds, "mode": "flf2v", "preset": preset,
            "ref_images": refs, "keyframes": [], "audio_name": track, "audio_key": track,
            "seed": secrets.randbits(31), "sequence_style": "repair_audio" if track else "repair",
            "prompt": f"{job['prompt']}\nBetween the supplied frames: {repair['prompt']}"}
    part.pop("sequence_board", None)
    part.update(seq.render_size(job.get("width"), job.get("height")))
    return part


def _fit(original: bytes, generated: bytes, first: bytes, last: bytes,
         start: int, count: int, seconds: int) -> bytes:
    """Conform only the new picture and stream-copy the original audio.

    Retain any hidden prefix so the exact same trim rules apply after a retry.
    H3 can round up the generated frame count or approximate a reference, so
    explicitly place both anchors at the first and last retained frame.
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        old, new, a, b, dst = (root / n for n in ("old.mp4","new.mp4","a.png","b.png","fixed.mp4"))
        for path, data in ((old,original), (new,generated), (a,first), (b,last)):
            path.write_bytes(data)
        frames, w, h, audio = _probe(old)
        rendered, nw, nh, _ = _probe(new)
        if frames < start+count or rendered < seconds*FPS or (w,h) != (nw,nh) or count < 3:
            raise ValueError("Inconsistent repair input")
        filters, pieces = [], []
        if start:
            filters.append(f"[0:v]trim=end_frame={start},setpts=PTS-STARTPTS,setsar=1[prefix]")
            pieces.append("[prefix]")
        for j, name in [(2,"first"), (3,"last")]:
            filters.append(f"[{j}:v]format=yuv420p,setsar=1,setpts=PTS-STARTPTS[{name}]")
        filters.append(f"[1:v]settb=1/24000,setpts=N*1000*{count-1}/{rendered-1},"
                       f"fps={FPS},tpad=stop=2:stop_mode=clone,trim=start_frame=1:end_frame={count-1},"
                       "setpts=PTS-STARTPTS,setsar=1,format=yuv420p[mid]")
        pieces.extend(["[first]", "[mid]", "[last]"])
        filters.append("".join(pieces) + f"concat=n={len(pieces)}:v=1:a=0,setpts=N/({FPS}*TB)[v]")
        _run("ffmpeg", "-v", "error", "-filter_complex_threads", "2", "-i", str(old), "-i", str(new),
             "-i", str(a), "-i", str(b), "-filter_complex", ";".join(filters), "-map", "[v]",
             "-map", "0:a:0?", "-c:a", "copy", "-c:v", "libx264", "-preset", "veryfast",
             "-threads", "3", "-crf", "14", "-pix_fmt", "yuv420p", "-r", str(FPS), str(dst))
        if _probe(dst) != (start+count, w, h, audio):
            raise ValueError("Invalid replacement")
        return dst.read_bytes()


async def fit_repair(job: dict, store, video: bytes) -> bytes:
    i = job["sequence_repair"]["index"]
    first, last = await _boundaries(job, store, i)
    old = await store.get(seq.part_key(job, i))
    seconds, _ = seq.repair_settings(job, i)
    return await asyncio.to_thread(_fit, old, video, first, last, seq.part_offset(job, i),
                                   seq.job_counts(job)[i], seconds)
