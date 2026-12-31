"""What the pod downloads before it can render anything.

An empty manifest is the expensive failure mode: the pod boots, ComfyUI starts
with no models, and the mistake is only visible after a GPU has been rented. So
the manifest is checked against the templates themselves.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.backends.runpod_pod import _bootstrap_cmd, min_ram_for
from app.backends.weight_plan import worker_manifest
from app.config import Config

TEMPLATES = sorted((Path(__file__).resolve().parent.parent / "app" / "workflows").glob("*.json"))


def _models(graph: dict) -> set[str]:
    """Every model file a template loads, by basename - how ComfyUI matches them."""
    found = set()
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        for field, value in (node.get("inputs") or {}).items():
            if field.endswith("_name") and isinstance(value, str) and value.endswith(".safetensors"):
                found.add(value.rsplit("/", 1)[-1])
    return found


def test_the_manifest_is_not_empty():
    assert Config().weights.files, "a pod with no weights renders nothing"


@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_every_model_a_template_loads_is_downloaded(template):
    manifest = {f.src.rsplit("/", 1)[-1] for f in Config().weights.files}
    missing = _models(json.loads(template.read_text(encoding="utf-8"))) - manifest
    assert not missing, f"{template.name} loads models the pod never downloads: {sorted(missing)}"


def test_every_preset_lora_is_downloaded():
    cfg = Config()
    manifest = {f.src.rsplit("/", 1)[-1] for f in cfg.weights.files}
    for name, preset in cfg.generation.presets.items():
        if preset.lora:
            assert preset.lora.rsplit("/", 1)[-1] in manifest, f"preset {name}"


def test_the_pod_disk_holds_the_weights_and_the_image():
    cfg = Config()
    # The ComfyUI image is tens of GB on its own, so the disk needs real headroom
    # over the weights, not a few spare GB.
    assert cfg.runpod.container_disk_gb >= cfg.weights.total_gb_hint() + 40


def test_the_pod_asks_for_ram_that_holds_the_two_largest_models():
    cfg = Config()
    two_largest = sum(sorted(f.gb or 0 for f in cfg.weights.files)[-2:])
    assert min_ram_for(cfg) >= two_largest


def test_the_bootstrap_downloads_only_core_models_and_installs_the_rest_as_an_allowlist():
    cfg = Config()
    script = "\n".join(_bootstrap_cmd(cfg))
    assert len(cfg.weights.startup_files()) == script.count("$DL download ") == 7
    assert cfg.weights.startup_gb_hint() == 58.8
    assert cfg.weights.total_gb_hint() == 112.0
    source = script.split("<<'H3WEIGHTS'\n")[1].split("\nH3WEIGHTS\n")[0]
    namespace = {}
    exec(compile(source, "h3_weights.py", "exec"), namespace)
    assert namespace["FILES"] == worker_manifest(cfg.weights)
    assert len(namespace["FILES"]) == 28
    assert namespace["NODE"] in namespace["NODE_CLASS_MAPPINGS"]
    for f in cfg.weights.files:
        assert f"    {f.dst}: {f.dst}\n" in script
        assert (f"download failed: {f.src.rsplit('/', 1)[-1]}" in script) == (not f.on_demand)
        if f.on_demand:
            assert namespace["FILES"][f.src][:2] == (f.repo or cfg.weights.repo, f.path or f.src)
        else:
            assert f.src not in namespace["FILES"]


def test_a_file_kept_elsewhere_in_its_repo_is_moved_into_place():
    cfg = Config()
    script = "\n".join(_bootstrap_cmd(cfg))
    moved = [f for f in cfg.weights.startup_files() if f.path and f.path != f.src]
    assert moved, "the community LoRAs sit at their repo root"
    for f in moved:
        assert f.src.startswith(f.dst + "/")
        assert f"download {f.repo} {f.path} " in script
        assert f'mv "/workspace/h3models/{f.path}" "/workspace/h3models/{f.src}"' in script


def test_every_weight_file_is_under_its_comfyui_folder():
    for f in Config().weights.files:
        assert f.src.split("/", 1)[0] == f.dst, f.src
