"""End-to-end story controls, resource checks and crash recovery without a GPU."""
from unittest.mock import AsyncMock

import pytest

from app import sequence
from app.backends.comfy import ComfyClient
from app.config import Config
from app.orchestrator import Orchestrator
from app.sinks.object_store import ObjectSink
from app.storage import LocalStorage
from app.store import jobs, users
from app.workflows import build_workflow
from tests.conftest import sign_in
from tests.fakes import FakeBackend
from tests.test_sequence import MediaBackend, requires_media, take
from tests.test_storyboard import story


@requires_media
async def test_recover_uploaded_take_and_lost_pod(db, app_settings, tmp_path, s3):
    u = await users.create("resume@example.test","passphrase-1")
    jid = await jobs.add(u["id"], "Sailing", sequence=True, mode="t2v", sequence_style="frame",
                         sequence_plan=[8]*4, preset="balanced", seconds=32, keep_audio=False)
    # A server was interrupted between the second durably uploaded part and its DB commit.
    await jobs.update(jid, status="running", sequence_done=1, attempts=1)
    row = await jobs.get_any(jid)
    for i in (0,1):
        await s3.put(sequence.part_key(row,i), take(tmp_path/f"saved{i}.mp4",i,8), "video/mp4")
    gpu = MediaBackend(tmp_path)
    orch = Orchestrator(Config.from_settings(app_settings), gpu, ObjectSink(s3), s3)
    await orch.start(run_loop=False)
    try:
        await orch.set_policy("auto")
        await orch._tick()
        assert not gpu.submitted and (await jobs.get_any(jid))["sequence_done"] == 2
        await orch._tick()
        assert gpu.submitted[-1]["sequence_done"] == 2
        await orch._close_slot(orch.slots[0], "simulated pod loss mid-take")
        assert (await jobs.get_any(jid))["status"] == "queued"
        for _ in range(8):
            await orch._tick()
            if (await jobs.get_any(jid))["status"] == "done":
                break
        saved = await jobs.get_any(jid)
        assert [p["sequence_done"] for p in gpu.submitted] == [2,2,3]
        assert saved["status"] == "done", saved.get("error")
        path = tmp_path/"silent.mp4"
        path.write_bytes(await s3.get(saved["output_key"]))
        assert sequence._probe(path) == (768,160,96,False)
    finally:
        await orch.stop()


async def test_oom_does_not_rerender(db, app_settings, tmp_path):
    u = await users.create("limits@example.test","passphrase-1")
    jid = await jobs.add(u["id"], "Test", sequence=True, mode="t2v", seconds=60)
    await jobs.update(jid, status="running", sequence_done=3)
    store = LocalStorage(tmp_path)
    orch = Orchestrator(Config.from_settings(app_settings), FakeBackend(), ObjectSink(store), store)
    assert await orch.sequence_resources() == []
    await orch._fail_or_retry(await jobs.get_any(jid), "CUDA out of memory")
    saved = await jobs.get_any(jid)
    assert saved["status"] == "failed" and saved["sequence_done"] == 3
    await store.put("s/0.mp4",b"saved","video/mp4")
    assert await store.checkpoint("s/0.mp4") == b"saved"
    assert await store.checkpoint("s/missing.mp4") is None


async def test_stats_are_numeric_and_filtered():
    class Response:
        def raise_for_status(self): pass
        def json(self):
            return {"system":{"ram_total":50,"ram_free":10,"argv":["private"]},
                    "devices":[{"type":"cuda","vram_free":0,"vram_total":100,"name":"private"}]}
    fake = AsyncMock()
    fake.endpoint = "http://local.invalid"
    fake._http.get.return_value = Response()
    assert await ComfyClient.memory_snapshot(fake) == dict(ram_total=50,ram_free=10,vram_total=100,vram_free=0)


@requires_media
async def test_story_controls_and_inserts(client, tmp_path):
    await sign_in(client)
    store = client._transport.app.state.storage
    data = take(tmp_path/"source.mp4", 1, 2)
    media = (await client.post("/api/upload/scene-clip?fit=true",files={"file":("a.mp4",data)})).json()
    assert (media["width"],media["height"]) == (160,96)
    scene = dict(kind="clip",seconds=1,source=media["key"])
    body = dict(story(scene),width=720,height=1280,keep_audio=False)
    jid, = (await client.post("/api/jobs", json=body)).json()["created"]
    saved = await jobs.get_any(jid)
    out = tmp_path/"vertical.mp4"
    out.write_bytes(await sequence.assemble(saved, store))
    assert sequence._probe(out) == (24,720,1280,False)
    assert sequence.source_dimensions(sequence.retained_frame(data,1,sequence.output_filter(saved,0,anchor=True))) == {"width":736,"height":1280}
    for w,h in ((256,257),(1920,1200),(0,256),(100,200),(2048,2048)):
        for route in ("estimate","jobs"):
            assert (await client.post("/api/"+route,json=dict(body,width=w,height=h))).status_code == 400
    assert (await client.post("/api/jobs",json=dict(body,storyboard=[dict(scene,width=256)]))).status_code == 422
    mixed = dict(story(dict(kind="generate",seconds=8,preset="balanced"),scene,
                       dict(kind="generate",seconds=8,preset="final")), width=1280,height=720,steps=12,
                 seed=72,shift_video=4.5,shift_audio=2.5,effects=["art_is_explosion"])
    q = (await client.post("/api/estimate",json=mixed)).json()
    assert q["board_presets"] == ["balanced",None,"final"]
    jid, = (await client.post("/api/jobs",json=mixed)).json()["created"]
    r = await jobs.get_any(jid)
    assert (r["width"],r["height"],r["steps"],r["seed"]) == (1280,720,12,72)
    assert r["effects"] == ["art_is_explosion"]
    a = await sequence.prepare(r,store,FakeBackend())
    b = await sequence.prepare(dict(r,sequence_done=2),store,FakeBackend())
    assert (a["preset"],b["preset"]) == ("balanced","final")
    assert sequence.repair_settings(dict(r,sequence_done=3),2) == (8,"final")
    for part in (a,b):
        assert (part["width"],part["height"]) == (1280,736)
        graph = build_workflow(part,Config())
        assert any(n["inputs"].get("height")==736 for n in graph.values())
    assert sequence.take_preset("final","reference",1) == "final"
    assert sequence.take_preset("balanced","extend",0) == "balanced"


@requires_media
async def test_grid_padding_removed_at_delivery(tmp_path):
    path = tmp_path/"grid.mp4"
    sequence._run("ffmpeg","-v","error","-f","lavfi","-i","color=blue:s=1280x736:d=1:r=24",
                  "-c:v","libx264","-threads","2",str(path))
    out=tmp_path/"result.mp4"
    sequence.check_take(path.read_bytes(), 1, 1280, 720)
    with pytest.raises(ValueError, match="dimensions"):
        sequence.check_take(path.read_bytes(), 1, 720, 1280)
    out.write_bytes(sequence._join([path],1,False,[1],"frame",[24],dict(width=1280,height=720)))
    assert sequence._probe(out)==(24,1280,720,False)
