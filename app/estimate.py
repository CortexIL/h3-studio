"""Batch cost estimation.

The reference minutes come from this app's own rented sessions, not from a
published benchmark: on the L40 a 5-second Turbo clip (4 steps) took about 4.7
minutes and a 9-second Final (30 steps) about an hour, which is roughly 63
seconds per step at the native 1344x768 canvas because the 20 GB of weights are
streamed through the card on every step. A single-card pod is memory-bound, so
the faster cards are not much faster here. Treat the figures as a planning aid;
`python -m app.calibrate` replaces them with a measurement from your own account
and saves it to the database.
"""
from __future__ import annotations

from typing import Any

from .backends.weight_plan import optional_files
from .config import Config
from .workflows import ADDON_NODES, build_workflow

# Minutes per clip at the reference point: 1344x768, 30 steps, 10 seconds.
# The 5090 figure is measured (2026-09-14: a 4 s Best clip took 593 s of GPU,
# a 4 s Quick clip 98 s); the rest are the L40-class sessions of 2026-09-12.
REFERENCE_MINUTES = {
    "NVIDIA GeForce RTX 5090": 25.0,
    "NVIDIA L40S": 60.0,
    "NVIDIA RTX 6000 Ada Generation": 60.0,
    "NVIDIA L40": 65.0,
    "NVIDIA A40": 85.0,
    "NVIDIA RTX A6000": 90.0,
    "NVIDIA H100 PCIe": 30.0,
    "NVIDIA A100 80GB PCIe": 55.0,
}
DEFAULT_MINUTES = 65.0

RATES = {
    "NVIDIA GeForce RTX 5090": 0.99,
    "NVIDIA L40S": 0.86,
    "NVIDIA RTX A6000": 0.49,
    "NVIDIA H100 PCIe": 2.89,
    "NVIDIA A100 80GB PCIe": 1.39,
}
DEFAULT_RATE = 1.0

REF_PIXELS = 1344 * 768
REF_STEPS = 30
REF_SECONDS = 10

# Pod boot + weight download + model load, all paid at the GPU rate. Charged once per
# pod, which is why one big batch is far cheaper than many small ones.
FIXED_BOOT_MINUTES = 3.0     # image pull, container start, ComfyUI import
# Measured, not assumed. 1.5 was measured on 2026-09-17, before the pod
# downloaded with `hf_transfer`; with it, production sessions on 2026-10-04..06
# had their first pod rendering 5.5-24 minutes after the start, most within 7-16.
# 7 GB/min puts the 84 GB manifest at about 15 minutes, the slow side of that.
# 1.5 said 59 minutes, which made every quote an hour too long.
DOWNLOAD_GB_PER_MINUTE = 7.0


def startup_minutes(cfg: Any = None) -> float:
    """Scale the boot estimate with the actual weight set.

    This used to be a flat 7 minutes written when the weight list was ~40GB. Correcting
    the list to 56GB silently made every estimate optimistic, so it is derived now.
    """
    gb = 40.0
    if cfg is not None:
        weights = getattr(cfg, "weights", None)
        if weights is not None:
            gb = weights.startup_gb_hint()
    return round(FIXED_BOOT_MINUTES + gb / DOWNLOAD_GB_PER_MINUTE, 1)


def minutes_per_clip(gpu: str, preset: Any, seconds: int, cfg: Any = None) -> float:
    base = DEFAULT_MINUTES
    if cfg is not None:
        measured = getattr(cfg, "measured_minutes_per_clip", None)
        if measured:
            base = float(measured)
        else:
            base = REFERENCE_MINUTES.get(gpu, DEFAULT_MINUTES)
    else:
        base = REFERENCE_MINUTES.get(gpu, DEFAULT_MINUTES)

    px = max(1, preset.width * preset.height)
    return (
        base
        * (preset.steps / REF_STEPS)
        * (px / REF_PIXELS)
        * (max(4, seconds) / REF_SECONDS)
    )


def extra_download_gb(cfg: Config, quality: str, references: bool,
                      effects: list[str]) -> float:
    """Quote one fresh pod using the same reference LoRA and effects as dispatch."""
    if not references and not effects and not cfg.generation.preset(quality).lab:
        return 0.0
    job = {"mode": "r2v" if references else "t2v", "preset": quality,
           "ref_images": ["reference.png"] if references else [],
           "effects": effects, "seed": 0}
    graph = build_workflow(job, cfg, features=set(ADDON_NODES))
    return sum(f.gb or 0.0 for f in optional_files(graph, cfg.weights))


def estimate_batch(gpu: str, clips: int, preset: Any, seconds: int,
                   cfg: Any = None, max_pods: int = 1, *, extra_gb: float = 0) -> dict[str, Any]:
    rate = RATES.get(gpu, DEFAULT_RATE)
    per_clip = minutes_per_clip(gpu, preset, seconds, cfg)
    render_minutes = per_clip * clips
    boot = startup_minutes(cfg)
    extra = round(extra_gb / DOWNLOAD_GB_PER_MINUTE, 1)
    # The orchestrator's rule: one pod per clip, up to the admin's number.
    pods = max(1, min(max_pods, clips))
    # Every pod pays its own boot; the rendering is shared out between them.
    total_minutes = render_minutes / pods + boot + extra
    cost = (render_minutes + (boot + extra) * pods) / 60.0 * rate
    return {
        "gpu": gpu,
        "rate_per_hour": rate,
        "minutes_per_clip": round(per_clip, 2),
        "render_minutes": round(render_minutes, 1),
        "startup_minutes": boot,
        "extra_download_gb": round(extra_gb, 3),
        "extra_download_minutes": extra,
        "pods": pods,
        "total_minutes": round(total_minutes, 1),
        "cost_usd": round(cost, 2),
        "cost_per_clip_usd": round(cost / max(1, clips), 3),
        "confidence": "estimated" if not getattr(cfg, "measured_minutes_per_clip", None)
                      else "measured",
    }
