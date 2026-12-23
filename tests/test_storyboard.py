"""Real joins, isolated uploads and a simulated GPU for mixed storyboards."""
import io
import json

from PIL import Image

from app import sequence
from app.config import Config
from app.orchestrator import Orchestrator
from app.sinks.object_store import ObjectSink
from app.store import jobs
from tests.conftest import sign_in
from tests.test_batch_routes import _zip
from tests.test_sequence import MediaBackend, requires_media, take


def story(*rows):
    return dict(sequence="custom", prompts="A small red sailboat", continuity="frame",
                seconds=sum(r["seconds"] for r in rows), preset="sharp", storyboard=list(rows),
                scenes=[f"Beat {i+1}" for i in range(len(rows))], keep_audio=True)


def test_board_split_times():
    for length in range(1, 601):
        steps = sequence.board_steps([dict(seconds=length, take=10, preset="turbo", kind="image", source="s")])
        assert sum(p["visible"] for p in steps) == length
        assert all(8 <= p["length"] <= 10 and p["visible"] <= p["length"] for p in steps)
        assert [p["source"] for p in steps if p["source"]] == ["s"]


async def test_reject_ambiguous_batch_and_unsafe_settings(client):
    user = await sign_in(client)
    raw = json.dumps({"format": "h3-storyboard-v1", "scenes": []}).encode()
    for name, data in [("story.zip", _zip({"sequence.json": raw, "batch.txt": b"do not run"})),
                       ("story.json", raw), ("old.txt", b"CONTINUITY | x\nSCENE 1 | y")]:
        r = await client.post("/api/inbox/upload", files={"file": (name, data)})
        assert r.status_code == 400
    normal = dict(seconds=9, kind="generate")
    for row in [dict(normal, source="x"), dict(normal, kind="clip"),
                dict(normal, kind="image", source="uploads/wrong/user.frame.png"),
                dict(normal, seconds=601), dict(normal, take=18), dict(normal, preset="bad")]:
        result = await client.post("/api/jobs", json=story(row))
        assert result.status_code in (400,422), result.text
    assert await jobs.list_for(user["id"]) == []


@requires_media
async def test_clip_only(client, tmp_path):
    user = await sign_in(client)
    data = take(tmp_path / "source.mp4", 0, 2)
    r = await client.post("/api/upload/scene-clip", files={"file": ("in.mp4", data)})
    assert r.status_code == 200, r.text
    media = r.json()
    assert media["seconds"] == 2
    scene = dict(kind="clip", seconds=2, source=media["key"])
    quote = (await client.post("/api/estimate", json=story(scene))).json()
    assert quote["renders"] == quote["cost_usd"] == 0
    for invalid in [story(dict(scene, seconds=3)), dict(story(scene),width=768,height=1344)]:
        assert (await client.post("/api/jobs", json=invalid)).status_code == 400
    jid, = (await client.post("/api/jobs", json=story(scene))).json()["created"]
    ready = await jobs.claim_ready_sequence()
    assert ready["id"] == jid and ready["sequence_done"] == 1
    store = client._transport.app.state.storage
    output = tmp_path / "complete.mp4"
    output.write_bytes(await sequence.assemble(ready, store))
    assert sequence._probe(output) == (48, 1344, 768, True)
    assert await jobs.keys_in_project(ready["project_id"], [media["key"]]) == {media["key"]}
    assert await jobs.key_visible_to(user["id"], media["key"])


@requires_media
async def test_board_mixed_end_to_end(client, app_settings, tmp_path):
    user = await sign_in(client)
    store = client._transport.app.state.storage
    buf = io.BytesIO()
    Image.new("RGB", (160,96), "#568abc").save(buf, "PNG")
    frame = (await client.post("/api/upload/start-frame", files={"file": ("x.png",buf.getvalue())})).json()["key"]
    # Use the test backend's small canvas. The real normalizer is tested above.
    clip = f"uploads/{user['id']}/abcdef0123456789.l.4.scene.mp4"
    footage = take(tmp_path / "clip.mp4", 9, 4)
    await store.put(clip, footage, "video/mp4")
    body = story(dict(kind="generate", preset="turbo", seconds=5),
                 dict(kind="image", seconds=11, source=frame, preset="sharp", take=12),
                 dict(kind="clip", seconds=3, source=clip),
                 dict(kind="generate", seconds=17, preset="turbo"))
    quote = (await client.post("/api/estimate", json=body)).json()
    assert quote["board_presets"] == ["turbo","sharp",None,"turbo","turbo"]
    assert quote["renders"] == 4 and quote["sequence_plan"] == [8,11,3,9,8]
    assert quote["visible_frames"] == [120,264,72,216,192]
    r = await client.post("/api/jobs", json=body)
    assert r.status_code == 200, r.text
    jid, = r.json()["created"]
    gpu = MediaBackend(tmp_path)
    orch = Orchestrator(Config.from_settings(app_settings), gpu, ObjectSink(store), store)
    await orch.start(run_loop=False)
    try:
        await orch.set_policy("auto")
        for _ in range(20):
            await orch._tick()
            row = await jobs.get_any(jid)
            if row["status"] in ("failed", "done"):
                break
        assert row["status"] == "done", row.get("error")
        assert [part["preset"] for part in gpu.submitted] == ["turbo","sharp","turbo","turbo"]
        assert [part["sequence_done"] for part in gpu.submitted] == [0,1,3,4]
        assert "Beat 4" in gpu.submitted[-1]["prompt"]
        assert gpu.uploaded[0][0] == await store.get(frame)
        assert gpu.uploaded[1][0] == sequence.retained_frame(footage,72)
        assert await store.get(clip) == footage
        out = tmp_path / "out.mp4"
        out.write_bytes(await store.get(row["output_key"]))
        assert sequence._probe(out) == (36*24,160,96,True)
        assert (await client.post(f"/api/jobs/{jid}/again")).status_code == 200
        repeat, = [j for j in await jobs.list_for(user["id"]) if j["status"] == "queued"]
        assert repeat["sequence_board"] == row["sequence_board"]
    finally:
        await orch.stop()
