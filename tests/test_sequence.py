"""Continuous render contract: no GPU, real media, real DB and object protocol."""
import shutil
import subprocess

import pytest

from app import sequence
from app.backends import JobResult
from app.config import Config
from app.orchestrator import Orchestrator
from app.sinks.object_store import ObjectSink
from app.store import jobs, users
from app.workflows import (GUIDE_ID, LOAD_VIDEO_ID, R2V_NODE, build_workflow,
                           frame_count, validate_graph)
from tests.conftest import sign_in
from tests.fakes import FakeBackend

requires_media = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


async def test_live_pod_must_support_continuation_before_rendering():
    from unittest.mock import AsyncMock
    from app.backends.runpod_pod import RunpodBackend
    backend = RunpodBackend(Config())
    client = AsyncMock()
    backend._comfy = client
    client.object_info.return_value = {}
    with pytest.raises(RuntimeError, match="MiniMaxH3AddGuide"):
        await backend.submit({"sequence_done": 0})
    client.queue_prompt.assert_not_called()
    schema = {
        "MiniMaxH3AddGuide": "positive latent vae audio_vae image audio frame_idx",
        "MiniMaxH3ReferenceToVideo": "prompt clip vae audio_vae ref_images.ref_image_0",
        "LoadVideo": "file", "GetVideoComponents": "video",
    }
    client.object_info.side_effect = lambda node: {
        node: {"input": {"required": dict.fromkeys(schema[node].split())}}}
    await backend._check_sequence()
    await backend._check_sequence()
    assert client.object_info.await_count == 5
    await backend.aclose()


def test_graph_has_both_guides():
    graph = build_workflow({"prompt": "<Picture 1> continues", "mode": "r2v", "preset": "balanced",
                            "ref_images": ["person.png"], "continuation": "anchor.mp4"}, Config())
    assert not validate_graph(graph)
    def node(cls):
        return next(n["inputs"] for n in graph.values() if n["class_type"] == cls)
    assert graph[LOAD_VIDEO_ID]["inputs"]["file"] == "anchor.mp4"
    assert node("LoadImage")["image"] == "person.png"
    assert node(R2V_NODE)["ref_images.ref_image_0"] == ["h3_ref_img_0", 0]
    assert node("BasicGuider")["conditioning"] == [GUIDE_ID, 0]
    anchor = graph[GUIDE_ID]["inputs"]
    assert anchor["positive"][0] == anchor["latent"][0]
    assert graph[anchor["positive"][0]]["class_type"] == R2V_NODE
    assert anchor["image"][0] == anchor["audio"][0]
    assert anchor["frame_idx"] == 0


@requires_media
async def test_one_prompt_and_estimate(client):
    u = await sign_in(client)
    body = {"prompts": "a red kite climbs\nit returns", "sequence": "minute"}
    estimate = (await client.post("/api/estimate", json=body)).json()
    assert estimate["renders"] == 7 and estimate["clips"] == estimate["pods"] == 1
    assert estimate["cost_usd"] > (await client.post("/api/estimate",
        json={"prompts": "a kite", "seconds": 10, "preset": "sharp"})).json()["cost_usd"]
    for fields in ({"split": "lines"}, {"count": 2}, {"mode": "extend"},
                   {"ref_images": ["oops"]}, {"seconds": 10}):
        assert (await client.post("/api/jobs", json={**body, **fields})).status_code == 400
    response = await client.post("/api/jobs", json=body)
    assert response.status_code == 200 and response.json()["count"] == 1
    jid, = response.json()["created"]
    row = await jobs.get_for(u["id"], jid)
    assert row["seconds"] == 60 and row["preset"] == "sharp" and row["seed"] is not None
    assert row["sequence_done"] == 0
    assert (await client.patch(f"/api/jobs/{jid}", json={"seconds": 6})).status_code == 409
    await jobs.update(jid, status="cancelled", sequence_done=2)
    assert (await client.post(f"/api/jobs/{jid}/retry")).status_code == 200
    assert (await jobs.get_any(jid))["sequence_done"] == 2
    assert (await client.post(f"/api/jobs/{jid}/again")).status_code == 200
    assert sorted(j["sequence_done"] for j in await jobs.list_for(u["id"])) == [0, 2]


def take(path, i, seconds):
    # Simulate H3's frame grid and a different picture and tone per segment.
    frames = frame_count(seconds)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc2=s=160x96:r=24:d={frames/24},hue=h={i*40}",
                    "-f", "lavfi", "-i", f"sine=f={250+i*50}:r=48000:d={frames/24}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    str(path)], check=True)
    return path.read_bytes()


class MediaBackend(FakeBackend):
    def __init__(self, tmp_path):
        super().__init__()
        self.tmp_path = tmp_path

    async def poll(self, remote_id):
        part = self.submitted[-1]
        assert not validate_graph(build_workflow(part, Config()))
        data = take(self.tmp_path / "take.mp4", part["sequence_done"], part["seconds"])
        return JobResult(state="done", video=data, filename="take.mp4")


@requires_media
@pytest.mark.parametrize(("seconds", "audio"), [(9, False), (60, True)])
async def test_whole_chain(db, app_settings, s3, tmp_path, seconds, audio, monkeypatch):
    u = await users.create("maker@h3.local", "passphrase-1")
    jid = await jobs.add(u["id"], "a kite rises, then it lands", sequence=True, mode="t2v",
                         seconds=seconds, preset="sharp", keep_audio=audio)
    gpu = MediaBackend(tmp_path)
    orch = Orchestrator(Config.from_settings(app_settings), gpu, ObjectSink(s3), s3)
    await orch.start(run_loop=False)
    original = sequence.assemble
    try:
        await orch.set_policy("auto")
        for _ in range(28):
            await orch._tick()
            row = await jobs.get_any(jid)
            if row["status"] in ("failed", "done"):
                break
            if seconds == 9 and len(gpu.submitted) == 2:
                async def fail(*args):
                    raise ValueError("simulated disk failure")
                monkeypatch.setattr(sequence, "assemble", fail)
        if seconds == 9:
            assert row["status"] == "failed" and row["sequence_done"] == 2, row.get("error")
            assert "disk failure" in row["error"]
            monkeypatch.setattr(sequence, "assemble", original)
            await jobs.update(jid, status="queued", attempts=0)
            async def no_pod(*args, **kwargs):
                pytest.fail("A join retry must never request a pod")
            monkeypatch.setattr(orch, "_ensure_pods", no_pod)
            await orch._tick()
            row = await jobs.get_any(jid)
        assert row["status"] == "done", row.get("error")
        assert len(await jobs.list_for(u["id"])) == 1
        assert [j["seconds"] for j in gpu.submitted] == list(sequence.PLANS[seconds])
        assert gpu.submitted[0]["mode"] == "t2v"
        assert all(j["mode"] == "r2v" for j in gpu.submitted[1:])
        assert len({data for data, name in gpu.uploaded if name.endswith(".png")}) == 1
        guides = [data for data, name in gpu.uploaded if name.endswith(".mp4")]
        assert len(set(guides)) == len(sequence.PLANS[seconds]) - 1
        for data in guides:
            p = tmp_path / "tail.mp4"
            p.write_bytes(data)
            assert sequence._probe(p) == (22, 160, 96, True)
        p = tmp_path / "result.mp4"
        p.write_bytes(await s3.get(row["output_key"]))
        assert sequence._probe(p) == (seconds*24, 160, 96, audio)
        assert abs(float(sequence._run("ffprobe", "-v", "error", "-show_entries",
                         "format=duration", "-of", "csv=p=0", str(p))) - seconds) < .01
        from app.storage import ObjectMissing
        with pytest.raises(ObjectMissing):
            await s3.get(sequence.part_key(row, 0))
    finally:
        await orch.stop()
