"""Standalone ComfyUI node shipped to the pod, not imported by the web server.

The ComfyUI 0.35 compiler records allocations for the H3 forward pass. The
sparse blocks change their allocation pattern mid-sample. Keep DynamicVRAM
but skip compilation and CUDA graph capture for this sample only.
"""
import threading

from comfy import model_prefetch
from comfy.patcher_extension import WrappersMP


class _SampleFlags:
    """Only the sampling thread sees the two flags set by --disable-comfy-compiler."""

    def __init__(self, original):
        self.original = original
        self.worker = threading.get_ident()

    def __getattr__(self, name):
        if name in ("disable_comfy_compiler", "disable_cuda_graphs") and threading.get_ident() == self.worker:
            return True
        return getattr(self.original, name)


# ComfyUI has one prompt worker per process. Serialize nested changes to the
# prefetch module's reference too, without modifying the shared CLI namespace.
_scope = threading.RLock()


def _sample(executor, *args, **kwargs):
    with _scope:
        original = model_prefetch.args
        try:
            model_prefetch.args = _SampleFlags(original)
            return executor(*args, **kwargs)
        finally:
            model_prefetch.args = original


class H3SharpPlusMemory:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"model": ("MODEL",)}}

    RETURN_TYPES = ("MODEL",)
    FUNCTION = "patch"
    CATEGORY = "H3"

    def patch(self, model):
        result = model.clone()
        result.add_wrapper_with_key(WrappersMP.OUTER_SAMPLE, "h3_sharp_plus_memory", _sample)
        return (result,)


NODE_CLASS_MAPPINGS = {"H3SharpPlusMemory": H3SharpPlusMemory}
print("[h3studio] loaded h3_sharp_memory.py (H3SharpPlusMemory)", flush=True)
