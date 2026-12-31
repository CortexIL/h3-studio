"""Pre-flight checks. Free to run - it never starts a pod.

Run this before the first real batch. Every check here corresponds to something that
would otherwise fail *after* you have started paying for a GPU:

    python -m app.doctor                 config, API key, GPU availability and prices
    python -m app.doctor --dump-nodes    the H3 node signatures from a running pod

--dump-nodes needs a pod already up (start one with the app, or pass --endpoint) and
is how you resolve a workflow mismatch definitively rather than by guessing.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import httpx

from . import config as config_mod
from .settings import get_settings
from .backends.comfy import ComfyClient
from .backends.runpod_pod import API, FALLBACK_RATES

OK, BAD, WARN = "  ok  ", " FAIL ", " warn "

# REST v2's schema, which the pod body is checked against below. v2 refuses a field
# it does not know with a 422, which surfaces one field at a time and only once a
# batch is waiting. GPU names are no longer in the schema: they come from its
# catalog (GET /v2/catalog/gpus), and a name outside it fails the same way.
OPENAPI_URL = "https://api.runpod.io/v2/openapi.json"

# Used when the catalog cannot be fetched. Verified against the v1 enum on 2026-09-08.
KNOWN_GPU_IDS = {
    "NVIDIA GeForce RTX 5090", "NVIDIA GeForce RTX 4090", "NVIDIA GeForce RTX 5080",
    "NVIDIA L40S", "NVIDIA L40", "NVIDIA L4",
    "NVIDIA RTX A6000", "NVIDIA RTX A5000", "NVIDIA RTX A4500", "NVIDIA RTX A4000",
    "NVIDIA RTX 6000 Ada Generation", "NVIDIA RTX 5000 Ada Generation",
    "NVIDIA H100 PCIe", "NVIDIA H100 NVL", "NVIDIA H100 80GB HBM3",
    "NVIDIA H200", "NVIDIA H200 NVL", "NVIDIA B200",
    "NVIDIA A100 80GB PCIe", "NVIDIA A100-SXM4-80GB", "NVIDIA A100-SXM4-40GB",
    "NVIDIA A40",
}

H3_NODES = [
    "EmptyMiniMaxH3LatentAV",
    "MiniMaxH3ImageToVideo",
    "MiniMaxH3ReferenceToVideo",
    "MiniMaxH3SigmaShift",
    # The start-to-end and extend modes are built from these. Listing them here
    # means the next pod boot prints their real signatures, which is the only
    # way to learn that an input was renamed - ComfyUI ignores an input it does
    # not know rather than rejecting it, so a renamed `last_frame` would render
    # a perfectly good single-frame clip at full price.
    "MiniMaxH3AddGuide",
    "LoadVideo",
    "GetVideoComponents",
]


def line(tag: str, msg: str) -> None:
    print(f"[{tag}] {msg}")


async def check_account(cfg: config_mod.Config) -> bool:
    key = cfg.runpod.api_key
    if not key or key.startswith("YOUR_"):
        line(BAD, "no RunPod API key. Set RUNPOD_API_KEY, or save one from /admin.")
        return False
    async with httpx.AsyncClient(
        timeout=30, headers={"Authorization": f"Bearer {key}"}
    ) as http:
        try:
            r = await http.get(f"{API}/pods")
        except httpx.HTTPError as e:
            line(BAD, f"cannot reach RunPod: {e}")
            return False
        if r.status_code == 401:
            line(BAD, "RunPod rejected the API key (401).")
            return False
        if r.status_code >= 400:
            line(WARN, f"GET /pods returned {r.status_code}: {r.text[:200]}")
        else:
            running = r.json().get("pods", [])
            line(OK, f"API key works. {len(running)} pod(s) currently on your account.")
            for p in running:
                line(WARN, f"pod still running: {p.get('id')} - that is costing money now")

    await check_gpu_names(cfg)
    await check_image(cfg)
    await check_pod_body(cfg)
    await check_weights(cfg)
    return True


async def check_weights(cfg: config_mod.Config) -> None:
    """Confirm every configured weight file actually exists in the HF repo.

    Added after a real pod burned 15 minutes doing nothing: the paths were wrong, the
    first download failed, `set -eu` killed the bootstrap, and ComfyUI never started -
    which from the outside looks identical to a slow download. Checking the manifest
    costs one request and nothing at all in GPU time.
    """
    # Files come from several repos: the model's own, plus the community ones
    # a LoRA or an upscaler lives in. Each is asked once.
    sizes: dict[str, dict[str, int]] = {}
    for repo in dict.fromkeys(f.repo or cfg.weights.repo for f in cfg.weights.files):
        try:
            async with httpx.AsyncClient(timeout=40, follow_redirects=True) as http:
                r = await http.get(f"https://huggingface.co/api/models/{repo}?blobs=true")
        except httpx.HTTPError as e:
            line(WARN, f"could not reach HuggingFace to check weights: {e}")
            return
        if r.status_code == 404:
            line(BAD, f"weights repo {repo!r} does not exist on HuggingFace")
            return
        if r.status_code != 200:
            line(WARN, f"HuggingFace returned {r.status_code} for {repo}")
            return
        sizes[repo] = {s["rfilename"]: (s.get("size") or 0) for s in r.json().get("siblings", [])}

    total, bad, changed = 0, 0, False
    for f in cfg.weights.files:
        size = sizes[f.repo or cfg.weights.repo].get(f.path or f.src)
        if size is None:
            line(BAD, f"weight file not in repo {f.repo or cfg.weights.repo}: {f.path or f.src}")
            bad += 1
        else:
            total += size
            gb = round(size / 1e9, 2)
            if f.gb != gb:
                f.gb = gb
                changed = True
    if not bad:
        gb = total / 1e9
        if changed:
            # The sizes used to be cached back into config.yaml. Nothing writes to
            # disk any more, so this only reports the drift; correct the gb values
            # in app/config.py when it appears.
            line(WARN, "the weight sizes in app/config.py are out of date - "
                       f"the repo now totals {total / 1e9:.1f}GB")
        line(OK, f"all {len(cfg.weights.files)} weight files exist "
                 f"({cfg.weights.startup_gb_hint():.1f}GB at startup, {gb:.1f}GB in total)")
        disk = cfg.runpod.container_disk_gb
        if disk < gb + 25:
            line(BAD, f"container_disk_gb is {disk} but the weights alone are {gb:.0f}GB. "
                      f"Raise it to at least {int(gb) + 30}.")
        else:
            line(OK, f"container disk {disk}GB leaves {disk - gb:.0f}GB "
                 f"for the image and outputs")
        _check_ram(cfg)


def _check_ram(cfg: config_mod.Config) -> None:
    """System RAM must hold the two largest checkpoints at once.

    ComfyUI stages each model through RAM on its way to the GPU. RunPod's default is
    8GB and leaving it unset once produced a pod with 46GB for 48GB of weights: the
    GPU idled at 3.7GB of 34 while the host swapped to disk, and a four-minute clip
    had not moved after twenty-nine. Nothing reported an error - it simply never
    finished, which is the most expensive kind of failure.
    """
    from .backends.runpod_pod import min_ram_for

    need = cfg.runpod.min_ram_gb or min_ram_for(cfg)
    sizes = sorted((f.gb or 0) for f in cfg.weights.files)
    pair = sum(sizes[-2:])
    if need >= pair + 8:
        line(OK, f"asking for {need}GB RAM; the two largest models are {pair:.0f}GB "
                 f"and must both fit in memory, not just on the GPU")
    else:
        line(BAD, f"gpu.minRamPerGpu is {need}GB but the two largest models total "
                  f"{pair:.0f}GB. The pod will swap to disk and appear to hang. "
                  f"Raise runpod.min_ram_gb to at least {int(pair) + 16}.")


async def check_pod_body(cfg: config_mod.Config) -> None:
    """Type-check the POST /pods payload against RunPod's published schema.

    Added after a real run failed on `dockerStartCmd: got string, want array`. RunPod
    validates server-side and charges nothing for a rejection, so that failure was
    cheap - but it costs a round trip and only ever reveals one bad field at a time.
    Checking the whole body here surfaces them all at once, for free.
    """
    from .backends.runpod_pod import RunpodBackend

    gpu = cfg.runpod.gpu_preference[0] if cfg.runpod.gpu_preference else "NVIDIA L40S"
    backend = RunpodBackend(cfg)
    try:
        body = backend.build_create_body(gpu)
    finally:
        await backend.aclose()

    try:
        async with httpx.AsyncClient(timeout=30) as http:
            r = await http.get(OPENAPI_URL)
        spec = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        spec = None
    if not spec:
        line(WARN, "could not fetch RunPod's schema to check the pod request body")
        return

    create = ((spec.get("components") or {}).get("schemas") or {}).get("CreatePodRequest")
    if not create:
        line(WARN, "could not locate CreatePodRequest in RunPod's schema")
        return

    bad = _check_fields(spec, create, body)
    for msg in bad:
        line(BAD, msg)
    if not bad:
        line(OK, f"pod request body matches the schema ({len(body)} fields checked)")


def _schema(spec: dict, schema: dict) -> dict:
    """Follow $ref and fold allOf, so a field's type, enum and properties sit in one place."""
    while "$ref" in schema:
        schema = spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    merged = {k: v for k, v in schema.items() if k != "allOf"}
    for part in schema.get("allOf", []):
        part = _schema(spec, part)
        merged = {**part, **merged,
                  "properties": {**part.get("properties", {}), **merged.get("properties", {})}}
    return merged


def _check_fields(spec: dict, schema: dict, body: dict, at: str = "") -> list[str]:
    """What in `body` the schema would refuse, one message per field; nested
    objects (v2 puts the GPU settings under `gpu`) are checked the same way."""
    want = {"string": str, "integer": int, "number": (int, float),
            "boolean": bool, "array": list, "object": dict}
    props = _schema(spec, schema).get("properties", {})
    bad: list[str] = []
    for key, value in body.items():
        if key not in props:
            bad.append(f"pod body sends {at + key!r}, which is not in RunPod's schema")
            continue
        field = _schema(spec, props[key])
        declared = field.get("type")          # a list like ["string", "null"] in 3.1
        expected = want.get(declared) if isinstance(declared, str) else None
        # bool is a subclass of int in Python; integer fields must not accept True.
        if expected and (not isinstance(value, expected)
                         or (declared == "integer" and isinstance(value, bool))):
            bad.append(f"{at}{key}: sending {type(value).__name__}, schema wants {declared}")
        elif field.get("enum") and value not in field["enum"]:
            bad.append(f"{at}{key}: {value!r} is not one of {field['enum']}")
        elif isinstance(value, dict):
            bad += _check_fields(spec, field, value, f"{at}{key}.")
        elif isinstance(value, list) and "items" in field:
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    bad += _check_fields(spec, field["items"], item, f"{at}{key}[{index}].")
    return bad


async def check_image(cfg: config_mod.Config) -> None:
    """Confirm the container image tag exists.

    Worth a network call: a tag that does not exist still lets pod creation
    succeed, then the container never starts, and the failure surfaces minutes
    later as a boot timeout with nothing pointing at the real cause.
    """
    ref = cfg.runpod.image
    if ":" not in ref:
        line(WARN, f"image {ref!r} has no tag - it will resolve to :latest")
        return
    repo, tag = ref.rsplit(":", 1)
    if repo.count("/") != 1:
        line(WARN, f"cannot check image {ref!r} (not a Docker Hub name)")
        return
    try:
        async with httpx.AsyncClient(timeout=25) as http:
            r = await http.get(f"https://hub.docker.com/v2/repositories/{repo}/tags/{tag}")
    except httpx.HTTPError as e:
        line(WARN, f"could not reach Docker Hub to check {ref}: {e}")
        return
    if r.status_code == 200:
        line(OK, f"container image exists: {ref}")
        from .backends.runpod_pod import min_cuda_for
        floor = min_cuda_for(ref)
        allowed = ", ".join(cfg.runpod.allowed_cuda_versions) or floor and f"{floor} or newer"
        if allowed:
            line(OK, f"will only accept hosts with CUDA {allowed} "
                     f"(an unset constraint once put this on a 12.4 driver, where "
                     f"ComfyUI died on import)")
        else:
            line(BAD, "no CUDA constraint could be derived from the image tag - the "
                      "pod may land on a host whose driver is too old. Set "
                      "runpod.allowed_cuda_versions explicitly.")
    elif r.status_code == 404:
        line(BAD, f"container image {ref} DOES NOT EXIST. The pod would start and "
                  f"then never come up. Fix runpod.image in app/config.py.")
    else:
        line(WARN, f"Docker Hub returned {r.status_code} for {ref}")


async def check_gpu_names(cfg: config_mod.Config) -> None:
    """Validate the configured GPU names against RunPod's own catalog."""
    valid = set(KNOWN_GPU_IDS)
    source = "built-in list"
    try:
        async with httpx.AsyncClient(
            timeout=30, headers={"Authorization": f"Bearer {cfg.runpod.api_key}"}
        ) as http:
            r = await http.get(f"{API}/catalog/gpus")
        if r.status_code == 200:
            ids = [str(g.get("id")) for g in r.json().get("gpus", [])]
            if ids:
                valid, source = set(ids), "RunPod's GPU catalog"
    except (httpx.HTTPError, ValueError):
        pass

    for name in cfg.runpod.gpu_preference:
        rate = FALLBACK_RATES.get(name)
        price = f"~${rate:.2f}/hr" if rate else "price unknown"
        if name in valid:
            line(OK, f"{name}: valid GPU id ({price})")
        else:
            line(BAD, f"{name}: NOT a RunPod GPU id - pod creation would fail. "
                      f"Fix runpod.gpu_preference in app/config.py.")
    line(OK, f"names checked against {source}. A card can still be sold out at "
             f"start time - the app falls through the list in order.")


def check_config(cfg: config_mod.Config) -> bool:
    ok = True
    # No output folder to check: finished clips go to the object store, and the
    # container filesystem is not written to at all.

    if not cfg.weights.startup_files():
        line(BAD, "no startup weights configured - the pod would start with no model.")
        ok = False
    else:
        line(OK, f"{len(cfg.weights.startup_files())} startup weight files "
                 f"(~{cfg.weights.startup_gb_hint():.0f}GB), "
                 f"~{cfg.weights.total_gb_hint():.0f}GB with all optional models")

    if cfg.runpod.global_volume_id:
        mode = "read and populate (use a single worker)" if cfg.runpod.global_volume_seed else "read only"
        line(OK, f"Global Volume cache for verified core models: {mode}. "
                 "Cache misses use Hugging Face. Storage requests may incur charges.")
    if cfg.runpod.network_volume_id:
        line(WARN, "network volume set: faster boots, but it bills ~$0.07/GB/month "
                   "even while the pod is off. Only worth it if you generate most days.")
    elif not cfg.runpod.global_volume_id:
        from .estimate import startup_minutes
        mins = startup_minutes(cfg)
        line(OK, f"no network volume - startup weights re-download each session "
                 f"(~{mins:.0f} min), other models on first use")

    if cfg.budget.session_limit_usd <= 0:
        line(BAD, "budget.session_limit_usd is 0 - nothing would stop a runaway pod.")
        ok = False
    else:
        line(OK, f"budget ceiling ${cfg.budget.session_limit_usd:.2f}, "
                 f"idle shutdown {cfg.pod.idle_shutdown_minutes} min, "
                 f"max session {cfg.pod.max_session_hours}h")

    from .workflows import DERIVE, TEMPLATES
    if DERIVE:
        line(OK, f"modes derived from the base template: {', '.join(sorted(DERIVE))}")
    for mode, fname in sorted(TEMPLATES.items()):
        p = Path(__file__).parent / "workflows" / fname
        if p.exists():
            line(OK, f"workflow template present: {fname}")
        else:
            line(WARN, f"missing {fname} - export it from ComfyUI "
                       f"(Templates > MiniMax H3 {mode.upper()} > Export (API))")
    return ok


async def dump_nodes(endpoint: str) -> None:
    c = ComfyClient(endpoint)
    try:
        if not await c.is_alive():
            line(BAD, f"no ComfyUI at {endpoint}")
            return
        info = await c.object_info()
        for node in H3_NODES:
            if node not in info:
                line(BAD, f"{node}: NOT FOUND - ComfyUI is older than 0.30.0?")
                continue
            required = info[node].get("input", {}).get("required", {})
            line(OK, f"{node}({', '.join(required.keys())})")
    finally:
        await c.aclose()


async def amain() -> int:
    ap = argparse.ArgumentParser(prog="app.doctor")
    ap.add_argument("--dump-nodes", action="store_true",
                    help="print H3 node signatures from a live ComfyUI")
    ap.add_argument("--endpoint", default=None, help="ComfyUI URL for --dump-nodes")
    args = ap.parse_args()

    cfg = config_mod.Config.from_settings(get_settings())
    print("\n--- config ---")
    ok = check_config(cfg)

    if args.dump_nodes:
        endpoint = args.endpoint
        if not endpoint:
            line(BAD, "--dump-nodes needs --endpoint https://<podid>-8188.proxy.runpod.net")
            return 1
        print("\n--- ComfyUI nodes ---")
        await dump_nodes(endpoint)
        return 0

    print("\n--- RunPod ---")
    ok = await check_account(cfg) and ok
    print("\n" + ("all checks passed" if ok else "some checks failed - fix before spending"))
    return 0 if ok else 1


def main() -> None:
    sys.exit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
