from pathlib import Path

import pytest

from app import sequence
from app.config import Config
from app.orchestrator import Orchestrator
from app.sinks.object_store import ObjectSink
from app.store import jobs, users
from app.workflows import GUIDE_ID, KEYFRAME_GUIDE_ID, build_workflow, validate_graph
from tests.conftest import sign_in
from tests.test_sequence import MediaBackend, requires_media, take


@pytest.mark.parametrize("duration", range(8, 16))
def test_plan_has_enough_frames_for_every_second(duration):
    for target in range(1, 601):
        plan = sequence.make_plan(target, duration)
        assert 1 <= len(plan) <= 85 and set(plan) == {duration}
        counts = sequence.visible_frames(plan, target)
        assert sum(counts) == target * 24
        assert all(0 < n <= length * 24 - (22 if i else 0)
                   for i, (n, length) in enumerate(zip(counts, plan)))
        if len(plan) > 1:
            assert counts[-1] >= 72
            assert sum(plan[:-1]) * 24 - (len(plan) - 2) * 22 < target * 24


@pytest.mark.parametrize("style", ["frame", "extend", "reference"])
async def test_sequence_quality_changes_quote_and_every_take(client, style):
    await sign_in(client)
    body = {"prompts": "Red sailboat", "sequence": "custom", "continuity": style}
    sharp = (await client.post("/api/estimate", json=body)).json()
    quick = (await client.post("/api/estimate", json={**body, "preset": "turbo"})).json()
    assert sharp["preset"] == "sharp" and quick["preset"] == "turbo"
    assert quick["visible_frames"] == sharp["visible_frames"]
    assert quick["render_minutes"] < sharp["render_minutes"]
    assert quick["cost_usd"] < sharp["cost_usd"]
    for i in range(quick["renders"]):
        assert sequence.take_preset("turbo", style, i) == "turbo"
    for route in ("jobs", "estimate"):
        result = await client.post("/api/" + route, json={**body, "preset": "invalid"})
        assert result.status_code == 400


@requires_media
async def test_minute_custom_plan_is_durable(client):
    u = await sign_in(client)
    body = {"prompts": "Red sailboat", "sequence": "custom"}
    default = (await client.post("/api/estimate", json=body)).json()
    assert default["sequence_plan"] == [10] * 7 and default["continuity"] == "extend"
    for invalid in ({"seconds": 601}, {"seconds": 0}, {"segment_seconds": 7},
                    {"segment_seconds": 16}, {"segment_lengths": [10, 15, 6]},
                    {"seconds": 5, "scenes": ["x", "y"]}, {"scenes": ["empty", " "]}):
        for endpoint in ("jobs", "estimate"):
            assert (await client.post("/api/" + endpoint, json={**body, **invalid})).status_code == 400
    body.update(seconds=600, segment_seconds=15, segment_lengths=[8, 9, 11],
                scenes=["Leaves", "Returns"], music="piano", sound="waves")
    quote = (await client.post("/api/estimate", json=body)).json()
    assert sum(quote["visible_frames"]) == 14400
    assert quote["cost_usd"] > default["cost_usd"]
    jid, = (await client.post("/api/jobs", json=body)).json()["created"]
    saved = (await client.get("/api/jobs/" + jid)).json()
    assert saved["preset"] == "sharp" and saved["seconds"] == 600
    assert saved["sequence_plan"] == quote["sequence_plan"]
    assert saved["sequence_plan"][:4] == [8, 9, 11, 15]
    assert saved["sequence_scenes"] == body["scenes"]
    assert saved["sequence_style"] == "extend"
    await jobs.update(jid, status="cancelled", sequence_done=3)
    await client.post(f"/api/jobs/{jid}/again")
    await client.post(f"/api/jobs/{jid}/retry")
    rows = await jobs.list_for(u["id"])
    assert sorted(r["sequence_done"] for r in rows) == [0, 3]
    assert all(r["sequence_plan"] == quote["sequence_plan"] for r in rows)


@requires_media
@pytest.mark.parametrize("quality", ["sharp", "turbo"])
async def test_chained_extend_keeps_tail_audio_and_correct_still(db, app_settings, s3, tmp_path, quality):
    u = await users.create("test@local.test", "passphrase-2")
    plan = sequence.make_plan(26, 15, [8, 12])
    jid = await jobs.add(u["id"], "Small blue boat", sequence=True, sequence_plan=plan,
                         sequence_style="extend", sequence_scenes=["LEAVE", "MOOR"],
                         seconds=26, preset=quality, keep_audio=True, mode="t2v",
                         music="slow piano", sound="sea breeze")
    gpu = MediaBackend(tmp_path)
    orch = Orchestrator(Config.from_settings(app_settings), gpu, ObjectSink(s3), s3)
    await orch.start(run_loop=False)
    try:
        await orch.set_policy("auto")
        for _ in range(15):
            await orch._tick()
            row = await jobs.get_any(jid)
            if row["status"] in ("failed", "done"):
                break
        assert row["status"] == "done", row.get("error")
        assert [j["seconds"] for j in gpu.submitted] == [8, 12, 15]
        assert all(j["preset"] == quality for j in gpu.submitted)
        assert ["LEAVE" in j["prompt"] for j in gpu.submitted] == [True, True, False]
        assert "MOOR" in gpu.submitted[-1]["prompt"]
        for i, job in enumerate(gpu.submitted[1:], 1):
            assert job["mode"] == "extend"
            assert job["music"] == "slow piano" and job["sound"] == "sea breeze"
            graph = build_workflow(job, Config())
            assert not validate_graph(graph)
            assert graph[GUIDE_ID]["inputs"]["audio"]
            key = graph[KEYFRAME_GUIDE_ID.format(i=0)]["inputs"]
            assert key["frame_idx"] == 22 and key["positive"] == [GUIDE_ID, 0]
            png, mp4 = gpu.uploaded[2*i-2:2*i]
            assert png[1] == job["keyframes"][0]["name"] and mp4[1] == job["ref_images"][0]
            src = tmp_path / "source.mp4"
            take(src, i-1, plan[i-1])
            expected = sequence._run("ffmpeg", "-v", "error", "-i", str(src), "-vf",
                                     f"select=eq(n\\,{24*plan[i-1]-1})", "-frames:v", "1",
                                     "-c:v", "png", "-f", "image2pipe", "-")
            assert png[0] == expected
            tail = tmp_path / "tail.mp4"
            tail.write_bytes(mp4[0])
            assert sequence._probe(tail) == (22, 160, 96, True)
        dst = tmp_path / "done.mp4"
        dst.write_bytes(await s3.get(row["output_key"]))
        assert sequence._probe(dst) == (624, 160, 96, True)
    finally:
        await orch.stop()


@requires_media
def test_ten_minutes_with_sound(tmp_path: Path):
    plan = sequence.make_plan(600, 8)
    assert len(plan) == 85
    path = tmp_path / "source.mp4"
    take(path, 0, 8)
    result = sequence._join([path] * len(plan), 600, True, plan)
    dst = tmp_path / "ten-minutes.mp4"
    dst.write_bytes(result)
    assert sequence._probe(dst) == (14400, 160, 96, True)
    durations = sequence._run("ffprobe", "-v", "error", "-show_entries", "stream=duration",
                              "-of", "csv=p=0", str(dst)).split()
    assert len(durations) == 2 and all(abs(float(d) - 600) < .01 for d in durations)
