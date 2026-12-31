"""What ComfyUI is told about memory when the pod starts it.

From 2026-10-19 to 11-24 ComfyUI ran with DynamicVRAM and 8 GB of `--vram-headroom`,
and 5090s rendered some ninety Sharp clips of 4 to 10 seconds. Turning DynamicVRAM
off for longer clips broke those: no clip of 6 seconds or more rendered on a 5090
after that, whatever allocator or reserve came with it.
"""
from __future__ import annotations

import shlex

from app.backends.runpod_pod import _bootstrap_cmd
from app.config import Config


def _comfy_args() -> list[str]:
    """The arguments as the image's /start.sh hands them to ComfyUI: every line
    of the args file joined, then split on whitespace."""
    script = "\n".join(_bootstrap_cmd(Config()))
    written = [shlex.split(ln)[1] for ln in script.split("\n")
               if ln.lstrip().startswith("echo") and ln.rstrip().endswith("$ARGS")]
    return " ".join(written).split()


def test_comfyui_moves_weights_off_the_card_as_sampling_needs_memory():
    """Estimate-based loading leaves too little room for H3: on 2026-12-09 a
    7-second clip with a start frame asked for 2.95 GiB with 2.57 GiB free."""
    args = _comfy_args()
    assert "--disable-dynamic-vram" not in args
    assert "--disable-comfy-compiler" not in args
    assert "--disable-cuda-graphs" not in args
    assert float(args[args.index("--vram-headroom") + 1]) == 8


def test_the_model_paths_still_reach_comfyui():
    assert "--extra-model-paths-config" in _comfy_args()
