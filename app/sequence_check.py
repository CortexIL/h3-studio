"""Opt-in paid continuity check. No DB, no shared queue, no reuse of Studio pods.

Run python -m app.sequence_check --live --dialog to enter a temporary key
locally, or omit --dialog for RUNPOD_API_KEY. Never log request bodies.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import math
import os
import re
import secrets
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import sequence
from .backends.runpod_pod import DISK_USD_PER_GB_HOUR, RunpodBackend, RunpodError
from .config import Config
from .storage import LocalStorage

GPU = "NVIDIA GeForce RTX 5090"
MAX_SECONDS = 30 * 60
MAX_USD = 0.75


def note(text):
    print(time.strftime("%H:%M:%S"), text, flush=True)


class CheckFailure(Exception):
    pass


def capacity_refusal(err):
    return err.status == 400 and any(
        token in (err.body or "").lower() for token in (
            "no capacity", "no instances", "no available", "out of stock",
            "no machines", "no gpus", "no longer available",
            "not enough free", "no hosts", "insufficient capacity",
            "no resources", "no matching", "no pods available",
        )
    )


def error_reason(err):
    if capacity_refusal(err):
        return "no matching 5090 capacity"
    reason = (err.body or "").lower()
    for token in ("stopat", "balance", "permission", "image", "gpu", "port",
                  "disk", "ram", "template", "cloud", "queue", "entrypoint"):
        if token in reason:
            return "check " + token
    return "request rejected"


class SinglePod(RunpodBackend):
    """One distinct name. Never adopt, replace or terminate an existing Studio pod."""

    def __init__(self, key):
        cfg = Config()
        cfg.runpod.api_key = key
        cfg.runpod.gpu_preference = [GPU]
        cfg.runpod.cloud_fallback = ""
        super().__init__(cfg)
        self.label = "continuity-check-" + secrets.token_hex(10)
        self.attempted = False
        self.owned = None
        self.hourly = 0.0
        self.started = 0.0

    async def adopt_existing(self):
        return None

    async def _create(self):
        if self.attempted:
            raise CheckFailure("No replacement pod allowed")
        body = self.build_create_body(GPU, "SECURE")
        body["name"] = self.label
        body["ports"] = [p for p in body["ports"] if not p.startswith("22/")]
        # Backstop on the provider as well as the local timeout. No persistent disk.
        now = datetime.now(timezone.utc)
        stop = (now + timedelta(seconds=MAX_SECONDS)).replace(microsecond=0)
        body["stopAt"] = stop.isoformat().replace("+00:00", "Z")
        self.attempted = True
        note(f"Requesting one secure 5090, {self.label}, stopAt {body['stopAt']}")
        for attempt in range(5):
            self.started = time.monotonic()
            try:
                response = await self._api("POST", "/pods", json=body)
                break
            except RunpodError as exc:
                if exc.status in (400, 401, 402, 403, 404, 422, 429):
                    self.attempted = False
                if not capacity_refusal(exc) or attempt == 4:
                    raise
                # Only a definite rejection is safe to repeat. Keep the same
                # stopAt even if no card is free for the first few minutes.
                if await self.listed():
                    self.attempted = True
                    raise CheckFailure("Unexpected matching pod after rejected request")
                note("No 5090 available under these requirements. Retrying in 35s")
                await asyncio.sleep(35)
                self.attempted = True
        self.owned = response["id"]
        self._pod_id = self.owned
        self._started_at = time.time()
        pod = await self._api("GET", f"/pods/{self.owned}")
        if pod.get("name") != self.label or self._gpu_from(pod) != GPU:
            raise CheckFailure("Provider did not confirm expected pod and GPU")
        if int(pod["gpu"].get("count", 1)) != 1:
            raise CheckFailure("Unexpected number of GPUs")
        expiry = pod.get("stopAt") or response.get("stopAt")
        if not expiry or datetime.fromisoformat(expiry) > stop + timedelta(seconds=2):
            raise CheckFailure("RunPod did not confirm the automatic stop")
        self._gpu_used = GPU
        self._rate_per_hour = float(pod.get("cost") or response.get("cost") or 0)
        if not math.isfinite(self._rate_per_hour) or self._rate_per_hour <= 0:
            raise CheckFailure("Missing hourly price")
        self.hourly = self._rate_per_hour + self.cfg.runpod.container_disk_gb * DISK_USD_PER_GB_HOUR
        if self.hourly * (MAX_SECONDS / 3600) > MAX_USD:
            raise CheckFailure(f"Hourly estimate ${self.hourly:.3f} exceeds the test limit")
        note(f"RTX 5090 confirmed, hourly estimate ${self.hourly:.3f}, automatic stop confirmed")

    async def listed(self):
        result = await self._api("GET", "/pods")
        if not isinstance(result.get("pods"), list):
            raise CheckFailure("Unrecognised pod list")
        return [p for p in result["pods"] if p.get("name") == self.label]

    async def release(self):
        if not self.attempted:
            note("No test pod created")
            return
        # Handle lost POST replies. Fail closed on ambiguous identity and never
        # use a prefix match, list position or another application's pod ID.
        absent = 0
        for turn in range(10):
            try:
                async with asyncio.timeout(18):
                    matches = [] if self.owned else await self.listed()
                    if not self.owned and len(matches) == 1:
                        self.owned = matches[0]["id"]
                    if self.owned and re.fullmatch(r"[A-Za-z0-9_-]+", self.owned):
                        try:
                            info = await self._api("GET", f"/pods/{self.owned}")
                        except RunpodError as exc:
                            if exc.status != 404:
                                raise
                            if not await self.listed():
                                note("Verified removal by ID and pod list")
                                return
                        else:
                            if info.get("name") != self.label:
                                raise CheckFailure("Pod identity mismatch")
                            await self._api("DELETE", f"/pods/{self.owned}")
                            note("Termination submitted, checking again")
                    elif not matches:
                        absent += 1
                        if absent >= 5:
                            note("No test pod found after repeated checks")
                            return
            except (Exception, asyncio.CancelledError) as exc:
                note("Cleanup retry: " + type(exc).__name__)
            await asyncio.sleep(min(2 + turn, 10))
        raise CheckFailure("Could not confirm removal. Check RunPod console for " + self.label)


def sample():
    return dict(
        id="check", user_id="local", mode="t2v", preset="sharp", seconds=9,
        ref_images=[], seed=890015, keep_audio=True, sequence_done=0,
        sequence_style="extend", sequence_plan=sequence.PLANS[9],
        prompt="A small blue wind-up robot with one brass antenna and a yellow scarf "
               "on a wooden pier beside a lake at sunrise. Slow lateral tracking, medium shot.",
        sequence_scenes=[
            "The robot walks to the right following a red paper boat, lifting its right arm.",
            "The robot continues the gesture, waves to the red boat and lowers its arm.",
        ],
        sound="Gentle water against the pier. Light clockwork footsteps. No speech.",
        music="A single continuous soft piano melody in C major at 80 BPM.",
    )


async def render(pod, job, store):
    last = -60.0

    def progress(st):
        nonlocal last
        if time.monotonic() - last > 40:
            download = re.search(r"(downloading|already present) [0-9]+/[0-9]+", st.detail or "")
            stage = download.group(0) if download else st.state
            note(f"Boot: {stage}, elapsed {time.monotonic()-pod.started:.0f}s")
            last = time.monotonic()

    await pod.ensure_ready(progress)
    for i, length in enumerate(job["sequence_plan"]):
        job["sequence_done"] = i
        part = await sequence.prepare(job, store, pod)
        note(f"Submitting take {i+1}, {part['mode']}, Sharp {length}s")
        remote = await pod.submit(part)
        while True:
            await asyncio.sleep(4)
            res = await pod.poll(remote)
            if res.state == "done":
                break
            if res.state in ("failed", "lost"):
                reason = str(res.error or "")
                if "out of memory" in reason.lower():
                    raise CheckFailure("GPU out of memory")
                raise CheckFailure(f"Take {i+1}: {res.state}")
        await asyncio.to_thread(sequence.check_take, res.video, length)
        await store.put(sequence.part_key(job, i), res.video, "video/mp4")
        note(f"Take {i+1} downloaded and checked")


async def run(key, output):
    if not all(shutil.which(x) for x in ("ffprobe", "ffmpeg")):
        raise CheckFailure("Install FFmpeg and ffprobe first")
    pod = SinglePod(key)
    job = sample()
    store = LocalStorage(output / pod.label)
    try:
        await store.ensure_bucket()
        await pod.listed()  # Read permission and response shape before spending.
        try:
            # Leave a margin for shutdown. Refuse the card if its rate would
            # consume the budget sooner than our provider-side expiry.
            async with asyncio.timeout(MAX_SECONDS - 45):
                await render(pod, job, store)
        finally:
            await pod.release()
            if pod.hourly:
                usd = (time.monotonic() - pod.started) * pod.hourly / 3600
                note(f"Estimated GPU + container disk cost USD {usd:.3f}")
    finally:
        await pod.aclose()

    # Only do the CPU work after GPU teardown.
    movie = await sequence.assemble(job, store)
    path = store.root / "continuity-5090.mp4"
    path.write_bytes(movie)
    for i in range(2):
        if not sequence._probe(store.root / sequence.part_key(job, i))[3]:
            raise CheckFailure(f"Missing sound in take {i+1}")
    frames, width, height, audio = sequence._probe(path)
    if frames != 216 or not audio:
        raise CheckFailure("Unexpected duration or missing audio in final MP4")
    note(f"PASS {path.name}, {width}x{height}, 216 frames, 24fps, with audio")


def dialog():
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("H3 Studio  |  RunPod 5090 test")
    root.resizable(False, False)
    pane = ttk.Frame(root, padding=22)
    pane.pack()
    ttk.Label(pane, text="H3 Studio   /   Continuity check", font=("Segoe UI", 15, "bold")).pack(anchor="w")
    ttk.Label(pane, text="One RTX 5090, two Sharp clips with sound. No site or queue changes.\n"
                         "30-minute automatic stop. Estimated limit $0.75.\n"
                         "Use a temporary RunPod key with Pods Read + Write only.\n"
                         "The key goes only to RunPod. It is not saved to disk.", padding=(0, 12)).pack(anchor="w")
    entry = ttk.Entry(pane, width=58, show="*", exportselection=False)
    entry.pack(fill="x")
    msg = tk.StringVar()
    ttk.Label(pane, textvariable=msg, foreground="darkred").pack(anchor="w")
    answer = []

    def start():
        value = entry.get().strip()
        if not re.fullmatch(r"rpa_[A-Za-z0-9_-]{15,}", value):
            msg.set("Paste the complete temporary RunPod API key.")
            return
        answer.append(value)
        entry.delete(0, "end")
        root.destroy()

    def paste():
        # Also works when Windows is using a non-Latin keyboard layout.
        entry.focus_set()
        entry.selection_range(0, "end")
        entry.event_generate("<<Paste>>")
        msg.set("" if entry.get() else "Copy the key in RunPod, then press Paste key.")

    ttk.Button(pane, text="Cancel", command=root.destroy).pack(side="left")
    ttk.Button(pane, text="Paste key", command=paste).pack(side="left", padx=8)
    ttk.Button(pane, text="Run 5090 test", command=start).pack(side="right")
    root.after(180, entry.focus_force)
    root.after(900000, root.destroy)
    root.mainloop()
    return answer[0] if answer else ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--dialog", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    key = dialog() if args.dialog else os.environ.pop("RUNPOD_API_KEY", "").strip()
    if not key:
        note("Cancelled before rental")
        return 1
    try:
        asyncio.run(run(key, Path("objects")))
        return 0
    except RunpodError as err:
        note(f"RunPod HTTP {err.status}: {error_reason(err)}")
    except CheckFailure as err:
        note(str(err))
    except Exception as err:
        # HTTP exceptions may contain credentials or request bodies.
        note("Check failed: " + type(err).__name__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
