"""Everything one person controls on everyone's behalf.

Separate routes rather than a role branch inside the normal ones: there is no
path here that a non-admin can reach at all, so there is no branch to get wrong.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from .. import auth, prompting
from ..auth import require_admin
from ..backends.runpod_pod import API as RUNPOD_API
from ..store import jobs as jobs_store
from ..store import kv, runs, users
from .shapes import public_user

router = APIRouter(prefix="/api/admin", tags=["admin"],
                   dependencies=[Depends(require_admin)])

MAX_BUDGET_USD = 1000.0

# Someone counts as here if they were served something this recently. The client
# polls every three seconds while its window has focus, so a minute and a half
# of silence is a closed tab, a hidden one, or an empty chair.
HERE_WINDOW_SECONDS = 90.0


class NewUser(BaseModel):
    email: str
    password: str
    role: str = "user"


class UserPatch(BaseModel):
    is_active: bool | None = None
    password: str | None = None
    role: str | None = None
    is_developer: bool | None = None


class PolicyBody(BaseModel):
    policy: str


class KeyBody(BaseModel):
    key: str


class BudgetBody(BaseModel):
    session_limit_usd: float


@router.get("/users")
async def list_users() -> dict[str, Any]:
    usage = await jobs_store.usage_by_user()
    rows = await users.list_all()
    return {"users": [public_user(u) | {"usage": usage.get(u["id"], jobs_store.empty_usage())}
                      for u in rows]}


@router.post("/users")
async def create_user(body: NewUser) -> dict[str, Any]:
    try:
        return public_user(await users.create(body.email, body.password, role=body.role))
    except users.EmailTaken as e:
        raise HTTPException(400, str(e))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.patch("/users/{user_id}")
async def patch_user(user_id: str, body: UserPatch, response: Response,
                     admin: dict = Depends(require_admin)) -> dict[str, Any]:
    target = await users.by_id(user_id)
    if target is None:
        raise HTTPException(404, "no such user")
    # Locking the last admin out of their own instance needs a database console
    # to undo, so refuse the two obvious ways of doing it to yourself.
    is_self = str(target["id"]) == str(admin["id"])
    if is_self and body.is_active is False:
        raise HTTPException(400, "you cannot disable your own account")
    if is_self and body.role is not None and body.role != "admin":
        raise HTTPException(400, "you cannot remove your own admin role")

    if body.is_active is not None:
        await users.set_active(user_id, body.is_active)
    try:
        if body.password is not None:
            await users.set_password(user_id, body.password)
            if is_self:
                # The reset bumped token_version; without a fresh cookie the
                # admin would sign themselves out by resetting their own password.
                response_cookie = auth.issue(await users.by_id(user_id))
                auth.set_cookie(response, response_cookie)
        if body.role is not None:
            await users.set_role(user_id, body.role)
        if body.is_developer is not None:
            await users.set_developer(user_id, body.is_developer)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return public_user(await users.by_id(user_id))


@router.get("/jobs")
async def all_jobs() -> dict[str, Any]:
    return {"jobs": await jobs_store.list_all()}


@router.get("/status")
async def admin_status(request: Request) -> dict[str, Any]:
    return await request.app.state.orch.snapshot()


def _ago(value: datetime | None, now: float) -> float | None:
    """Seconds since a stored moment, measured on the server.

    Durations are worked out here rather than in the browser deliberately: this
    view is entirely about how long something has been true, and a laptop whose
    clock is a few minutes out would otherwise report it confidently wrong.
    """
    return None if value is None else max(0.0, now - value.timestamp())


@router.get("/activity")
async def activity(request: Request) -> dict[str, Any]:
    """Who is on the app, for how long, and whether the GPUs are up for them.

    One call rather than three, because no single number answers the question it
    exists for. A GPU that is up is only an accident if nothing is queued *and*
    nobody is here, and reading those from separate polls means reading them at
    separate moments and comparing two different instants.
    """
    snap = await request.app.state.orch.snapshot()
    rows = await users.list_all()
    demand = await jobs_store.demand_by_user()
    finished = await jobs_store.last_finished_at()
    now = time.time()

    people = []
    for row in rows:
        seen = _ago(row["last_seen_at"], now)
        here = seen is not None and seen <= HERE_WINDOW_SECONDS
        started = row["active_since"]
        if started is None:
            using_for = None
        elif here:
            using_for = max(0.0, now - started.timestamp())
        else:
            # They have gone. The stretch ended when they were last seen, so
            # report how long it lasted instead of letting it count up forever.
            using_for = max(0.0, row["last_seen_at"].timestamp() - started.timestamp())
        mine = demand.get(row["id"], {"queued": 0, "running": 0})
        people.append(public_user(row) | {
            "here": here,
            "seen_s_ago": seen,
            "acted_s_ago": _ago(row["last_action_at"], now),
            "using_for_s": using_for,
            "queued": mine["queued"],
            "running": mine["running"],
        })
    # Whoever is here, then whoever was here most recently, then the rest.
    people.sort(key=lambda p: (not p["here"], p["seen_s_ago"] if p["seen_s_ago"] is not None
                               else float("inf")))

    counts = snap["counts"]
    work = counts["queued"] + counts["running"]
    pods_up = sum(1 for p in snap["pods"] if p["state"] != "off")
    return {
        "people": people,
        "here_count": sum(1 for p in people if p["here"]),
        "queued": counts["queued"],
        "running": counts["running"],
        "pods_up": pods_up,
        "pod": snap["pod"],
        "session": snap["session"],
        "policy": snap["policy"],
        # 'off': nothing is being paid for. 'working': the GPUs have something
        # to do. 'idle': they are up with nothing to do - the one this page
        # exists to make obvious, and doubly so when nobody is here either.
        "verdict": "off" if pods_up == 0 else "working" if work else "idle",
        "quiet_for_s": None if finished is None else max(0.0, now - finished),
        "here_window_s": HERE_WINDOW_SECONDS,
    }


@router.post("/policy")
async def set_policy(body: PolicyBody, request: Request) -> dict[str, Any]:
    orch = request.app.state.orch
    try:
        await orch.set_policy(body.policy)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"policy": await orch.policy()}


@router.post("/pods/{number}/stop")
async def stop_pod(number: int, request: Request) -> dict[str, Any]:
    """Stop one GPU by its number.

    Exists because the only other way to get rid of a pod that will not start is
    the policy switch, and that takes down every pod on the account.
    """
    try:
        return {"ok": True, "pod": await request.app.state.orch.stop_pod(number)}
    except LookupError as e:
        raise HTTPException(404, str(e))
    except RuntimeError as e:
        raise HTTPException(409, str(e))


@router.post("/budget")
async def set_budget(body: BudgetBody, request: Request) -> dict[str, Any]:
    if not 0 < body.session_limit_usd <= MAX_BUDGET_USD:
        raise HTTPException(
            400, f"the session limit must be between 0 and {MAX_BUDGET_USD:.0f} USD")
    await kv.set("budget_session_limit_usd", str(body.session_limit_usd))
    request.app.state.cfg.budget.session_limit_usd = body.session_limit_usd
    return {"session_limit_usd": body.session_limit_usd}


class MaxPodsBody(BaseModel):
    max_pods: int


@router.post("/max-pods")
async def set_max_pods(body: MaxPodsBody, request: Request) -> dict[str, Any]:
    """How many GPUs may render at once. The session budget covers all of them."""
    orch = request.app.state.orch
    try:
        await orch.set_max_pods(body.max_pods)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"max_pods": await orch.max_pods()}


class SageBody(BaseModel):
    enabled: bool


@router.post("/sage")
async def set_sage(body: SageBody) -> dict[str, Any]:
    """The experimental faster attention, on or off for every clip from now on."""
    await kv.set("sage_attention", "on" if body.enabled else "off")
    return {"sage": body.enabled}


@router.post("/runpod-key")
async def set_runpod_key(body: KeyBody, request: Request) -> dict[str, Any]:
    """Save the RunPod key, after RunPod agrees it is real.

    A typo saved silently would only surface later as a failed pod start, by
    which point the operator has no idea which of several things went wrong.

    Stored in the database, not a file: a container filesystem does not survive a
    redeploy. Never returned - only its last four characters, which is enough to
    recognise which key is loaded.
    """
    key = body.key.strip()
    if not key:
        raise HTTPException(400, "no key given")
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(f"{RUNPOD_API}/pods",
                            headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as e:
        raise HTTPException(502, f"could not reach RunPod to verify the key: {e}")
    if r.status_code == 401:
        raise HTTPException(400, "RunPod rejected that key. Check you copied all "
                                 "of it, and that its permission level is All.")
    if r.status_code >= 400:
        raise HTTPException(400, f"RunPod returned {r.status_code} for that key")

    await kv.set("runpod_api_key", key)
    request.app.state.cfg.runpod.api_key = key
    return {"ok": True, "hint": key[-4:], "restart_required": True,
            "note": "Key verified and saved. Redeploy or restart to use it - the "
                    "backend is chosen when the process starts."}


@router.get("/key-state")
async def key_state(request: Request) -> dict[str, Any]:
    """Whether a key is loaded, and which one - by its last four characters only."""
    key = request.app.state.cfg.runpod.api_key
    return {"present": bool(key), "hint": key[-4:] if key else ""}


@router.post("/prompt-key")
async def set_prompt_key(body: KeyBody, request: Request) -> dict[str, Any]:
    """Save the prompt helper's key, after the API agrees it is real.

    Same handling as the RunPod key: verified first, kept in the database, never
    returned beyond its last four characters. Takes effect at once - the helper
    reads the key per request, so no restart.
    """
    key = body.key.strip()
    if not key:
        raise HTTPException(400, "no key given")
    try:
        await prompting.verify_key(key)
    except prompting.PromptHelperError as e:
        raise HTTPException(400, str(e))
    await kv.set("anthropic_api_key", key)
    request.app.state.cfg.anthropic_api_key = key
    return {"ok": True, "hint": key[-4:]}


@router.get("/prompt-key-state")
async def prompt_key_state(request: Request) -> dict[str, Any]:
    key = request.app.state.cfg.anthropic_api_key
    return {"present": bool(key), "hint": key[-4:] if key else ""}


@router.post("/hf-key")
async def set_hf_key(body: KeyBody, request: Request) -> dict[str, Any]:
    """Save the HuggingFace token the pods download the weights with.

    Anonymous downloads are rate-limited, and the download is most of a boot.
    Verified with HF first, kept in kv, shown by its last four characters only.
    The next pod to start uses it; no restart.
    """
    key = body.key.strip()
    if not key:
        raise HTTPException(400, "no key given")
    try:
        # IPv4 only: the container has no IPv6 route.
        async with httpx.AsyncClient(
                timeout=20, transport=httpx.AsyncHTTPTransport(local_address="0.0.0.0")) as c:
            r = await c.get("https://huggingface.co/api/whoami-v2",
                            headers={"Authorization": f"Bearer {key}"})
    except httpx.HTTPError as e:
        raise HTTPException(502, f"could not reach HuggingFace to verify the token: {e}")
    if r.status_code == 401:
        raise HTTPException(400, "HuggingFace rejected that token. Check you copied all of it.")
    if r.status_code >= 400:
        raise HTTPException(400, f"HuggingFace returned {r.status_code} for that token")
    await kv.set("hf_token", key)
    request.app.state.cfg.runpod.hf_token = key
    return {"ok": True, "hint": key[-4:]}


@router.get("/hf-key-state")
async def hf_key_state(request: Request) -> dict[str, Any]:
    key = request.app.state.cfg.runpod.hf_token
    return {"present": bool(key), "hint": key[-4:] if key else ""}


@router.get("/runs")
async def recent_runs(request: Request) -> dict[str, Any]:
    rows = await runs.recent()
    # A row's cost is written when its pod stops; until then the pod's own
    # meter is the truth, and the row read $0.00 for the whole session.
    live = {s.run_id: s.cost() for s in request.app.state.orch.slots if s.run_id}
    for r in rows:
        if r["id"] in live:
            r["cost_estimate"] = round(live[r["id"]], 4)
    return {"runs": rows,
            "total_cost_usd": round(await runs.total_cost() + sum(live.values()), 4)}
