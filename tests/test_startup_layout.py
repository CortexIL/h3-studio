"""Run the installation section of the production bootstrap with offline stubs."""
import os
import shutil
import subprocess
import sys

import pytest

from app.backends.runpod_pod import ADDON_NODE_PACKS, _bootstrap_cmd
from app.config import Config


# Windows bash on PATH may be WSL, which cannot see the same temporary tree.
BASH = os.environ.get("H3_TEST_GIT_BASH") if sys.platform == "win32" else shutil.which("bash")


@pytest.mark.skipif(not BASH, reason="requires bash for the pod installation script")
@pytest.mark.parametrize("layout", ["fresh", "restart", "empty"])
def test_worker_installation_before_start_sh(tmp_path, layout):
    cfg = Config()
    script = _bootstrap_cmd(cfg)[-1]
    subprocess.run([BASH, "--noprofile", "--norc", "-n"], text=True, input=script,
                   cwd=tmp_path, check=True, timeout=15)
    begin = script.index('note "installing H3 memory')
    end = script.index('note "weights ready, handing over')
    install = script[begin:end].replace("/workspace/", "./workspace/").replace("/opt/", "./opt/")
    # Run only the file installation. No status server, credentials, /start.sh,
    # real downloader, dependency manager, network, ComfyUI or GPU.
    fake_commands = r"""
set -eu
note() { :; }
die() { echo "$1" >&2; exit 1; }
pip() { :; }
python3() { :; }
git() {
    if [ "$1" = clone ]; then mkdir -p "${!#}"; fi
}
DL=mock_download
mock_download() {
    echo "$3" >> requested.txt
    mkdir -p "$(dirname "$5/$3")"
    echo stub > "$5/$3"
}
"""
    baked = tmp_path / "opt/comfyui-baked/custom_nodes"
    live = tmp_path / "workspace/runpod-slim/ComfyUI/custom_nodes"
    dedicated = tmp_path / "opt/h3studio/custom_nodes"
    if layout != "empty":
        (baked / "ComfyUI-KJNodes").mkdir(parents=True)
    if layout == "restart":
        (live / "ComfyUI-KJNodes").mkdir(parents=True)
    subprocess.run([BASH, "--noprofile", "--norc"], input=fake_commands + install,
                   text=True, cwd=tmp_path, check=True, timeout=30)
    if layout == "fresh":
        assert not live.parent.exists()  # /start.sh can still copy the baked tree.
        shutil.copytree(baked, live)
    nodes = dedicated if layout == "empty" else live
    assert all((nodes / folder).is_dir() for folder, _, _ in ADDON_NODE_PACKS)
    assert (nodes / "ComfyUI-KJNodes").is_dir()
    if layout != "empty":
        assert not (dedicated / "ComfyUI-KJNodes").exists()
    paths = tmp_path / "workspace/h3models/paths.yaml"
    assert "custom_nodes: ./opt/h3studio/custom_nodes" in paths.read_text()
    assert "./workspace/h3models/paths.yaml" in (live.parent.parent / "comfyui_args.txt").read_text()
    for name in ("h3_sharp_memory.py", "h3_weights.py"):
        compile((dedicated / name).read_text(encoding="utf-8"), name, "exec")
    assert (tmp_path / "requested.txt").read_text().splitlines() == [
        f.path or f.src for f in cfg.weights.startup_files()]
