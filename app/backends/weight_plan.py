"""Map a finished Comfy graph to the subset of optional model files it uses."""
from __future__ import annotations

import re
from typing import Any

from ..config import SHARP_LORA, SHARP_REPO, VDN_NAME, WeightFile, WeightsCfg


# Hugging Face LFS metadata at the pinned revisions, in bytes. Never use the
# rounded disk estimates as cache identities. An unknown source bypasses the
# cache, even if it would land at the same destination as one of these files.
_CORE = "Comfy-Org/MiniMax-H3"
_REVISION = "7361244d1a5a44bb6d1b3e72b9b2fe3d7bba968e"
_PINS = {
    (_CORE, "diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors"):
        (20970379616, "e889202c41dafb67b10d67b97f0d8541508036a6090af23425a5c2615d03c47a", _REVISION),
    (_CORE, "text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors"):
        (27141342152, "bc2ced0fbea64757fa9acddccfc0b3f4819d1dcf1da6c124d690d368be283923", _REVISION),
    (_CORE, "vae/minimax_h3_video_vae_fp16.safetensors"):
        (5207808496, "7c1f131492e7eddacaac9069a61b81bdd39de5cc96561e677c5eab1cdce5e522", _REVISION),
    (_CORE, "vae/minimax_h3_audio_vae_fp32.safetensors"):
        (605254808, "8e505d95dd1561d47abd43d4238fd40d9bb1ae9e147ed0a4cba778d76ae4db48", _REVISION),
    (_CORE, "loras/minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors"):
        (1956192992, "c396a9a06f58399e9df9754b18299818d84a2ddd371724ba48fe4a41221437dc", _REVISION),
    (_CORE, "loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"):
        (1956193000, "2339acdf19bfe123f46b971ea35d367a84adb85de43627e1eceafa5a5b2b111e", _REVISION),
    (SHARP_REPO, SHARP_LORA):
        (955641136, "d87332ae3c4c94127b1200f86196f2aedf4d7aaec6fe0062d250894e8e59fc1b",
         "5934559ab8004be7aaae3f2ec8eeee9237149142"),
}


def cache_manifest(weights: WeightsCfg) -> dict[str, tuple[int, str, str]]:
    return {f.src: pin for f in weights.startup_files()
            if (pin := _PINS.get((f.repo or weights.repo, f.path or f.src)))}


def worker_manifest(weights: WeightsCfg) -> dict[str, tuple[str, str, int]]:
    """Pod-local allowlist. Only destination names ever appear in the queue."""
    result = {}
    for f in weights.files:
        if not f.on_demand:
            continue
        # HF checks the size on transfer. The estimates in the manifest are
        # too coarse to check tiny embeddings or JSON files to the byte.
        minimum = int(f.gb * 1e9 * 0.98) if f.gb and f.gb >= 0.1 else 1
        result[f.src] = (f.repo or weights.repo, f.path or f.src, minimum)
    return result


def optional_files(graph: dict[str, Any], weights: WeightsCfg) -> list[WeightFile]:
    """Resolve real loader choices, including LoRA swaps and effects in the prompt."""
    names: set[str] = set()
    embeddings: set[str] = set()
    vdn = False
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        for field, value in (node.get("inputs") or {}).items():
            if not isinstance(value, str):
                continue
            if field.endswith("_name") or field == "curve_table":
                names.add(value.replace("\\", "/").rsplit("/", 1)[-1])
            elif field == "vdn_checkpoint" and value == VDN_NAME:
                vdn = True
            elif "embedding:" in value:
                embeddings.update(re.findall(r"embedding:([a-zA-Z0-9_]+)", value))

    def required(f: WeightFile) -> bool:
        if f.dst == "vdn":
            # The adapter, linear branch and metadata form one checkpoint.
            return vdn and f.src.startswith(f"vdn/{VDN_NAME}/")
        basename = f.src.rsplit("/", 1)[-1]
        if f.dst == "embeddings":
            return basename.rsplit(".", 1)[0] in embeddings
        return basename in names

    return [f for f in weights.files if f.on_demand and required(f)]
