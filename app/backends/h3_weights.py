"""Small ComfyUI output node installed on the pod by H3's bootstrap.

The ordinary Comfy queue runs this step before validating a graph whose loaders
need extra files. Only the bootstrap supplies repositories and paths. No model
is loaded into GPU memory here and no additional server or port is required.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time


STAGE = Path("/workspace/h3models")
NODE = "H3PrepareWeights"
# Populated at install time. Destination -> (repository, source, minimum bytes).
FILES: dict[str, tuple[str, str, int]] = {}


def _check_cancelled():
    import comfy.model_management as mm
    mm.throw_exception_if_processing_interrupted()


def _download(repo: str, source: str, directory: Path) -> None:
    cli = os.environ.get("H3_WEIGHT_CLI") or shutil.which("hf") or shutil.which("huggingface-cli")
    if not cli:
        raise RuntimeError("H3 could not find the Hugging Face downloader")
    # Use the existing process environment for authentication. Never put a
    # token or the CLI's output into a prompt, history entry or error message.
    cmd = [cli, "download", repo, source, "--local-dir", str(directory)]
    with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        deadline = time.monotonic() + 60 * 60
        try:
            while proc.poll() is None:
                _check_cancelled()
                if time.monotonic() >= deadline:
                    raise RuntimeError("H3 model download timed out")
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if proc.poll() is None:
                proc.kill()
        if proc.returncode:
            raise RuntimeError(f"Download failed for {Path(source).name} (exit {proc.returncode})")


def _present(path: Path, minimum: int) -> bool:
    return path.is_file() and path.stat().st_size >= max(1, minimum)


def _ensure(name: str) -> None:
    repo, source, minimum = FILES[name]
    target = STAGE / name
    if _present(target, minimum):
        return
    # A half-written model must never show up as a choice in a loader.
    # Stage outside every folder in paths.yaml, on the same filesystem.
    with tempfile.TemporaryDirectory(prefix=".fetch-", dir=STAGE) as tmp:
        _download(repo, source, Path(tmp))
        _check_cancelled()
        fetched = Path(tmp) / source
        if not _present(fetched, minimum):
            raise RuntimeError(f"Model download incomplete for {target.name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(fetched, target)


class H3PrepareWeights:
    OUTPUT_NODE = True
    RETURN_TYPES = ()
    FUNCTION = "prepare"
    CATEGORY = "H3"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"files": ("STRING",)}}

    @classmethod
    def IS_CHANGED(cls, files):
        # Recheck the files on disk on a retry, including after a redeploy.
        return float("nan")

    def prepare(self, files: str):
        if not isinstance(files, str) or len(files) > 16384:
            raise ValueError("Invalid H3 model list")
        names = json.loads(files)
        if (not isinstance(names, list) or not 0 < len(names) <= len(FILES)
                or any(not isinstance(n, str) or n not in FILES for n in names)
                or len(set(names)) != len(names)):
            raise ValueError("Expected distinct models from the H3 manifest")
        for i, name in enumerate(names, 1):
            _check_cancelled()
            print(f"[h3studio] preparing {i}/{len(names)}: {name}", flush=True)
            _ensure(name)
        # Several loader dropdowns may already have been queried by H3.
        import folder_paths
        folder_paths.filename_list_cache.clear()
        return {"ui": {"h3_ready": names}, "result": ()}


NODE_CLASS_MAPPINGS = {NODE: H3PrepareWeights}
