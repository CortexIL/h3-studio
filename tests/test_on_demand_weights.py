"""Local checks of the two-step submission path. No model downloads or GPU."""
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.backends import h3_weights as worker
from app.backends.comfy import ComfyClient, ComfyError
from app.backends.runpod_pod import RunpodBackend
from app.backends.weight_plan import optional_files
from app.config import Config, PIKA_FL2VA, PIKA_REF2VA, VDN_FILES, VDN_NAME
from app.estimate import estimate_batch, extra_download_gb, startup_minutes
from app.workflows import ADDON_NODES, REF2VA_MODEL, R2V_LORA, build_workflow, normalize_models


def _job(mode="t2v", preset="sharp", **other):
    refs = {"t2v": [], "flf2v": ["a.png", "b.png"], "extend": ["a.mp4"], "upscale": ["a.mp4"]}
    return dict(mode=mode, preset=preset, ref_images=refs.get(mode, ["a.png"]), seed=99,
                prompt="A train", sound="wheels", source_frames=120, **other)


def _plan(mode, preset, **other):
    cfg = Config()
    graph = build_workflow(_job(mode, preset, **other), cfg, features=set(ADDON_NODES))
    return {f.src for f in optional_files(graph, cfg.weights)}


@pytest.mark.parametrize("preset", ["turbo", "balanced", "sharp", "final", "sharp_plus"])
@pytest.mark.parametrize("mode", ["t2v", "i2v"])
@pytest.mark.parametrize("keep_audio", [False, True])
def test_core_is_sufficient_at_both_audio_settings(mode, preset, keep_audio):
    assert not _plan(mode, preset, seconds=25 if preset == "sharp_plus" else 15, keep_audio=keep_audio)


@pytest.mark.parametrize("preset", ["turbo", "balanced", "sharp", "final", "lab_pika"])
def test_references_fetch_their_actual_lora(preset):
    lora = Config().generation.preset(preset).lora
    want = {REF2VA_MODEL}
    if lora:
        want.add("loras/" + R2V_LORA[lora])
    assert _plan("r2v", preset) == want


def test_only_requested_effects_and_no_references_for_extend_or_two_frames():
    for mode in ("extend", "flf2v"):
        assert not _plan(mode, "sharp")
    assert _plan("i2v", "turbo", effects=["bullet_time", "bullet_time", "unknown"]) == {
        "embeddings/minimaxh3_bullet_time.safetensors"}
    job = _job()
    job["prompt"] = "embedding:minimaxh3_four_seasons, embedding:bogus"
    cfg = Config()
    assert [f.src for f in optional_files(build_workflow(job, cfg), cfg.weights)] == [
        "embeddings/minimaxh3_four_seasons.safetensors"]


def test_all_optional_files_are_reachable_without_downloading_unrelated_families():
    cfg = Config()
    optional = {f.src for f in cfg.weights.files if f.on_demand}
    assert _plan("t2v", "lab_pika") == {"loras/" + PIKA_FL2VA}
    assert _plan("r2v", "lab_pika") == {REF2VA_MODEL, "loras/" + PIKA_REF2VA}
    assert _plan("t2v", "lab_vdn") == {f"vdn/{VDN_NAME}/{rel}" for rel, _ in VDN_FILES}
    assert _plan("upscale", "sharp") == {"upscale_models/RealESRGAN_x2.pth"}
    redraw = _plan("upscale", "lab_regen1080")
    assert len(redraw) == 5 and REF2VA_MODEL in redraw
    found = set()
    for f in cfg.weights.files:
        if f.dst == "embeddings":
            effect = f.src.split("minimaxh3_", 1)[1].split(".", 1)[0]
            assert _plan("t2v", "sharp", effects=[effect]) == {f.src}
            found.add(f.src)
    for mode, preset in [("r2v", "sharp"), ("r2v", "turbo"), ("r2v", "lab_pika"),
                         ("t2v", "lab_pika"), ("t2v", "lab_vdn"), ("upscale", "sharp"),
                         ("upscale", "lab_regen1080")]:
        found.update(_plan(mode, preset))
    assert found == optional


def test_cost_accounts_for_first_use_only_once_per_pod():
    cfg = Config()
    assert startup_minutes(cfg) == 11.4
    assert extra_download_gb(cfg, "sharp_plus", False, []) == 0
    extra = extra_download_gb(cfg, "sharp", True, [])
    assert extra == pytest.approx(22.93)
    args = ("NVIDIA GeForce RTX 5090", 5, cfg.generation.preset("sharp"), 10, cfg)
    base = estimate_batch(*args, max_pods=2)
    ref = estimate_batch(*args, max_pods=2, extra_gb=extra)
    assert ref["startup_minutes"] == base["startup_minutes"]
    assert ref["total_minutes"] - base["total_minutes"] == pytest.approx(3.3)
    assert ref["cost_usd"] - base["cost_usd"] == pytest.approx(2 * 3.3 * 0.99 / 60, abs=0.01)


@pytest.fixture
def staged(tmp_path, monkeypatch):
    files = {"loras/a": ("org/model", "nested/a", 5), "vdn/b": ("org/model", "file", 1)}
    monkeypatch.setattr(worker, "FILES", files)
    monkeypatch.setattr(worker, "STAGE", tmp_path)
    monkeypatch.setattr(worker, "_check_cancelled", lambda: None)
    cache = {"loras": "stale"}
    monkeypatch.setitem(sys.modules, "folder_paths", SimpleNamespace(filename_list_cache=cache))
    calls = []

    def transfer(repo, name, stage):
        assert repo == "org/model"
        calls.append(name)
        path = stage / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"whole")

    monkeypatch.setattr(worker, "_download", transfer)
    return worker.H3PrepareWeights(), calls, cache


def test_install_moves_to_manifest_destination_and_reuses_complete_files(staged, tmp_path):
    node, calls, cache = staged
    files = ["loras/a", "vdn/b"]
    for _ in range(2):
        assert node.prepare(json.dumps(files))["ui"]["h3_ready"] == files
    assert not cache
    assert calls == ["nested/a", "file"]
    assert (tmp_path / "loras/a").read_bytes() == (tmp_path / "vdn/b").read_bytes() == b"whole"
    assert not list(tmp_path.glob(".fetch-*"))


@pytest.mark.parametrize("files", [[], ["loras/a", "../bad"], ["vdn/b", "vdn/b"],
                                   ["https://example.org/file"], ["loras/a", 2], {"file": "vdn/b"}])
def test_node_rejects_entire_request_before_downloading(staged, files):
    node, calls, _ = staged
    with pytest.raises(ValueError):
        node.prepare(json.dumps(files))
    assert not calls


def test_partial_download_or_cancel_never_publishes_a_file(staged, tmp_path, monkeypatch):
    node, calls, _ = staged
    with monkeypatch.context() as m:
        m.setattr(worker, "_download", lambda repo, src, path: (path / "nested").mkdir())
        with pytest.raises(RuntimeError, match="incomplete"):
            node.prepare('["loras/a"]')
    assert not (tmp_path / "loras/a").exists()
    with monkeypatch.context() as m:
        def check():
            if calls:
                raise InterruptedError()
        m.setattr(worker, "_check_cancelled", check)
        with pytest.raises(InterruptedError):
            node.prepare('["loras/a"]')
    assert not list(tmp_path.iterdir())
    node.prepare('["loras/a"]')
    assert calls == ["nested/a", "nested/a"]


class _Comfy:
    def __init__(self):
        self.prompts = {}
        self.finished = {}
        self.running = set()
        self.stale = True
        self.interrupt = AsyncMock()
        self.delete_queued = AsyncMock()

    async def object_info(self, node=None):
        return {name: {} for name in ADDON_NODES.values()}

    async def model_options(self):
        assert not self.stale
        return {}

    def invalidate_models(self):
        self.stale = False

    async def queue_prompt(self, graph):
        name = str(len(self.prompts) + 1)
        self.prompts[name] = graph
        return name

    async def queued_ids(self):
        return self.running, self.prompts.keys() - self.finished.keys() - self.running

    async def history(self, prompt):
        return self.finished.get(prompt)

    async def download(self, *args):
        return b"completed"

    def receipt(self, key):
        op = self.prompts[key]["weights"]
        assert op["class_type"] == worker.NODE
        assert set(op["inputs"]) == {"files"}
        names = json.loads(op["inputs"]["files"])
        self.finished[key] = {"status": {"completed": True}, "outputs": {"weights": {"h3_ready": names}}}
        return names


@pytest.fixture
async def slot():
    b = RunpodBackend(Config())
    b._pod_id = "first"
    b._comfy = _Comfy()
    yield b, b._comfy
    await b._http.aclose()


async def test_async_prepare_waits_for_receipt_preserves_graph_and_reuses_per_pod(slot):
    backend, client = slot
    job = _job("r2v", keep_audio=True, seconds=13)
    key = await backend.submit(job)
    assert (await backend.poll(key)).state == "pending"
    client.running.add(key)
    assert (await backend.poll(key)).state == "running"
    assert len(client.prompts) == 1
    client.running.clear()
    assert set(client.receipt(key)) == _plan("r2v", "sharp")
    assert (await backend.poll(key)).state == "pending"
    assert not client.stale
    assert client.prompts["2"] == build_workflow(job, backend.cfg)
    assert (await backend.poll(key)).state == "pending" and len(client.prompts) == 2
    client.finished["2"] = {"status": {"completed": True}, "outputs": {"save": {
        "videos": [{"filename": "result.mp4"}]}}}
    assert (await backend.poll(key)).video == b"completed"
    assert not backend._preparations
    same = await backend.submit(job)
    assert client.prompts[same] == client.prompts["2"]
    backend._pod_id = "replacement"
    new = await backend.submit(job)
    assert client.prompts[new] == client.prompts[key]


@pytest.mark.parametrize("first", [True, False])
async def test_cancel_targets_the_correct_prompt(slot, first):
    backend, client = slot
    key = await backend.submit(_job("r2v"))
    if not first:
        client.receipt(key)
        await backend.poll(key)
        client.running.add("2")
    await backend.cancel(key)
    if first:
        client.delete_queued.assert_awaited_once_with(key)
        client.interrupt.assert_not_awaited()
    else:
        client.interrupt.assert_awaited_once()
        client.delete_queued.assert_not_awaited()
    assert not backend._preparations


async def test_mismatched_receipt_does_not_submit_or_poison_a_retry(slot):
    backend, client = slot
    job = _job("r2v")
    key = await backend.submit(job)
    client.receipt(key).pop()
    assert (await backend.poll(key)).state == "failed"
    assert len(client.prompts) == 1 and not backend._installed
    retry = await backend.submit(job)
    assert client.prompts[retry] == client.prompts[key]


async def test_failed_transfer_never_queues_a_render_or_skips_files_on_retry(slot):
    backend, client = slot
    job = _job("r2v")
    key = await backend.submit(job)
    client.finished[key] = {"status": {"status_str": "error", "completed": False,
                                      "messages": [["execution_interrupted", {}]]}}
    assert (await backend.poll(key)).state == "failed"
    assert not backend._installed and len(client.prompts) == 1
    retry = await backend.submit(job)
    assert client.prompts[retry] == client.prompts[key]


@pytest.mark.parametrize("complete", [True, False])
async def test_old_worker_without_loader_must_report_all_required_models(slot, complete):
    backend, client = slot
    submit = client.queue_prompt

    async def legacy(graph):
        if "weights" in graph:
            raise ComfyError("/prompt 400: Unknown H3PrepareWeights")
        return await submit(graph)

    client.queue_prompt = legacy
    options = {"unet_name": [REF2VA_MODEL.split("/")[-1]]}
    if complete:
        options["lora_name"] = [R2V_LORA[backend.cfg.generation.preset("sharp").lora]]
    client.model_options = AsyncMock(return_value=options)
    if complete:
        key = await backend.submit(_job("r2v"))
        expected = build_workflow(_job("r2v"), backend.cfg)
        # The old worker lists the same files by basename rather than repo path.
        normalize_models(expected, options)
        assert client.prompts[key] == expected
    else:
        with pytest.raises(RuntimeError, match="could not be confirmed"):
            await backend.submit(_job("r2v"))
        assert not client.prompts and not backend._installed


async def test_other_pod_can_render_while_a_reference_model_is_downloading(slot):
    backend, client = slot
    key = await backend.submit(_job("r2v"))
    client.running.add(key)
    other = RunpodBackend(Config())
    other._pod_id = "other"
    other._comfy = _Comfy()
    other._comfy.stale = False
    try:
        assert (await backend.poll(key)).state == "running"
        job = _job(preset="sharp_plus", keep_audio=True, seconds=25)
        new = await other.submit(job)
        assert other._comfy.prompts[new] == build_workflow(job, other.cfg, features=set(ADDON_NODES))
        assert len(client.prompts) == 1 and not other._installed
    finally:
        await other._http.aclose()


async def test_comfy_client_forgets_model_choices_after_an_install():
    client = ComfyClient("http://localhost.invalid")
    client.object_info = AsyncMock(side_effect=[{}, {"Loader": {
        "input": {"required": {"lora_name": [["new"]]}}}}])
    try:
        assert await client.model_options() == await client.model_options() == {}
        client.invalidate_models()
        assert await client.model_options() == {"lora_name": ["new"]}
    finally:
        await client.aclose()
