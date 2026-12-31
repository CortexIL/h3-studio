"""Sharp+ in the regular single-clip path, from import to the model input."""
import json

import pytest

from app import batch
from app.config import Config
from app.store import jobs
from app.workflows import build_workflow, frame_count, validate_graph
from tests.conftest import sign_in
from tests.test_batch_routes import _zip


@pytest.mark.parametrize("mode", ["t2v", "i2v"])
@pytest.mark.parametrize("name,requested,expected", [
    ("sharp_plus", 3, 4), ("sharp_plus", 16, 16), ("sharp_plus", 25, 25),
    ("sharp_plus", 26, 25), ("sharp", 25, 15), ("turbo", 25, 15),
    ("balanced", 25, 15), ("final", 25, 15),
])
def test_preset_limit_reaches_the_actual_length_node(mode, name, requested, expected):
    row = dict(prompt="A clockwork bird flies past a window", mode=mode, seconds=requested,
               preset=name, keep_audio=True, width=768, height=1344,
               ref_images=["bird.png"] if mode == "i2v" else [])
    graph = build_workflow(row, Config(), features={"sol", "sol_memory"})
    assert not validate_graph(graph)
    inputs, = [node["inputs"] for node in graph.values()
               if node["class_type"] == "MiniMaxH3ImageToVideo"]
    length = graph[inputs["length"][0]]["inputs"]
    value = graph[length["values.a"][0]]["inputs"]["value"]
    assert value == expected
    assert (inputs["width"], inputs["height"]) == (768, 1344)
    assert any(node["class_type"] == "VAEDecodeAudio" for node in graph.values())
    if expected == 25:
        assert frame_count(value) == 600
    assert ("h3_sol_memory" in graph) == (name == "sharp_plus")


def test_mixed_batch_caps_each_row_after_merging_defaults():
    spec = {"defaults": {"preset": "sharp_plus", "seconds": 27},
            "jobs": ["one", {"prompt": "two", "preset": "sharp"},
                     {"prompt": "three", "seconds": 23}]}
    assert [r["seconds"] for r in batch.parse(json.dumps(spec), ".json")] == [25, 15, 23]


async def test_studio_user_can_queue_edit_and_reuse_a_long_clip(client, db):
    await sign_in(client)
    payload = dict(prompts="A bird lands", preset="sharp_plus", mode="t2v",
                   seconds=25, keep_audio=True, sound="A gust of wind")
    r = await client.post("/api/jobs", json=payload)
    assert r.status_code == 200, r.text
    jid = r.json()["created"][0]
    job = await jobs.get_any(jid)
    assert job["seconds"] == 25 and job["keep_audio"] and job["sound"] == payload["sound"]
    for patch, expected in [({"seconds": 24}, 24), ({"preset": "sharp"}, 15),
                            ({"seconds": 25}, 15), ({"preset": "sharp_plus", "seconds": 30}, 25)]:
        edit = await client.patch(f"/api/jobs/{jid}", json=patch)
        assert edit.status_code == 200, edit.text
        assert (await jobs.get_any(jid))["seconds"] == expected
    await jobs.update(jid, status="done")
    copy = await client.post(f"/api/jobs/{jid}/again")
    assert (await jobs.get_any(copy.json()["job_id"]))["seconds"] == 25
    for preset, maximum in (("sharp_plus", 25), ("sharp", 15)):
        async def quote(n):
            r = await client.post("/api/estimate", json=dict(payload, preset=preset, seconds=n))
            return r.json()["minutes_per_clip"]
        assert await quote(60) == await quote(maximum)


async def test_incompatible_modes_and_partial_edits_fail_before_submission(client, db):
    u = await sign_in(client)
    keys = [f"uploads/{u['id']}/{i}.png" for i in range(2)]
    for mode, refs in [("r2v", keys), ("extend", keys[:1]), ("flf2v", keys), ("i2v", keys)]:
        rejected = await client.post("/api/jobs", json=dict(prompts="p", preset="sharp_plus",
                                                            mode=mode, ref_images=refs))
        assert rejected.status_code == 400 and "Sharp+" in rejected.text
    assert not await jobs.list_for(u["id"])
    jid = await jobs.add(u["id"], "test", mode="flf2v", ref_images=keys, preset="sharp")
    edit = await client.patch(f"/api/jobs/{jid}", json={"preset": "sharp_plus"})
    assert edit.status_code == 400
    assert (await jobs.get_any(jid))["preset"] == "sharp"


async def test_zip_uses_the_same_caps_and_validates_the_whole_batch(client, db):
    u = await sign_in(client)

    async def upload(rows):
        data = _zip({"batch.json": json.dumps(rows).encode()})
        return await client.post("/api/inbox/upload", files={"file": ("b.zip", data, "application/zip")})

    clip = dict(prompt="one", preset="sharp_plus", seconds=25)
    failed = await upload([clip, dict(clip, prompt="two", mode="extend")])
    assert failed.status_code == 400 and not await jobs.list_for(u["id"])
    sent = await upload([clip, dict(clip, prompt="two", preset="balanced")])
    assert sent.status_code == 200 and sent.json()["queued"] == 2
    assert {j["preset"]: j["seconds"] for j in await jobs.list_for(u["id"])} == {
        "sharp_plus": 25, "balanced": 15}
