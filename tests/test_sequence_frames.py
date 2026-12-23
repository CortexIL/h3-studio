"""Synthetic fixtures only. Exercise the real queue, workflow graph, and FFmpeg."""
import io
import json

import pytest
from PIL import Image

from app import sequence
from app.config import Config
from app.orchestrator import Orchestrator
from app.sinks.object_store import ObjectSink
from app.smoketest import OBJECT_INFO
from app.store import jobs
from app.workflows import build_workflow, validate_graph
from tests.conftest import sign_in
from tests.test_sequence import MediaBackend, requires_media, take


async def test_native_nodes_checked_before_any_render():
    from unittest.mock import AsyncMock
    from app.backends.runpod_pod import RunpodBackend
    backend = RunpodBackend(Config())
    client = AsyncMock()
    backend._comfy = client
    try:
        schema = json.loads(OBJECT_INFO.read_text(encoding="utf8"))
        client.object_info.side_effect = lambda node: {node: schema[node]}
        await backend._check_sequence("frame")
        assert client.object_info.await_count == 2
        backend._sequence_checked = None
        client.object_info.side_effect = lambda node: {node: {}}
        with pytest.raises(RuntimeError, match="first_frame"):
            await backend._check_sequence("frame")
    finally:
        await backend.aclose()


def test_direct_cuts():
    assert sequence.make_plan(60, style="frame") == (10,) * 6
    for length in range(8, 16):
        for target in range(1, 601):
            plan = sequence.make_plan(target, length, style="frame")
            counts = sequence.visible_frames(plan, target, "frame")
            assert all(0 < n <= length * 24 for n in counts)
            assert sum(counts) == target * 24
            assert len(plan) == (target + length - 1) // length


def expected_png(path, index):
    return sequence._run("ffmpeg", "-v", "error", "-i", str(path), "-vf",
                         f"select=eq(n\\,{index})", "-frames:v", "1",
                         "-c:v", "png", "-f", "image2pipe", "-")


@requires_media
@pytest.mark.parametrize("source", ["text", "image", "video", "archive"])
async def test_native_first_frames(client, app_settings, tmp_path, source):
    user = await sign_in(client)
    storage = client._transport.app.state.storage
    body = dict(sequence="custom", continuity="frame", seconds=21,
                prompts="A red sailboat", keep_audio=True, scenes=["Depart", "Turn"])
    body["preset"] = "turbo" if source in ("video", "text") else "sharp"
    expected = []
    if source != "text":
        if source == "image":
            buffer = io.BytesIO()
            Image.new("RGB", (160, 96), "#654321").save(buffer, "PNG")
            data = buffer.getvalue()
            expected.append(data)
            file = ("boat.png", data, "image/png")
        else:
            # A different frame rate and longer audio. Seeking by container
            # duration, or sampling the movie at 24fps first, gives a wrong cut.
            path = tmp_path / "source.mp4"
            sequence._run("ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                          "testsrc2=size=160x96:rate=30:duration=1", "-f", "lavfi", "-i",
                          "sine=f=400:d=2", "-c:v", "libx264", "-c:a", "aac", str(path))
            expected.append(expected_png(path, 29))
            file = ("boat.mp4", path.read_bytes(), "video/mp4")
        if source == "archive":
            original = await jobs.add(user["id"], "boat")
            await storage.put("test/boat.mp4", file[1], "video/mp4")
            await jobs.update(original, status="done", output_key="test/boat.mp4")
            result = await client.post(f"/api/jobs/{original}/extend-source?last_frame=true")
        else:
            result = await client.post("/api/upload/start-frame", files={"file": file})
        assert result.status_code == 200, result.text
        key = result.json()["key"]
        assert key.endswith(".png") and await storage.get(key) == expected[0]
        body.update(mode="i2v", ref_images=[key])

    quote = (await client.post("/api/estimate", json=body)).json()
    assert quote["preset"] == body["preset"]
    assert quote["sequence_plan"] == [10, 10, 10]
    assert quote["visible_frames"] == [240, 192, 72]
    response = await client.post("/api/jobs", json=body)
    assert response.status_code == 200, response.text
    jid, = response.json()["created"]
    gpu = MediaBackend(tmp_path)
    orch = Orchestrator(Config.from_settings(app_settings), gpu, ObjectSink(storage), storage)
    await orch.start(run_loop=False)
    try:
        await orch.set_policy("auto")
        for _ in range(16):
            await orch._tick()
            row = await jobs.get_any(jid)
            if row["status"] in ("failed", "done"):
                break
        assert row["status"] == "done", row.get("error")
        assert row["ref_images"] == body.get("ref_images", [])
        assert len(gpu.submitted) == 3
        assert all(j["preset"] == body["preset"] for j in gpu.submitted)
        for i, n in enumerate([240, 192]):
            path = tmp_path / f"part{i}.mp4"
            take(path, i, 10)
            expected.append(expected_png(path, n - 1))
        assert [data for data, name in gpu.uploaded] == expected
        info = json.loads(OBJECT_INFO.read_text(encoding="utf8"))
        if source == "text":
            assert gpu.submitted[0]["mode"] == "t2v"
        for part, (_, name) in zip(gpu.submitted[-len(expected):], gpu.uploaded, strict=True):
            assert part["mode"] == "i2v"
            graph = build_workflow(part, Config())
            assert validate_graph(graph, info) == []
            node = next(n["inputs"] for n in graph.values() if n["class_type"] == "MiniMaxH3ImageToVideo")
            assert graph[node["first_frame"][0]]["inputs"]["image"] == name
            assert not any(n["class_type"] == "LoadVideo" for n in graph.values())
        finished = tmp_path / "final.mp4"
        finished.write_bytes(await storage.get(row["output_key"]))
        assert sequence._probe(finished) == (504, 160, 96, True)
        assert (await client.post(f"/api/jobs/{jid}/again")).status_code == 200
        rows = await jobs.list_for(user["id"])
        repeat, = [r for r in rows if r["status"] == "queued"]
        assert repeat["preset"] == body["preset"]
        assert repeat["sequence_style"] == "frame" and repeat["ref_images"] == row["ref_images"]
    finally:
        await orch.stop()


@requires_media
async def test_no_silent_fallback_to_text(client):
    user = await sign_in(client)
    for suffix in ("mp4", "png", "txt"):
        result = await client.post("/api/upload/start-frame", files={"file": ("bad." + suffix, b"bad")})
        assert result.status_code == 400
    body = dict(sequence="custom", continuity="frame", mode="i2v", prompts="sailboat")
    for keys in ([], ["uploads/other/abc.png"], [f"uploads/{user['id']}/missing.png"], ["a", "b"]):
        response = await client.post("/api/jobs", json={**body, "ref_images": keys})
        assert response.status_code == 400
    bad = await client.post("/api/upload", files={"file": ("invalid.png", b"invalid")})
    response = await client.post("/api/jobs", json={**body, "ref_images": [bad.json()["key"]]})
    assert response.status_code == 400
    assert not await jobs.list_for(user["id"])
