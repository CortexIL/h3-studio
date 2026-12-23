"""No credentials or external requests, including when run on a configured machine."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app import sequence_check as check
from app.backends.runpod_pod import RunpodError
from app.workflows import build_workflow


async def fake_account(monkeypatch, change=None):
    pod = check.SinglePod("fake")
    other = {"id": "untouched", "name": "h3studio-1234"}
    account = [other]
    called = []

    async def api(method, path, **kw):
        called.append((method, path))
        if (method, path) == ("GET", "/pods"):
            return {"pods": account}
        if (method, path) == ("POST", "/pods"):
            req = kw["json"]
            assert req["gpu"]["id"] == check.GPU
            assert req["gpu"]["count"] == 1
            assert req["cloud"] == "SECURE"
            assert req["name"] != other["name"]
            assert not req["name"].startswith("h3studio-")
            delta = datetime.fromisoformat(req["stopAt"]) - datetime.now(timezone.utc)
            assert 0 < delta.total_seconds() <= check.MAX_SECONDS
            reply = {**req, "id": "test5090", "cost": 1.39}
            if change:
                reply.update(change)
            account.append(reply)
            if change and change.get("lost"):
                raise TimeoutError("lost response")
            return reply
        assert path == "/pods/test5090"
        if len(account) < 2:
            err = RunpodError("gone")
            err.status = 404
            raise err
        if method == "DELETE":
            account.pop()
            return {}
        assert method == "GET"
        return account[-1]

    monkeypatch.setattr(pod, "_api", api)
    monkeypatch.setattr(check.asyncio, "sleep", AsyncMock())
    return pod, account, called


@pytest.mark.parametrize("change", [
    None, {"cost": 3.0}, {"stopAt": None}, {"gpu": {"id": "PRO 6000"}}, {"lost": True},
])
async def test_single_gpu_and_safe_teardown(monkeypatch, change):
    pod, account, calls = await fake_account(monkeypatch, change)
    try:
        assert await pod.adopt_existing() is None
        if change:
            with pytest.raises((check.CheckFailure, TimeoutError)):
                await pod._create()
        else:
            await pod._create()
            with pytest.raises(check.CheckFailure):
                await pod._create()
        await pod.release()
        assert [x["id"] for x in account] == ["untouched"]
        assert calls.count(("POST", "/pods")) == 1
        assert calls.count(("DELETE", "/pods/test5090")) == 1
        assert calls[-1] == ("GET", "/pods")
    finally:
        await pod.aclose()


async def test_failure_still_removes_test_pod(monkeypatch, tmp_path):
    pod, account, calls = await fake_account(monkeypatch)
    monkeypatch.setattr(check, "SinglePod", lambda key: pod)

    async def broken_render(backend, job, store):
        await backend._create()
        first = await check.sequence.prepare(job, store, backend)
        assert build_workflow(first, backend.cfg)
        raise RuntimeError("render failed")

    monkeypatch.setattr(check, "render", broken_render)
    with pytest.raises(RuntimeError, match="render failed"):
        await check.run("fake", tmp_path)
    assert len(account) == 1 and account[0]["id"] == "untouched"
    assert calls.count(("DELETE", "/pods/test5090")) == 1

@pytest.mark.parametrize(("status", "detail", "retry"), [
    (400, "No instances currently available", True),
    (400, "Invalid disk", False),
    (500, "no available hosts", False),
    (403, "Permission denied", False),
])
def test_only_explicit_capacity_rejections_are_retried(status, detail, retry):
    error = RunpodError("failed")
    error.status, error.body = status, detail
    assert check.capacity_refusal(error) is retry


async def test_capacity_wait_keeps_same_name_and_expiry(monkeypatch):
    pod, account, calls = await fake_account(monkeypatch)
    api = pod._api
    attempts = []

    async def initially_full(method, path, **kw):
        if method == "POST":
            attempts.append((kw["json"]["name"], kw["json"]["stopAt"]))
            if len(attempts) == 1:
                error = RunpodError("not available")
                error.status, error.body = 400, "No instances currently available"
                raise error
        return await api(method, path, **kw)

    monkeypatch.setattr(pod, "_api", initially_full)
    try:
        await pod._create()
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        await pod.release()
        assert len(account) == 1 and account[0]["id"] == "untouched"
        assert calls.count(("DELETE", "/pods/test5090")) == 1
    finally:
        await pod.aclose()


def test_real_comfy_inputs_for_both_continuity_guides():
    from app.smoketest import OBJECT_INFO
    from app.workflows import validate_graph
    import json

    info = json.loads(OBJECT_INFO.read_text(encoding="utf8"))
    job = dict(check.sample(), mode="extend", seconds=5, ref_images=["tail.mp4"],
               keyframes=[{"at": 22/24, "name": "anchor.png"}])
    graph = build_workflow(job, check.Config())
    assert validate_graph(graph, info) == []
    math = next(n["inputs"] for n in graph.values() if n["class_type"] == "ComfyMathExpression")
    math["values.typo"] = math.pop("values.a")
    errors = validate_graph(graph, info)
    assert any("values.typo" in e for e in errors)
    assert any("too few" in e for e in errors)
