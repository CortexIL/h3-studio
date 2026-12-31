"""Exercise the exact module that a new ComfyUI pod receives, without a GPU."""
import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.backends.runpod_pod import _bootstrap_cmd
from app.config import Config
from app.workflows import ADDON_NODES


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
