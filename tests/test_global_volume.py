"""Offline checks for fresh workers with a shared, object-backed weights cache."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.backends import PodStatus, global_cache as cache, runpod_pod
from app.backends.weight_plan import cache_manifest
from app.config import Config
from app.settings import Settings


def _settings(**options):
    return Settings(database_url="postgresql://localhost/h3_test", session_secret="x" * 32,
                    storage_backend="local", **options)


async def test_settings_wire_up_a_separate_mount_without_exposing_its_id(monkeypatch):
    monkeypatch.setenv("RUNPOD_GLOBAL_VOLUME_ID", " gsb_test-1 ")
    monkeypatch.setenv("RUNPOD_GLOBAL_VOLUME_SEED", "false")
    cfg = Config.from_settings(_settings())
    assert "gsb_test" not in json.dumps(cfg.public())
    backend = runpod_pod.RunpodBackend(cfg)
    try:
        body = backend.build_create_body(cfg.runpod.gpu_preference[0])
        assert body["mounts"] == {"global": [{"volumeId": "gsb_test-1", "path": "/h3-global"}]}
        assert "gsb_test" not in body["entrypoint"][-1]
        assert "h3_cache.py seed" not in body["entrypoint"][-1]
        assert "/workspace/h3models" in body["entrypoint"][-1]
        assert "dataCenterIds" not in body
        cfg.runpod.network_volume_id = "network-1"
        body = backend.build_create_body(cfg.runpod.gpu_preference[0])
        assert body["mounts"]["network"] == [{"volumeId": "network-1", "path": "/workspace"}]
        assert body["mounts"]["global"][0]["path"] == "/h3-global"
    finally:
        await backend.aclose()


async def test_one_writer_per_leader_and_one_ready_time_per_new_worker(caplog):
    caplog.set_level(logging.INFO, logger="h3studio.runpod")
    cfg = Config()
    cfg.runpod.global_volume_id = "gsb_test"
    cfg.runpod.global_volume_seed = True
    pace = runpod_pod.CreatePace()
    for i, expected_mode in enumerate(("seed", "read")):
        backend = runpod_pod.RunpodBackend(cfg, pace=pace)
        backend._api = AsyncMock(return_value={"id": f"pod-{i}", "dataCenterId": "test-region"})
        backend.status = AsyncMock(return_value=PodStatus(state="ready", pod_id=f"pod-{i}"))
        backend._comfy = AsyncMock()
        try:
            await backend._create()
            body = backend._api.await_args.kwargs["json"]
            assert ("h3_cache.py seed" in body["entrypoint"][-1]) == (i == 0)
            await backend.ensure_ready()
            await backend.ensure_ready()
            assert caplog.text.count(f"H3 boot ready cache={expected_mode}") == 1
        finally:
            await backend.aclose()
    assert "gsb_test" not in caplog.text and "datacenter=test-region seconds=" in caplog.text


def test_disabled_by_default_and_seed_requires_a_valid_id(monkeypatch):
    for key in ("RUNPOD_GLOBAL_VOLUME_ID", "RUNPOD_GLOBAL_VOLUME_SEED"):
        monkeypatch.delenv(key, raising=False)
    cfg = Config.from_settings(_settings())
    assert not cfg.runpod.global_volume_id and not cfg.runpod.global_volume_seed
    assert "h3_cache.py" not in runpod_pod._bootstrap_cmd(cfg)[-1]
    with pytest.raises(ValidationError):
        _settings(runpod_global_volume_seed=True)
    with pytest.raises(ValidationError):
        _settings(runpod_global_volume_id="../../other")
    seeded = Config.from_settings(_settings(runpod_global_volume_id="gsb_demo",
                                           runpod_global_volume_seed=True))
    assert "h3_cache.py seed" in runpod_pod._bootstrap_cmd(seeded)[-1]


def test_cache_is_pinned_to_seven_core_sources_including_audio():
    weights = Config().weights
    plan = cache_manifest(weights)
    assert set(plan) == {w.src for w in weights.startup_files()}
    assert len(plan) == 7 and sum(spec[0] for spec in plan.values()) == 58792812200
    assert any("audio_vae" in name for name in plan)
    assert not set(plan).intersection(w.src for w in weights.files if w.on_demand)
    for size, sha, pin in plan.values():
        assert size > 0 and re.fullmatch("[0-9a-f]{64}", sha)
        assert re.fullmatch("[0-9a-f]{40}", pin)
    first = weights.files[0]
    first.repo = "another/repo"
    assert first.src not in cache_manifest(weights)


def _spec(data):
    return len(data), hashlib.sha256(data).hexdigest(), "f" * 40


@pytest.mark.parametrize("bad", [b"short", b"corrupt!", b"longer than expected"])
def test_bad_bytes_never_replace_a_working_file_or_enter_cache(tmp_path, bad):
    verified = b"original"
    size, sha, _ = _spec(verified)
    local, remote = tmp_path / "local", tmp_path / "remote"
    local.write_bytes(verified)
    remote.write_bytes(bad)
    assert not cache.restore(remote, local, size, sha)
    assert not cache.seed(local, remote, size, sha)
    assert local.read_bytes() == verified
    assert not list(tmp_path.glob("*.partial"))


def test_interrupted_reader_leaves_no_model(tmp_path, monkeypatch):
    data = b"012345"
    remote, local = tmp_path / "remote", tmp_path / "local"
    remote.write_bytes(data)

    def interrupted(source, size, sha, out):
        out.write(b"01")
        raise OSError("unavailable")

    monkeypatch.setattr(cache, "_verify", interrupted)
    with pytest.raises(OSError):
        cache.restore(remote, local, *_spec(data)[:2])
    assert not local.exists()
    assert not list(tmp_path.glob("*.partial"))


def test_missing_mount_never_fills_a_local_lookalike(tmp_path):
    local, mount = tmp_path / "local", tmp_path / "mount"
    mount.mkdir()
    local.write_bytes(b"abc")
    cache.run("seed", {"local": _spec(b"abc")}, tmp_path, mount,
              tmp_path / "hits", tmp_path / "status")
    assert not list(mount.iterdir())


def test_cache_io_failure_is_per_file(tmp_path, monkeypatch):
    monkeypatch.setattr(os.path, "ismount", lambda path: True)
    plan = {"one": _spec(b"abc"), "two": _spec(b"def")}

    def fake(remote, local, *args):
        if local.name == "one":
            raise OSError("object store down")
        return True

    monkeypatch.setattr(cache, "restore", fake)
    hits = tmp_path / "hits"
    cache.run("restore", plan, tmp_path, tmp_path / "vol", hits, tmp_path / "status")
    assert json.loads(hits.read_text()) == ["two"]


BASH = os.environ.get("H3_TEST_GIT_BASH") if sys.platform == "win32" else shutil.which("bash")


@pytest.mark.skipif(not BASH, reason="requires bash to exercise worker bootstrap")
def test_clean_pods_share_only_models_and_fetch_only_missing_files(tmp_path, monkeypatch):
    # Different empty workspaces for every boot. Real generated shell and
    # Python helper, tiny stand-in model bytes, no storage API or downloads.
    cfg = Config()
    files = cfg.weights.startup_files()
    originals = {w.src: (w.path or w.src).encode() for w in files}
    pins = {name: _spec(data) for name, data in originals.items()}
    monkeypatch.setattr(runpod_pod, "cache_manifest", lambda _: pins)
    mount = tmp_path / "h3-global"
    mount.mkdir()

    def boot(label, *, enabled=True, seed=False, timed_out=False):
        cfg.runpod.global_volume_id = "gsb_test" if enabled else ""
        cfg.runpod.global_volume_seed = seed
        script = runpod_pod._bootstrap_cmd(cfg)[-1]
        work = tmp_path / label
        work.mkdir()
        (work / "tmp").mkdir()
        for name in originals:
            (work / "workspace/h3models" / name).parent.mkdir(parents=True, exist_ok=True)
        command = [BASH, "--noprofile", "--norc"]
        subprocess.run([*command, "-n"], input=script, text=True, cwd=work, check=True, timeout=15)
        start = script.index("H3_WEIGHTS_START=")
        end = script.index('note "installing sage', start)
        part = script[start:end]
        part = part.replace("/workspace/", "./workspace/").replace("/tmp/", "./tmp/")
        part = part.replace('"/h3-global"', '"../h3-global"')
        part = part.replace("os.path.ismount(mount)", "mount.is_dir()")
        pre = r"""
set -eu
note() { echo "$1"; }
die() { echo "$1" >&2; exit 1; }
timeout() {
    if [ "$SIMULATE_TIMEOUT" = 1 ]; then return 124; fi
    shift 4
    "$TEST_PYTHON" "$@"
}
DL=mock_download
mock_download() {
    printf '%s\n' "$3" >> requests.txt
    mkdir -p "$(dirname "$5/$3")"
    printf '%s' "$3" > "$5/$3"
}
"""
        env = dict(os.environ, TEST_PYTHON=Path(sys.executable).as_posix(),
                   SIMULATE_TIMEOUT=str(int(timed_out)))
        proc = subprocess.run(command, input=pre + part, text=True, cwd=work,
                              env=env, capture_output=True, timeout=25)
        assert proc.returncode == 0, proc.stderr
        for name, data in originals.items():
            assert (work / "workspace/h3models" / name).read_bytes() == data
        requests = work / "requests.txt"
        calls = requests.read_text().splitlines() if requests.exists() else []
        assert f"core hf_files={len(calls)} " in proc.stdout
        return calls, proc.stdout

    all_files = [w.path or w.src for w in files]
    assert boot("baseline", enabled=False)[0] == all_files
    calls, log = boot("empty", seed=True)
    assert calls == all_files and "cache seed files=7/7" in log, log
    saved = list((mount / cache.PREFIX).iterdir())
    assert {p.name for p in saved} == {spec[1] + ".safetensors" for spec in pins.values()}
    calls, log = boot("warm")
    assert not calls and "cache restore files=7/7" in log, log
    # Wrong bytes of exactly the right size, then a separate missing file.
    bad = mount / cache.PREFIX / (pins[files[0].src][1] + ".safetensors")
    absent = mount / cache.PREFIX / (pins[files[-1].src][1] + ".safetensors")
    bad.write_bytes(b"!" * bad.stat().st_size)
    absent.unlink()
    calls, log = boot("partial")
    assert calls == [all_files[0], all_files[-1]] and "cache restore files=5/7" in log
    assert not absent.exists() and bad.read_bytes().startswith(b"!")  # read-only
    calls, log = boot("repair", seed=True)
    assert calls == [all_files[0], all_files[-1]] and "cache seed files=2/2" in log
    assert boot("repaired")[0] == []
    assert boot("timeout", timed_out=True)[0] == all_files
