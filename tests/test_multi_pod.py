"""Several pods at once: one per clip waiting up to the admin's number, each
closing on its own when idle, and one money ceiling over all of them."""
from __future__ import annotations

import asyncio
import itertools
import time

import pytest
import pytest_asyncio

from app import estimate, orchestrator
from app.backends import PodStatus
from app.backends.runpod_pod import RunpodBackend
from app.config import Config
from app.orchestrator import MAX_PODS, Orchestrator
from app.store import jobs, kv, runs, users
from tests.conftest import sign_in
from tests.fakes import FakeBackend, FakeSink, FakeStorage

_ids = itertools.count(1)


class PodBackend(FakeBackend):
    """A fake with its own pod id, so pods can be told apart."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.pod_id = f"pod-{next(_ids)}"

    async def status(self) -> PodStatus:
        return PodStatus(state="ready" if self.up else "off", pod_id=self.pod_id)

    async def ensure_ready(self, on_status=None) -> PodStatus:
        self.up = True
        return PodStatus(state="ready", pod_id=self.pod_id, endpoint="http://fake")


class WedgedBackend(PodBackend):
    """A pod that is created, bills, and never answers - the real failure mode."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.ensure_calls = 0

    async def ensure_ready(self, on_status=None) -> PodStatus:
        self.ensure_calls += 1
        self.up = True          # rented from the moment it is created
        if on_status is not None:
            on_status(PodStatus(state="booting", pod_id=self.pod_id,
                                detail="starting up (no status yet)"))
        raise TimeoutError("pod not ready after 35 min")


class Factory:
    def __init__(self, cls: type[PodBackend] = PodBackend, **kw) -> None:
        self.cls = cls
        self.kw = kw
        self.made: list[PodBackend] = []

    def __call__(self) -> PodBackend:
        b = self.cls(**self.kw)
        self.made.append(b)
        return b


_started: list[Orchestrator] = []


@pytest_asyncio.fixture(autouse=True)
async def _stop_leftovers(db):
    # Depends on `db` so it runs before the pool closes.
    yield
    while _started:
        o = _started.pop()
        if o._lock_conn is not None:
            await o.stop()


async def _orch(app_settings, factory: Factory) -> Orchestrator:
    o = Orchestrator(Config.from_settings(app_settings), factory(), FakeSink(),
                     FakeStorage(), backend_factory=factory)
    await o.start(run_loop=False)
    _started.append(o)
    await o.set_policy("auto")
    return o


async def _statuses(ids: list[str]) -> list[str]:
    return [(await jobs.get_any(j))["status"] for j in ids]


async def _ticks(o: Orchestrator, n: int) -> None:
    for _ in range(n):
        await o._tick()
        # Let pods booting in the background finish.
        for _ in range(5):
            await asyncio.sleep(0)


@pytest.fixture
def long_boot(monkeypatch):
    """A boot estimated at forever. The admin's number must win regardless."""
    monkeypatch.setattr(estimate, "startup_minutes", lambda cfg=None: 1e9)


async def _queue(n: int, prompt: str = "clip") -> list[str]:
    u = await users.create(f"{prompt}{next(_ids)}@h3.local", "passphrase-1")
    return [await jobs.add(u["id"], f"{prompt} {i}") for i in range(n)]


async def test_one_pod_unless_the_admin_asks_for_more(db, app_settings):
    factory = Factory(poll_state="running")
    await _queue(8)
    o = await _orch(app_settings, factory)
    await _ticks(o, 6)
    assert len(o.slots) == 1
    assert sum(b.up for b in factory.made) == 1


async def test_a_long_queue_brings_up_more_pods_up_to_the_limit(db, app_settings):
    factory = Factory(poll_state="running")
    ids = await _queue(8)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(3)
    await _ticks(o, 8)
    assert len(o.slots) == 3
    assert sum(b.up for b in factory.made) == 3
    # One clip per pod, each on a different card.
    assert sorted(len(b.submitted) for b in factory.made) == [1, 1, 1]
    assert (await _statuses(ids)).count("running") == 3
    assert len(await runs.recent()) == 3


async def test_the_number_the_admin_picks_starts_however_long_a_boot_looks(
        db, app_settings, long_boot):
    """18 clips and five GPUs allowed: five start.

    On 2026-10-06 exactly this started one, whatever the admin did. A GPU used
    to be added only while the list would outlast its boot, the boot estimate
    had become 59 minutes, and eighteen short clips are about 45 minutes of work.
    """
    factory = Factory(poll_state="running")
    await _queue(18)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(5)
    await _ticks(o, 2)
    assert sum(b.up for b in factory.made) == 5


async def test_no_new_gpu_for_fewer_clips_than_gpus_already_up(db, app_settings):
    """The last clips of a list go to whichever GPU frees first, not to a new boot."""
    factory = Factory(poll_state="running")
    await _queue(3)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(2)
    await _ticks(o, 3)
    assert sum(b.up for b in factory.made) == 2         # two rendering, one waiting
    await o.set_max_pods(5)
    await _ticks(o, 2)
    assert sum(b.up for b in factory.made) == 2


async def test_a_pod_deleted_outside_the_app_closes_its_session_with_its_cost(
        db, app_settings):
    """On 2026-10-05 three pods were deleted from the RunPod console after their
    batch. Their rows stayed open for twelve hours at $0.00, and the session they
    kept alive tripped the six-hour limit on the next clip, turning the GPUs off."""
    factory = Factory()
    ids = await _queue(2)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(2)
    for _ in range(10):
        await _ticks(o, 1)
        if set(await _statuses(ids)) == {"done"}:
            break
    assert len(factory.made) == 2 and set(await _statuses(ids)) == {"done"}
    for b in factory.made:
        b.cost = 2.5            # what each one billed before it went
        b.up = False            # gone from the account
    await _ticks(o, 1)
    rows = await runs.recent()
    assert all(r["ended_at"] is not None for r in rows)
    assert sorted(r["cost_estimate"] for r in rows) == [2.5, 2.5]
    assert o._session_started is None


async def test_more_pods_render_the_queue_in_fewer_ticks(db, app_settings):
    factory = Factory()
    ids = await _queue(6)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(3)
    for tick in range(1, 20):
        await _ticks(o, 1)
        if set(await _statuses(ids)) == {"done"}:
            break
    assert tick <= 5
    assert sum(len(b.submitted) for b in factory.made) == 6


async def test_an_idle_extra_pod_closes_while_another_keeps_rendering(
        db, app_settings):
    factory = Factory(poll_state="running")
    await _queue(2)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(2)
    await _ticks(o, 4)
    assert len(o.slots) == 2
    first, second = o.slots
    # The second pod's clip finishes; nothing else is waiting.
    second.backend.poll_state = "done"
    await _ticks(o, 1)
    assert not o._placed or all(s is first for s in o._placed.values())
    second.last_busy = time.time() - 3600
    await _ticks(o, 1)
    assert second.backend.up is False and second.backend.shutdowns == 1
    assert first.backend.up is True
    assert o.slots == [first]
    stopped = [r for r in await runs.recent() if r["status"] == "stopped"]
    assert len(stopped) == 1 and "idle" in stopped[0]["note"]


async def test_the_budget_covers_every_pod_together(db, app_settings):
    factory = Factory(poll_state="running")
    await _queue(4)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(2)
    await _ticks(o, 3)
    assert len(o.slots) == 2
    # $5 each is under an $8 limit per pod, over it together.
    o.cfg.budget.session_limit_usd = 8.0
    for slot in o.slots:
        slot.backend.cost = 5.0
    await _ticks(o, 1)
    assert await o.policy() == "off"
    assert all(not b.up for b in factory.made)
    assert (await jobs.counts_all())["running"] == 0


async def test_policy_off_stops_every_pod_and_requeues(db, app_settings):
    factory = Factory(poll_state="running")
    ids = await _queue(3)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(3)
    await _ticks(o, 5)
    assert sum(b.up for b in factory.made) == 3
    await o.set_policy("off")
    await _ticks(o, 1)
    assert all(not b.up for b in factory.made)
    assert set(await _statuses(ids)) == {"queued"}
    assert o._inflight == {} and len(o.slots) == 1


class StopRefused(PodBackend):
    """RunPod answering the first DELETE with 429, as it did on 2026-11-05."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.refusals = 1

    async def shutdown(self) -> None:
        if self.refusals:
            self.refusals -= 1
            raise RuntimeError("RunPod DELETE /pods -> 429: rate limit exceeded")
        await super().shutdown()


async def test_a_stop_that_fails_keeps_the_gpu_and_asks_again(db, app_settings):
    factory = Factory(StopRefused, poll_state="running")
    await _queue(2)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(2)
    await _ticks(o, 5)
    assert sum(b.up for b in factory.made) == 2
    await o.set_policy("off")
    with pytest.raises(RuntimeError):
        await o._tick()
    assert all(b.up for b in factory.made) and len(o.slots) == 2   # nothing forgotten
    await _ticks(o, 1)
    assert not any(b.up for b in factory.made)


class LeftRunning(PodBackend):
    """Finds the pod a previous process left up, once."""
    strays: list[str] = []

    async def adopt_existing(self):
        if not LeftRunning.strays:
            return None
        self.pod_id, self.up = LeftRunning.strays.pop(), True
        return self.pod_id


async def test_with_the_policy_off_a_restart_leaves_running_pods_for_later(db, app_settings):
    """Adopting and then tearing down would kill pods the admin means to reuse."""
    LeftRunning.strays = ["pod-left-running"]
    factory = Factory(LeftRunning)
    o = Orchestrator(Config.from_settings(app_settings), factory(), FakeSink(),
                     FakeStorage(), backend_factory=factory)
    await o.start(run_loop=False)
    _started.append(o)
    await o.set_policy("off")
    await _ticks(o, 2)
    assert LeftRunning.strays == ["pod-left-running"]
    await o.set_policy("auto")
    await _ticks(o, 1)
    assert LeftRunning.strays == [] and any(b.up for b in factory.made)


class LeftBooting(LeftRunning):
    """A pod handed over mid-download: rented, but not serving yet."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.serving = False

    async def status(self) -> PodStatus:
        if not self.up:
            return PodStatus(state="off", pod_id=self.pod_id)
        return PodStatus(state="ready" if self.serving else "booting", pod_id=self.pod_id)

    async def ensure_ready(self, on_status=None) -> PodStatus:
        self.serving = True
        return await super().ensure_ready(on_status)


async def test_a_pod_handed_over_mid_boot_is_seen_up_with_nothing_queued(db, app_settings):
    """With the queue empty no pass asks for capacity, so this boot is the only
    thing that would ever time out a pod that never serves after its download."""
    LeftRunning.strays = ["pod-mid-boot"]
    factory = Factory(LeftBooting)
    o = await _orch(app_settings, factory)
    await _ticks(o, 2)
    assert LeftRunning.strays == []
    assert [b.serving for b in factory.made if b.up] == [True]


class SlowPod(PodBackend):
    """A pod whose boot takes as long as the test says."""

    def __init__(self, release: asyncio.Event, **kw) -> None:
        super().__init__(**kw)
        self.release = release
        self.boots = 0

    async def ensure_ready(self, on_status=None) -> PodStatus:
        self.boots += 1
        await self.release.wait()
        return await super().ensure_ready(on_status)


async def test_every_wanted_pod_starts_together(db, app_settings):
    """Pods boot side by side, not one after another."""
    release = asyncio.Event()
    made: list[SlowPod] = []

    def factory():
        made.append(SlowPod(release, poll_state="running"))
        return made[-1]

    await _queue(10)
    o = Orchestrator(Config.from_settings(app_settings), factory(), FakeSink(),
                     FakeStorage(), backend_factory=factory)
    await o.start(run_loop=False)
    _started.append(o)
    await o.set_policy("auto")
    await o.set_max_pods(4)
    await asyncio.wait_for(o._tick(), timeout=10)     # must not wait for a boot
    await asyncio.sleep(0.05)
    assert [b.boots for b in made] == [1, 1, 1, 1]
    release.set()
    await _ticks(o, 2)
    assert sum(b.up for b in made) == 4
    assert sorted(len(b.submitted) for b in made) == [1, 1, 1, 1]


async def test_raising_the_limit_while_the_first_pod_boots_starts_more_at_once(
        db, app_settings):
    """The admin's change counts immediately, not after a 15-minute boot."""
    release = asyncio.Event()
    made: list[SlowPod] = []

    def factory():
        made.append(SlowPod(release, poll_state="running"))
        return made[-1]

    await _queue(10)
    o = Orchestrator(Config.from_settings(app_settings), factory(), FakeSink(),
                     FakeStorage(), backend_factory=factory)
    await o.start(run_loop=False)
    _started.append(o)
    await o.set_policy("auto")
    await asyncio.wait_for(o._tick(), timeout=10)
    assert [b.boots for b in made] == [1]
    await o.set_max_pods(3)
    await asyncio.wait_for(o._tick(), timeout=10)
    await asyncio.sleep(0.05)
    assert [b.boots for b in made] == [1, 1, 1]
    release.set()


class FailsToStart(PodBackend):
    async def ensure_ready(self, on_status=None):
        raise RuntimeError("no capacity for any card just now")


async def test_one_pod_failing_to_start_does_not_hold_up_the_others(
        db, app_settings):
    made: list[PodBackend] = []

    def factory():
        b = PodBackend(poll_state="running") if not made else FailsToStart()
        made.append(b)
        return b

    ids = await _queue(3)
    o = Orchestrator(Config.from_settings(app_settings), factory(), FakeSink(),
                     FakeStorage(), backend_factory=factory)
    await o.start(run_loop=False)
    _started.append(o)
    await o.set_policy("auto")
    await o.set_max_pods(3)
    await _ticks(o, 4)
    assert made[0].up is True
    assert len(made) >= 2 and not any(b.up for b in made[1:])
    assert any(r["status"] == "error" for r in await runs.recent())
    assert "running" in await _statuses(ids)


async def test_the_admin_snapshot_lists_every_pod(db, app_settings):
    factory = Factory(poll_state="running")
    await _queue(4)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(2)
    await _ticks(o, 3)
    snap = await o.snapshot()
    assert snap["max_pods"] == 2 and snap["max_pods_allowed"] == MAX_PODS
    assert [p["number"] for p in snap["pods"]] == [1, 2]
    assert {p["pod_id"] for p in snap["pods"]} == {b.pod_id for b in factory.made}
    assert all(p["rendering"] == 1 for p in snap["pods"])
    u = await users.create("look@h3.local", "passphrase-1")
    mine = await o.snapshot_for(u["id"])
    assert mine["pod"]["ready"] == 2
    assert "pod-" not in str(mine)


async def test_the_number_of_pods_is_bounded(db, app_settings):
    o = await _orch(app_settings, Factory())
    for bad in (0, MAX_PODS + 1):
        with pytest.raises(ValueError):
            await o.set_max_pods(bad)
    await kv.set("max_pods", "99")
    assert await o.max_pods() == MAX_PODS
    await kv.set("max_pods", "nonsense")
    assert await o.max_pods() == 1


async def test_without_a_factory_there_is_only_ever_one_pod(db, app_settings):
    await _queue(5)
    o = Orchestrator(Config.from_settings(app_settings), PodBackend(poll_state="running"),
                     FakeSink(), FakeStorage())
    await o.start(run_loop=False)
    _started.append(o)
    await o.set_policy("auto")
    await kv.set("max_pods", "4")
    await _ticks(o, 5)
    assert len(o.slots) == 1 and await o.max_pods() == 1


async def test_max_pods_route(client, db):
    await sign_in(client, "boss@h3.local", role="admin")
    assert (await client.post("/api/admin/max-pods", json={"max_pods": 0})).status_code == 400
    too_many = {"max_pods": MAX_PODS + 1}
    assert (await client.post("/api/admin/max-pods", json=too_many)).status_code == 400
    r = await client.post("/api/admin/max-pods", json={"max_pods": 3})
    assert r.status_code == 200
    assert await kv.get("max_pods") == "3"


async def test_max_pods_route_is_admin_only(client, db):
    await sign_in(client, "u@h3.local", role="user")
    r = await client.post("/api/admin/max-pods", json={"max_pods": 3})
    assert r.status_code == 403


# ---- RunPod: two backends in one process never share a pod ----

def _runpod(claimed: set[str]) -> RunpodBackend:
    return RunpodBackend(Config(), claimed=claimed)


async def test_sibling_backends_adopt_different_pods():
    claimed: set[str] = set()
    listing = {"pods": [
        {"id": "p-a", "name": "h3studio-1-aaaaaa", "status": "RUNNING", "cost": 0.69},
        {"id": "p-b", "name": "h3studio-2-bbbbbb", "status": "RUNNING", "cost": 0.69},
    ]}
    backends = [_runpod(claimed) for _ in range(3)]
    for b in backends:
        async def fake_api(method, path, **kw):
            return listing
        b._api = fake_api                # type: ignore[method-assign]
    assert await backends[0].adopt_existing() == "p-a"
    assert await backends[1].adopt_existing() == "p-b"
    assert await backends[2].adopt_existing() is None
    assert claimed == {"p-a", "p-b"}
    for b in backends:
        await b.aclose()


async def test_a_released_pod_can_be_adopted_again():
    claimed: set[str] = set()
    b = _runpod(claimed)
    b._pod_id = "p-a"
    assert claimed == {"p-a"}
    b._pod_id = None
    assert claimed == set()
    await b.aclose()


# ---- the estimate knows about the extra pods ----

def test_the_estimate_shares_the_rendering_between_pods():
    cfg = Config()
    preset = cfg.generation.preset("final")
    one = estimate.estimate_batch("NVIDIA GeForce RTX 5090", 10, preset, 10, cfg)
    five = estimate.estimate_batch("NVIDIA GeForce RTX 5090", 10, preset, 10, cfg,
                                   max_pods=5)
    assert one["pods"] == 1 and five["pods"] == 5
    assert five["total_minutes"] < one["total_minutes"]
    # Faster, but every extra pod pays its own boot.
    assert five["cost_usd"] > one["cost_usd"]


def test_the_estimate_counts_the_pods_the_orchestrator_starts():
    """One per clip, up to the admin's number - the same rule the queue scales by."""
    cfg = Config()
    preset = cfg.generation.preset("turbo")
    gpu = "NVIDIA GeForce RTX 5090"
    assert estimate.estimate_batch(gpu, 1, preset, 8, cfg, max_pods=5)["pods"] == 1
    assert estimate.estimate_batch(gpu, 3, preset, 8, cfg, max_pods=5)["pods"] == 3
    assert estimate.estimate_batch(gpu, 18, preset, 8, cfg, max_pods=5)["pods"] == 5


# ---- a start that fails must not leave the GPU running ----


async def test_a_pod_that_never_starts_is_shut_down(db, app_settings):
    """The leak: a boot that times out used to leave the pod billing.

    The slot kept the pod id and the state it was last seen in, so the planner
    counted it among the pods already on their way up and the retry waited on
    that same dead pod for another boot timeout - for hours, at the full hourly
    rate, while the admin page showed it "booting".
    """
    factory = Factory(WedgedBackend)
    await _queue(1)
    o = await _orch(app_settings, factory)
    await _ticks(o, 2)

    assert factory.made, "a pod was created"
    assert all(b.shutdowns == 1 for b in factory.made)
    assert not any(b.up for b in factory.made)


async def test_every_failed_start_is_followed_by_letting_the_pod_go(
        db, app_settings, monkeypatch):
    """So a retry is a fresh pod rather than another wait on the dead one."""
    import app.orchestrator as orch_mod
    monkeypatch.setattr(orch_mod, "POD_RETRY_SECONDS", 0)
    factory = Factory(WedgedBackend)
    await _queue(1)
    o = await _orch(app_settings, factory)
    await _ticks(o, 3)

    backend = factory.made[0]
    assert backend.ensure_calls >= 2
    assert backend.shutdowns == backend.ensure_calls


async def test_a_failed_start_still_counts_against_the_budget(db, app_settings):
    """A pod that never rendered was still rented, and the ceiling must see it."""
    factory = Factory(WedgedBackend)
    await _queue(1)
    o = await _orch(app_settings, factory)
    factory.made[0].cost = 0.5
    await _ticks(o, 2)

    assert (await o.snapshot())["session"]["cost_usd"] >= 0.5


# ---- stopping one GPU by hand ----


async def test_one_gpu_can_be_stopped_on_its_own(db, app_settings):
    factory = Factory(poll_state="running")
    ids = await _queue(6)
    o = await _orch(app_settings, factory)
    await o.set_max_pods(3)
    await _ticks(o, 8)
    assert len(o.slots) == 3

    stopped = o.slots[1]
    backend = stopped.backend
    await o.stop_pod(stopped.number)

    assert backend.shutdowns == 1
    # The other two are left alone, still rendering.
    assert [b.shutdowns for b in factory.made if b is not backend] == [0, 0]
    assert (await _statuses(ids)).count("running") == 2
    # Its clip is waiting again, not stuck as running on a pod that is gone.
    assert (await _statuses(ids)).count("queued") == 4


async def test_stopping_a_gpu_that_is_not_running_is_refused(db, app_settings):
    factory = Factory()
    o = await _orch(app_settings, factory)
    with pytest.raises(LookupError):
        await o.stop_pod(9)


class CrashingPod(PodBackend):
    """ComfyUI can die on it, and then the pod says so itself."""

    def __init__(self, free: asyncio.Event, **kw) -> None:
        super().__init__(poll_state="running", **kw)
        self.free = free        # no card is free until it is set
        self.crashed = False

    async def status(self) -> PodStatus:
        if self.up and self.crashed:
            return PodStatus(state="error", pod_id=self.pod_id,
                             detail="FAILED: ComfyUI crashed")
        return await super().status()

    async def ensure_ready(self, on_status=None) -> PodStatus:
        await self.free.wait()
        return await super().ensure_ready(on_status)


@pytest.fixture
def crash(app_settings, monkeypatch):
    """One pod rendering one clip, just as its ComfyUI dies."""
    monkeypatch.setattr(orchestrator, "BOOT_WAIT_SECONDS", 0.05)
    return lambda: _crashed_mid_render(app_settings)


async def _crashed_mid_render(app_settings) -> tuple[Orchestrator, list[CrashingPod], str,
                                                     asyncio.Event]:
    free = asyncio.Event()
    free.set()
    made: list[CrashingPod] = []

    def factory():
        made.append(CrashingPod(free))
        return made[-1]

    [clip] = await _queue(1)
    o = await _orch(app_settings, factory)      # type: ignore[arg-type]
    await _ticks(o, 2)
    assert [j["id"] for j in made[0].submitted] == [clip]
    free.clear()
    made[0].crashed = True
    return o, made, clip, free


async def test_a_crashed_pod_goes_only_once_its_replacement_is_rented(db, crash):
    """RunPod gives a card that was just returned to the next caller. On 2026-12-25
    that was this app, and the same crash came back pod after pod."""
    o, made, clip, free = await crash()
    await _ticks(o, 3)
    assert await _statuses([clip]) == ["queued"]       # not held up by the dead pod
    assert len(made) == 2 and made[0].shutdowns == 0   # still ours: nobody can hand it back

    free.set()
    await _ticks(o, 3)
    assert made[0].shutdowns == 1 and made[1].up
    assert [j["id"] for j in made[1].submitted] == [clip]
    assert len(o.slots) == 2 and await o.max_pods() == 1


async def test_a_crashed_pod_is_not_kept_for_ever_when_no_card_is_free(
        db, crash, monkeypatch):
    monkeypatch.setattr(orchestrator, "CRASHED_HOLD_SECONDS", 0)
    o, made, _, _ = await crash()
    await _ticks(o, 1)
    assert made[0].shutdowns == 1


async def test_a_crashed_pod_nobody_needs_any_more_is_closed(db, crash):
    """With nothing left to render no pass asks for capacity, and it would bill on."""
    o, made, clip, _ = await crash()
    await jobs.update(clip, status="cancelled")
    await _ticks(o, 2)
    assert made[0].shutdowns == 1 and len(made) == 1


async def test_a_clip_that_crashes_every_gpu_is_not_retried_for_ever(db, crash):
    o, made, clip, free = await crash()
    free.set()
    for _ in range(12):
        for pod in made:
            pod.crashed = bool(pod.submitted)
        await _ticks(o, 1)
    assert await _statuses([clip]) == ["failed"]
    assert sum(len(b.submitted) for b in made) == 3
    assert not any(b.up for b in made)
