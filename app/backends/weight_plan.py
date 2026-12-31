"""Map a finished Comfy graph to the subset of optional model files it uses."""
from __future__ import annotations

import re
from typing import Any

from ..config import VDN_NAME, WeightFile, WeightsCfg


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
