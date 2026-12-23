"""Two-sided repair with real frames/audio. No live GPU or account."""
from pathlib import Path

import pytest

from app import sequence
from app.backends import PodStatus
from app.config import Config
from app.orchestrator import Orchestrator
from app.sinks.object_store import ObjectSink
from app.store import jobs, users
from app.store.pool import connection
from app.workflows import build_workflow, AUDIO_GUIDE_ID, END_FRAME_LOADER_ID
from tests.conftest import sign_in
from tests.fakes import FakeBackend, FakeStorage, FakeSink
from tests.test_sequence import MediaBackend, requires_media, take


async def setup_chain(client, tmp_path, style="frame", length=6):
    u = await sign_in(client)
    data = dict(sequence="custom", continuity=style, preset="turbo",
                seconds=length*8 if style == "frame" else length*8-5,
                segment_seconds=8, prompts="A red sailboat", keep_audio=True)
    jid, = (await client.post("/api/jobs", json=data)).json()["created"]
    row = await jobs.get_any(jid)
    storage = client._transport.app.state.storage
    for i in range(4):
        await storage.put(sequence.part_key(row,i), take(tmp_path / f"part{i}.mp4",i,8), "video/mp4")
    await jobs.update(jid, sequence_done=4)
    return row, storage, u


def samples(path):
    return sequence._run("ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0",
                         "-f", "s16le", "-")


@requires_media
@pytest.mark.parametrize("style", ["frame", "extend"])
async def test_second_take_during_fifth(client, app_settings, tmp_path, style):
    row, store, user = await setup_chain(client, tmp_path, style)
    jid = row["id"]
    url = f"/api/jobs/{jid}/takes/"
    gpu = MediaBackend(tmp_path)
    orch = Orchestrator(Config.from_settings(app_settings), gpu, ObjectSink(store), store)
    await orch.start(run_loop=False)
    try:
        await orch.set_policy("auto")
        await orch._tick()
        assert gpu.submitted[0]["sequence_done"] == 4
        indices = sequence.job_counts(row)
        prefix = sequence.part_offset(row,1)
        result = await client.get(url+"2/preview")
        assert result.status_code == 200 and "no-store" in result.headers["cache-control"]
        path = tmp_path / "preview.mp4"
        path.write_bytes(result.content)
        assert sequence._probe(path)[0] == indices[1]
        assert (await client.get(url+"5/preview")).status_code == 404
        body = {"prompt":"Turn gently to the left"}
        for bad in (0,1,4,5,6):
            assert (await client.post(url+str(bad)+"/repair",json=body)).status_code == 409
        response = await client.post(url+"2/repair",json=body)
        assert response.status_code == 200, response.text
        assert (await client.post(url+"2/repair",json=body)).status_code == 409
        await orch._tick()
        job = await jobs.get_any(jid)
        assert job["sequence_done"] == 5 and job["sequence_repair"]["state"] == "running"
        fix = gpu.submitted[-1]
        assert fix["mode"] == "flf2v" and fix["audio_name"].endswith(".wav")
        assert fix["preset"] == "turbo" and body["prompt"] in fix["prompt"]
        graph = build_workflow(fix, Config())
        assert END_FRAME_LOADER_ID in graph and AUDIO_GUIDE_ID in graph
        left, right, wav = gpu.uploaded[-3:]
        assert wav[0][:4] == b"RIFF"
        assert left[0] == sequence.retained_frame((tmp_path/"part0.mp4").read_bytes(), indices[0])
        assert right[0] == sequence.retained_frame((tmp_path/"part2.mp4").read_bytes(), prefix+1)
        await orch._tick()
        job = await jobs.get_any(jid)
        assert job["sequence_repair"]["state"] == "applied", job
        assert job["sequence_done"] == 5
        fixed = tmp_path/"fixed.mp4"
        fixed.write_bytes(await store.get(sequence.input_key(job,1)))
        assert sequence._probe(fixed)[0] == indices[1]+prefix
        assert samples(fixed) == samples(tmp_path/"part1.mp4")
        assert await store.get(sequence.part_key(job,1)) == (tmp_path/"part1.mp4").read_bytes()
        assert (await client.get(url+"2/preview?original=true")).content == result.content
        assert (await client.get(url+"2/preview")).content != result.content
        public = (await client.get(f"/api/jobs/{jid}")).json()
        assert public["sequence_fixed"] == [1] and public["sequence_repair"] == {"index":1,"state":"applied"}
        assert "sequence_fixes" not in public
        await orch._tick()
        job = await jobs.get_for(user["id"], jid)
        assert job["status"] == "done", job.get("error")
        assert [r["sequence_done"] for r in gpu.submitted] == [4,5,5]
        out = tmp_path/"output.mp4"
        out.write_bytes(await store.get(job["output_key"]))
        assert sequence._probe(out) == (job["seconds"]*24,160,96,True)
        assert (await client.post(url+"2/repair",json=body)).status_code == 409
    finally:
        await orch.stop()


@requires_media
async def test_no_race_at_final_join_and_failure_keeps_original(client, tmp_path):
    job, store, _ = await setup_chain(client,tmp_path,length=5)
    jid = job["id"]
    running = await jobs.claim_next_queued()
    assert await jobs.request_repair(jid,1,"New action")
    row = await jobs.advance_checkpoint(running,5)
    assert row["status"] == "queued"
    assert await jobs.claim_ready_sequence() is None
    fixing = await jobs.claim_next_queued()
    assert sequence.repair_running(fixing)
    assert await jobs.finish_repair(fixing,success=False)
    assert not await jobs.finish_repair(fixing,success=True)
    joining = await jobs.claim_ready_sequence()
    assert joining["sequence_repair"]["state"] == "failed"
    assert sequence.input_key(joining,1) == sequence.part_key(joining,1)


async def test_slots_keep_their_own_stories_across_checkpoints(db, app_settings):
    u = await users.create("test@h3.local", "passphrase-1")
    async def story():
        return await jobs.add(u["id"], "demo", mode="t2v", preset="sharp", sequence=True,
                              sequence_style="frame", sequence_plan=[10]*6, seconds=60)
    first, second, third = await story(), await story(), await story()
    gpu = FakeBackend()
    orch = Orchestrator(Config.from_settings(app_settings),gpu,FakeSink(),FakeStorage(),backend_factory=FakeBackend)
    a = orch.slots[0]
    a.status = PodStatus(state="ready")
    await orch._dispatch()
    assert list(orch._inflight) == [first]
    await orch._dispatch()
    assert len(gpu.submitted) == 1
    b = orch._new_slot()
    b.status = PodStatus(state="ready")
    await orch._dispatch()
    assert b.story == second and a.story == first
    assert orch.rendering_slot(first) == a.number
    assert orch.rendering_slot(second) == b.number
    assert orch.rendering_slot(third) is None
    for jid,slot in [(first,a),(second,b)]:
        orch._forget(jid)
        await jobs.update(jid,status="queued")
    await jobs.update(third,queue_pos=-1)
    orch.slots.reverse()
    async with connection() as conn:
        await conn.execute("SELECT id FROM jobs WHERE id=%s FOR UPDATE", (first,))
        await orch._dispatch()
        assert a.story == first and orch._placed == {second:b}
        assert (await jobs.get_any(third))["status"] == "queued"
        await conn.rollback()
    await orch._dispatch()
    assert orch._placed == {first:a, second:b}
    assert (await jobs.get_any(third))["status"] == "queued"
    orch._forget(second)
    await jobs.update(second,status="cancelled")
    await orch._dispatch()
    assert orch._placed == {first:a, third:b}


@requires_media
async def test_one_pod_finishes_every_take_before_switching_to_next_story(db, app_settings, tmp_path, s3):
    u = await users.create("pod@h3.local", "passphrase-1")
    async def enqueue():
        return await jobs.add(u["id"], "a yellow kite", mode="t2v", preset="sharp",
                              sequence=True, sequence_style="frame", sequence_plan=[8]*3, seconds=24)
    first, second = await enqueue(), await enqueue()
    gpu = MediaBackend(tmp_path)
    orch = Orchestrator(Config.from_settings(app_settings), gpu, ObjectSink(s3), s3)
    await orch.start(run_loop=False)
    try:
        await orch.set_policy("auto")
        await orch._tick()
        await jobs.update(second, queue_pos=-1)
        for _ in range(6):
            assert len(orch._inflight) == 1
            await orch._tick()
            assert not gpu.submitted[-1].get("error"), gpu.submitted[-1].get("error")
        assert [(r["id"],r["sequence_done"]) for r in gpu.submitted] == [
            (jid,i) for jid in (first,second) for i in range(3)]
        for jid in (first,second):
            assert (await jobs.get_any(jid))["status"] == "done"
    finally:
        await orch.stop()
