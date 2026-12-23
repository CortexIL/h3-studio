"""Opt in with pytest tests/smoke_sequence.py. Requires a disposable test DB.

Exercise real HTTP handlers, the loop, media transcoding and object storage.
The app fixture uses MOCK=true, with a separate assertion before enabling auto.
"""
import asyncio
import time

from app import orchestrator, sequence
from app.backends import mock
from tests.conftest import sign_in


async def test_studio_http_to_full_mp4(client, monkeypatch, tmp_path):
    monkeypatch.setattr(mock, "BOOT_SECONDS", .05)
    monkeypatch.setattr(mock, "SECONDS_PER_OUTPUT_SECOND", .01)
    monkeypatch.setattr(orchestrator, "TICK_SECONDS", .2)
    await sign_in(client)
    orch = client._transport.app.state.orch
    assert orch.backend.name == "mock"
    await orch.set_policy("auto")
    resp = await client.post("/api/jobs", json={
        "sequence": "minute", "prompts": "A red sailboat glides past a lighthouse.",
        "mode": "t2v", "preset": "sharp", "keep_audio": True,
    })
    jid, = resp.json()["created"]
    deadline = time.monotonic() + 180
    progress = set()
    while time.monotonic() < deadline:
        job = (await client.get("/api/jobs/" + jid)).json()
        progress.add(job["sequence_done"])
        if job["status"] in ("failed", "done"):
            break
        await asyncio.sleep(.5)
    assert job["status"] == "done", job
    assert 7 in progress
    result = await client.get(job["video_url"])
    assert result.status_code == 200
    out = tmp_path / "smoke.mp4"
    out.write_bytes(result.content)
    assert sequence._probe(out) == (1440, 1344, 768, True)
