"""Exercise the exact module that a new ComfyUI pod receives, without a GPU."""
import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import orchestrator
from app.backends.runpod_pod import RunpodBackend, _bootstrap_cmd
from app.config import Config
from app.workflows import ADDON_NODES, WorkflowError, build_workflow


def test_memory_node_has_a_registered_directory_even_on_an_empty_image():
    script = _bootstrap_cmd(Config())[-1]
    assert "find /workspace" not in script
    directory = script.split("H3_NODES=", 1)[1].splitlines()[0]
    assert f"    custom_nodes: {directory}\n" in script
    assert script.index('cat > "$H3_NODES/h3_sharp_memory.py"') < script.index("$DL download")
    assert 'die "could not install H3 memory patch"' in script
    assert "loaded h3_sharp_memory.py (H3SharpPlusMemory)" in script


class _Registry:
    def __init__(self):
        self.memory = False
        self.unreachable = False
        self.prompts = []
        self.registry_reads = 0

    async def object_info(self, node=None):
        if node == ADDON_NODES["sol_memory"]:
            raise OSError("temporary proxy failure")
        if node is None:
            self.registry_reads += 1
            if self.unreachable:
                raise OSError("proxy unavailable")
        nodes = {ADDON_NODES["sol"]: {}}
        if self.memory:
            nodes[ADDON_NODES["sol_memory"]] = {}
        return nodes

    async def model_options(self):
        return {}

    async def queue_prompt(self, graph):
        self.prompts.append(graph)
        return "accepted"


@pytest.mark.parametrize("seconds", [10, 25])
async def test_failed_memory_probe_is_rechecked_without_downgrading_or_changing_audio(seconds):
    b = RunpodBackend(Config())
    client = b._comfy = _Registry()
    job = dict(mode="t2v", prompt="A clock", sound="tick", keep_audio=True, seconds=seconds,
               preset="sharp_plus", seed=41)
    with pytest.raises(WorkflowError, match="H3SharpPlusMemory"):
        await b.submit(job)
    assert not client.prompts
    client.memory = True
    assert await b.submit(job) == "accepted"
    assert await b.submit(job) == "accepted"
    assert client.registry_reads == 2
    expected = build_workflow(job, b.cfg, features={"sol", "sol_memory"})
    assert client.prompts == [expected, expected]
    await b._http.aclose()


async def test_unreachable_registry_is_distinct_from_missing_node_and_sharp_is_unaffected():
    b = RunpodBackend(Config())
    client = b._comfy = _Registry()
    client.unreachable = True
    job = dict(mode="t2v", prompt="A clock", sound="tick", seconds=10, preset="sharp", seed=3)
    await b.submit(job)
    assert not client.registry_reads
    with pytest.raises(RuntimeError, match="Could not verify"):
        await b.submit(dict(job, preset="sharp_plus"))
    assert client.prompts == [build_workflow(job, b.cfg)]
    await b._http.aclose()


@pytest.fixture
def patch(monkeypatch):
    script = _bootstrap_cmd(Config())[-1]
    source = script.split("<<'H3MEMORY'\n", 1)[1].split("\nH3MEMORY\n", 1)[0]
    prefetch = SimpleNamespace(args=SimpleNamespace(
        disable_comfy_compiler=False, disable_cuda_graphs=False, vram_headroom=8))
    monkeypatch.setitem(sys.modules, "comfy", SimpleNamespace(model_prefetch=prefetch))
    monkeypatch.setitem(sys.modules, "comfy.patcher_extension",
                        SimpleNamespace(WrappersMP=SimpleNamespace(OUTER_SAMPLE="outer_sample")))
    scope = {}
    exec(compile(source, "h3_sharp_memory.py", "exec"), scope)
    node = scope["NODE_CLASS_MAPPINGS"][ADDON_NODES["sol_memory"]]()
    assert node.INPUT_TYPES()["required"]["model"] == ("MODEL",)
    original = Mock()
    (patched,) = getattr(node, node.FUNCTION)(original)
    assert patched is original.clone.return_value
    original.add_wrapper_with_key.assert_not_called()
    patched.add_wrapper_with_key.assert_called_once()
    kind, key, sample = patched.add_wrapper_with_key.call_args.args
    assert (kind, key) == ("outer_sample", "h3_sharp_plus_memory")
    return prefetch, sample


def test_only_the_plus_sample_gets_the_flags(patch):
    prefetch, sample = patch
    original = prefetch.args

    def flags():
        return prefetch.args.disable_comfy_compiler, prefetch.args.disable_cuda_graphs

    def render(data, *, seed):
        assert flags() == (True, True)
        assert prefetch.args.vram_headroom == 8
        assert not original.disable_comfy_compiler
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(flags).result(timeout=5) == (False, False)
        assert sample(flags) == (True, True)
        assert flags() == (True, True)
        return data, seed

    assert sample(render, "clip", seed=303) == ("clip", 303)
    assert prefetch.args is original
    assert flags() == (False, False)


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
def test_failure_or_cancellation_restores_the_original_settings(patch, error):
    prefetch, sample = patch
    original = prefetch.args
    original.disable_cuda_graphs = True

    def fail():
        assert prefetch.args.disable_comfy_compiler
        raise error()

    with pytest.raises(error):
        sample(fail)
    assert prefetch.args is original
    assert not prefetch.args.disable_comfy_compiler
    assert prefetch.args.disable_cuda_graphs


OOM = ("rendering failed: SamplerCustomAdvanced: Allocation on device 0 would exceed "
       "allowed memory. (out of memory)\nCurrently allocated     : 29.77 GiB")


@pytest.mark.parametrize("job,error,status", [
    ({"preset": "sharp_plus"}, OOM, "failed"),
    ({"preset": "sharp_plus"}, OOM[:OOM.index(" (out")], "failed"),     # cut short
    ({"preset": "sharp_plus"}, "polling kept failing: ReadTimeout", "queued"),
    ({"preset": "sharp"}, OOM, "queued"),
    ({"preset": "sharp", "sequence_done": 1}, OOM, "failed"),
])
async def test_sharp_plus_is_not_tried_again_after_running_out_of_memory(monkeypatch, job, error, status):
    """The same clip needs the same memory every time. On 2026-12-31 each of seven
    clips failed three times over."""
    saved = {}

    async def update_if(job_id, expected, **fields):
        saved.update(fields)
        return True

    monkeypatch.setattr(orchestrator.jobs, "update_if", update_if)
    orch = orchestrator.Orchestrator.__new__(orchestrator.Orchestrator)
    await orch._fail_or_retry({"id": "clip", "attempts": 1, **job}, error)
    assert saved["status"] == status
