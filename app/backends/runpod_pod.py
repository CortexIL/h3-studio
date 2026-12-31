"""RunPod pod lifecycle + ComfyUI inference, wired together as one Backend.

Cost model note: RunPod bills per second, so there is no hour minimum - a ten
minute session costs ten minutes. That is what makes "turn it on for two clips"
viable rather than wasteful.

The endpoints below target RunPod's REST API v2 (api.runpod.io/v2), which replaced
v1 on 2026-11-15. Field names do drift between API versions; `python -m app.doctor`
checks them against RunPod's schema before a real batch depends on them.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..config import Config
from ..workflows import ADDON_NODES, SAGE_NODE, build_workflow, normalize_models
from . import JobResult, PodStatus, StatusCallback, global_cache, h3_weights
from .weight_plan import cache_manifest, optional_files, worker_manifest
from .comfy import ComfyClient, ComfyError, ipv4_transport


# The VDN node pack (Apache-2.0), v1.5.2 - the version whose inputs
# app/workflows._apply_vdn spells out.
VDN_NODES_GIT = "https://github.com/Saganaki22/ComfyUI-VDN-H3"
VDN_NODES_COMMIT = "3eb63496c24ca70faaf8a14b6c75fcb480e34bf1"
# The 1080p redraw (Lab add-on): rdh9616's Open-H3 Regenerate nodes (Apache-2.0)
# and the H3 latent upscaler node they call (MIT). Pinned for the same reason.
# Pure Python on what ComfyUI already ships (av, safetensors, einops).
ADDON_NODE_PACKS = (
    ("ComfyUI-VDN-H3", VDN_NODES_GIT, VDN_NODES_COMMIT),
    ("ComfyUI-Open-H3-Regenerate", "https://github.com/rdh9616/ComfyUI-Open-H3-Regenerate",
     "46ff77854417ed6d6f99d10ee4430faa7e9e72bf"),
    ("Comfyui_Minimax_h3_latent_Upscaler",
     "https://github.com/LBH-123-AI/Comfyui_Minimax_h3_latent_Upscaler",
     "f34cadb19f10fee7e36091b690cac39b4eb40573"),
)
log = logging.getLogger("h3studio.runpod")

API = "https://api.runpod.io/v2"
COMFY_PORT = 8188

# A pod in either of these (REST v2 `status`) is not running and will not start
# again by itself. Every other state is a pod on its way up, up, or in ERROR.
STOPPED = {"EXITED", "TERMINATED"}

# Rough per-hour rates, used only for the live cost readout when the API does not
# report one. Real billing always comes from RunPod.
FALLBACK_RATES = {
    "NVIDIA GeForce RTX 5090": 0.99,
    "NVIDIA L40S": 0.86,
    "NVIDIA RTX A6000": 0.49,
    "NVIDIA H100 PCIe": 2.89,
    "NVIDIA A100 80GB PCIe": 1.39,
    # At their secure price, so a pod whose rate the API leaves out is never
    # counted at $1 an hour against the session ceiling.
    "NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition": 2.59,
    "NVIDIA RTX PRO 6000 Blackwell Server Edition": 2.49,
    "NVIDIA RTX PRO 6000 Blackwell Workstation Edition": 2.59,
}

# The container disk is billed on top of the GPU's hourly price: $0.10 per GB a
# month while the pod runs. About two cents an hour at 140 GB - which was the
# ~2% the cost history ran under RunPod's own bill on every session.
DISK_USD_PER_GB_HOUR = 0.10 / 730


# Host CUDA versions, newest first: REST v1's enum, which v2 no longer has (it
# matches any `major.minor` exactly). A host is acceptable only if its driver
# supports at least the CUDA version the image's PyTorch was built against.
CUDA_VERSIONS = ["13.0", "12.9", "12.8", "12.7", "12.6", "12.5",
                 "12.4", "12.3", "12.2", "12.1", "12.0", "11.8"]


def _blackwell(gpu: str) -> bool:
    return "5090" in gpu or "Blackwell" in gpu


def allowed_cuda_for(image: str) -> list[str]:
    """Which host CUDA versions can run this image.

    Left unset, RunPod will happily place the pod on a machine whose driver is too
    old for the image's torch build - which is exactly what happened: a cu130 image
    landed on a driver supporting only 12.4, and ComfyUI died on import with
    "The NVIDIA driver on your system is too old". Nothing in the pod request said
    otherwise, so RunPod was not at fault.
    """
    match = re.search(r"cuda(\d+)\.(\d+)", image)
    if not match:
        return []                      # unknown image naming: do not over-constrain
    needed = (int(match.group(1)), int(match.group(2)))
    return [v for v in CUDA_VERSIONS
            if tuple(int(p) for p in v.split(".")) >= needed]


# Headroom above the models themselves: ComfyUI, torch, the CUDA context and the
# decoded latents all need somewhere to live.
RAM_HEADROOM_GB = 16

# ComfyUI's DynamicVRAM (comfy-aimdo) moves weights off the card as sampling needs
# the memory. With it and 8 GB of `--vram-headroom`, the setting from 2026-10-19 to
# 11-24, 5090s rendered some ninety Sharp clips of 4 to 10 seconds with a start
# frame. Clips of 12 seconds and more failed ("VRAM grow failed"), with 12 GB of
# headroom too.
# Turning DynamicVRAM off on 11-24 did not save the long clips, and it broke the
# short ones. Estimate-based loading fills the card with weights, leaving only
# ComfyUI's prediction of what the clip needs, and for H3 that prediction is
# short. After that no clip of 6 seconds or more rendered on a 5090, with the
# native allocator (11-27) or 6 GB more reserve (12-09) either: on 12-09 a
# 7-second clip asked for 2.95 GiB with 2.57 GiB free.
# So this is the November setting again. A clip over 10 seconds needs the PRO
# 6000's 96 GB. Every flag here has to exist in the image's ComfyUI (v0.35.0): an
# unknown flag stops ComfyUI from starting at all.
COMFY_MEMORY_FLAGS = "--vram-headroom 8"


def min_ram_for(cfg: Config) -> int:
    """System RAM the pod must have, in GB.

    ComfyUI stages a model through system RAM before it reaches the GPU, so the host
    needs room for the two largest checkpoints at once. RunPod defaults minRAMPerGPU
    to 8GB, and leaving it unset is how a 5090 pod ended up with 46GB for 48GB of
    weights: the GPU sat at 3.7GB of 34 while the machine swapped to disk, and a clip
    estimated at 4 minutes had not moved after 29.
    """
    sizes = sorted((f.gb or 0) for f in cfg.weights.files)
    two_largest = sum(sizes[-2:])
    return max(16, int(two_largest + RAM_HEADROOM_GB + 0.5))


# How many consecutive 404s on GET /pods/<id> mean the pod is really gone, rather
# than briefly missing from an API that has just been told to create it. More than one
# because forgetting an id seconds after creating it would start a second pod while
# the first one bills.
GONE_AFTER_404S = 3

# Consecutive status polls the RunPod API may fail to answer before the pod is
# reported as broken. One failed poll used to be enough, and one is what every
# boot produced: the container resolves rest.runpod.io to IPv6 addresses it has
# no route to, so a poll that also lost its IPv4 attempt raised "All connection
# attempts failed", ensure_ready treated that as the pod dying, the session got
# a bogus "error" row with a $0 cost, the next attempt waited a minute, and the
# admin page showed "pod start failed" for a pod that was downloading weights.
API_BLIPS_TOLERATED = 3

# How long a RUNNING answer from GET /pods/<id> is trusted before asking again.
# Every pod used to ask on every tick and every boot poll, thousands of calls an
# hour at five pods. On 2026-11-05 RunPod answered 429 "rate limit exceeded for
# the hour window": a booting pod's start failed on it, then its DELETE did, and
# five pods went on billing unseen. In between, the pod itself - ComfyUI or the
# bootstrap, through its proxy - says how it is doing, and that costs no API call.
API_RECHECK_SECONDS = 60

# After a create finds no card free anywhere, sibling pods wait this long before
# asking again. Under the orchestrator's 60 s retry, so each round still sends
# one pod to look. On 2026-11-05 ten pods created in the same second drew 429
# "rate limit exceeded for the minute window" on nine, and while nothing was free
# every waiting pod asked for every card once a minute.
NO_CAPACITY_PAUSE_SECONDS = 50

# How long a pod may go quiet once something inside it has answered. After the
# download the bootstrap hands its port to ComfyUI, which answers within a couple
# of minutes. On 2026-10-22 five 5090s and on 2026-11-07 a PRO 6000 never did:
# 502 "Waiting for service", the GPU idle, and the two-hour boot ceiling billing
# all the way until someone stopped them by hand.
QUIET_AFTER_DOWNLOAD_SECONDS = 10 * 60


class CreatePace:
    """Shared by sibling backends: one create at a time, and a pause after none."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.no_capacity_until = 0.0
        # Only the first accepted create may fill the cache. Siblings only read.
        self.cache_writer_started = False


def make_http(api_key: str) -> httpx.AsyncClient:
    """The client for the RunPod API: IPv4 only, one reconnect on a lost connect.

    Without the IPv4 binding every connection first tried the unreachable IPv6
    addresses and only then the ones that work.
    """
    return httpx.AsyncClient(
        timeout=60.0,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        # `retries` re-attempts the TCP connect only, never a request already
        # sent, so a POST /pods cannot be duplicated by it.
        transport=ipv4_transport(),
    )

STATUS_FILE = "/tmp/h3_status"

# Binds :8188 immediately and answers 503 with whatever the bootstrap last wrote.
# Without this the port simply refuses connections for the entire download, so a
# script that died in its first seconds is indistinguishable from a slow 56GB fetch -
# which is exactly how one pod burned 15 minutes and ~$0.20 doing nothing at all.
_STATUS_SERVER = f"""
import http.server, socketserver, json
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            msg = open({STATUS_FILE!r}).read().strip()
        except OSError:
            msg = "starting"
        body = json.dumps({{"h3studio_bootstrap": msg}}).encode()
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *a):
        pass
socketserver.TCPServer.allow_reuse_address = True
socketserver.TCPServer(("0.0.0.0", {COMFY_PORT}), H).serve_forever()
"""


def _cache_setup(plan: dict, stage: str) -> list[str]:
    # The worker image has Python, not the H3 package. Keep the helper on the
    # container disk and keep all control data out of shared storage.
    source = Path(__file__).with_name("global_cache.py").read_text(encoding="utf-8")
    return [
        'cat > /tmp/h3_cache.py <<\'H3CACHE\'',
        source.rstrip(),
        'import sys',
        f'run(sys.argv[1], {plan!r}, Path({stage!r}), Path(MOUNT), '
        f'Path("/tmp/h3_cache_hits.json"), Path({STATUS_FILE!r}))',
        'H3CACHE',
        'note "checking Global Volume for H3 models"',
        'timeout -k 10s 360s python3 /tmp/h3_cache.py restore '
        '|| note "cache read interrupted, fetching missing files from Hugging Face"',
    ]


def _bootstrap_cmd(cfg: Config, *, allow_seed: bool = True) -> list[str]:
    """Download the weights, then hand over to the image's own start script.

    Used as `entrypoint`, not `cmd` or `args`. The image declares
    ENTRYPOINT ["/start.sh"] with no CMD, so anything passed as the command
    arrives as arguments to /start.sh and is silently ignored - which cost one
    whole pod boot to discover (REST v1's dockerStartCmd).

    Note there is no `set -e`. A failing step parks the pod with a readable status
    instead of exiting, because a container that dies is reported by RunPod exactly
    like one that is still working - the failure has to stay visible to be fixed.

    An optional Global Volume supplies verified copies of core weights.
    Workflows, optional model downloads and credentials stay off this mount.
    """
    stage = "/workspace/h3models"
    lines = [
        "set -u",
        f"echo starting > {STATUS_FILE}",
        f"cat > /tmp/h3_status_server.py <<'H3PY'{_STATUS_SERVER}H3PY",
        "python3 /tmp/h3_status_server.py &",
        "STATUS_PID=$!",
        "",
        f'note() {{ echo "$1" > {STATUS_FILE}; echo "[h3studio] $1"; }}',
        # Park rather than exit, so the status stays readable at the same URL.
        'die() { note "FAILED: $1"; sleep 86400; }',
        "",
        'note "installing huggingface cli"',
        # hf_transfer is HF's Rust downloader. It is the half of this that does
        # not need a token, and on large safetensors it is the half that
        # usually matters; if the wheel is missing for this image the env var
        # below is simply ignored.
        "pip install -q --no-cache-dir 'huggingface_hub[cli,hf_transfer]' >/dev/null 2>&1 || true",
        "export HF_HUB_ENABLE_HF_TRANSFER=1",
        *([f"export HF_TOKEN={shlex.quote(cfg.runpod.hf_token)}"]
          if cfg.runpod.hf_token else
          ['note "no HF token set - downloading anonymously, which HF rate-limits"']),
        'DL=""',
        'command -v hf >/dev/null 2>&1 && DL=hf',
        '[ -z "$DL" ] && command -v huggingface-cli >/dev/null 2>&1 && DL=huggingface-cli',
        'if [ -n "$DL" ]; then export H3_WEIGHT_CLI="$(command -v "$DL")"; fi',
        "",
        f"mkdir -p {stage}",
    ]

    # The image may create or replace its own custom_nodes during /start.sh.
    # Register a dedicated directory with ComfyUI's path loader. Fail visibly
    # before fetching any weights if either required file cannot be written.
    node_dir = "/opt/h3studio/custom_nodes"
    memory_node = Path(__file__).with_name("h3_sharp_memory.py").read_text(encoding="utf-8")
    weight_node = Path(__file__).with_name("h3_weights.py").read_text(encoding="utf-8")
    startup = cfg.weights.startup_files()
    total = len(startup)
    kinds = {f.dst for f in cfg.weights.files}
    lines += [
        'note "installing H3 memory and download nodes"',
        f'H3_NODES={node_dir}',
        'mkdir -p "$H3_NODES" || die "could not create H3 node folder"',
        'cat > "$H3_NODES/h3_sharp_memory.py" <<\'H3MEMORY\'',
        memory_node.rstrip(),
        'H3MEMORY',
        '[ "$?" = 0 ] || die "could not install H3 memory patch"',
        'cat > "$H3_NODES/h3_weights.py" <<\'H3WEIGHTS\'',
        weight_node.rstrip(),
        f"FILES.update({worker_manifest(cfg.weights)!r})",
        'H3WEIGHTS',
        '[ "$?" = 0 ] || die "could not install H3 weight loader"',
        'python3 -m py_compile "$H3_NODES/h3_sharp_memory.py" "$H3_NODES/h3_weights.py" '
        '|| die "invalid H3 node files"',
        'mkdir -p ' + ' '.join(shlex.quote(f"{stage}/{k}") for k in sorted(kinds))
        + ' || die "could not create H3 model folders"',
    ]
    plan = cache_manifest(cfg.weights) if cfg.runpod.global_volume_id else {}
    lines += ['H3_WEIGHTS_START=$SECONDS', 'H3_FETCHES=0']
    if plan:
        lines += _cache_setup(plan, stage)
    for i, f in enumerate(startup, 1):
        repo, src = shlex.quote(f.repo or cfg.weights.repo), shlex.quote(f.path or f.src)
        name = f.src.rsplit("/", 1)[-1]
        # Downloaded into the stage root, not into stage/<kind>. huggingface-cli keeps
        # the repo's own directory structure inside --local-dir, so pointing it at the
        # subfolder produced stage/vae/vae/file.safetensors - one level too deep. The
        # models still loaded, but ComfyUI listed them as "vae/file.safetensors", which
        # matches no template default and shows up as five missing-model errors.
        # The repo's top-level folders already match ComfyUI's own names, so unpacking
        # at the root lines everything up by itself.
        expect = int((f.gb or 0) * 1e9 * 0.98)   # allow for GB vs GiB reporting
        size_check = f"-ge {expect}"
        revision = ""
        if f.src in plan:
            exact, _, pin = plan[f.src]
            size_check = f"-eq {exact}"
            revision = f" --revision {pin}"
        target = f'{stage}/{f.src}'
        # A file that sits elsewhere in its repo is moved into the ComfyUI folder
        # it belongs in, so the presence check above finds it next boot.
        # The file's own folder, not just `dst`: VDN's files sit two folders
        # deeper (vdn/<checkpoint>/linear_branch/...).
        move = ([f'  mkdir -p "$(dirname "{target}")" && mv "{stage}/{f.path}" "{target}" '
                 f'|| die "download failed: {name}"'] if f.path and f.path != f.src else [])
        lines += [
            f'if [ -f "{target}" ] && [ "$(stat -c%s "{target}" 2>/dev/null || echo 0)" '
            f'{size_check} ]; then',
            f'  note "already present {i}/{total}: {name}"',
            'else',
            '  if [ -z "$DL" ]; then die "no huggingface downloader available"; fi',
            '  H3_FETCHES=$((H3_FETCHES + 1))',
            f'  note "downloading {i}/{total}: {name}"',
            f'  $DL download {repo} {src} --local-dir "{stage}"{revision} '
            f'|| die "download failed: {name}"',
            *move,
            'fi',
        ]
    lines.append('echo "[h3studio] core hf_files=$H3_FETCHES seconds=$((SECONDS-H3_WEIGHTS_START))"')
    if plan and cfg.runpod.global_volume_seed and allow_seed:
        lines += [
            'note "saving verified H3 models to Global Volume"',
            'timeout -k 10s 600s python3 /tmp/h3_cache.py seed '
            '|| note "cache fill interrupted, continuing with local models"',
        ]

    # extra_model_paths.yaml is ComfyUI's supported way to use models stored outside
    # its tree, so nothing has to be copied into a directory the image manages.
    yaml_lines = ["h3studio:", f"    base_path: {stage}", f"    custom_nodes: {node_dir}"]
    yaml_lines += [f"    {k}: {k}" for k in sorted(kinds)]
    paths_yaml = "\n".join(yaml_lines)

    # SageAttention and the node that applies it. Best effort on purpose: a pod
    # that cannot build the kernel must still boot and render the stock way.
    lines += [
        "",
        'note "installing sage attention (optional)"',
        "pip install -q --no-cache-dir sageattention >/dev/null 2>&1 "
        '&& note "sage attention installed" || note "sage attention unavailable, rendering the stock way"',
        # /start.sh copies the baked tree on first boot. Respect bundled
        # add-ons (especially KJNodes) and the live tree on later starts.
        # Never create a partial ComfyUI tree before the copy.
        'CN="$H3_NODES"',
        'for candidate in /workspace/runpod-slim/ComfyUI/custom_nodes '
        '/workspace/ComfyUI/custom_nodes /opt/comfyui-baked/custom_nodes; do',
        '  if [ -d "$candidate" ]; then CN="$candidate"; break; fi',
        'done',
        'if [ ! -d "$CN/ComfyUI-KJNodes" ]; then',
        '  git clone -q --depth 1 https://github.com/kijai/ComfyUI-KJNodes "$CN/ComfyUI-KJNodes" '
        '&& pip install -q --no-cache-dir -r "$CN/ComfyUI-KJNodes/requirements.txt" >/dev/null 2>&1 '
        '|| note "KJNodes unavailable, rendering the stock way"',
        'fi',
    ]
    # The Lab add-ons' nodes: nothing to compile, no requirements of their own.
    # Pinned, because their graph inputs are spelled out in app/workflows. Best
    # effort too: without one, only the Lab clips that need it fail, by name.
    for folder, url, commit in ADDON_NODE_PACKS:
        lines += [
            f'if [ ! -d "$CN/{folder}" ]; then',
            f'  git clone -q {url} "$CN/{folder}" '
            f'&& git -C "$CN/{folder}" checkout -q {commit} '
            f'|| note "{folder} unavailable, its Lab add-on will not run on this pod"',
            'fi',
        ]

    lines += [
        "",
        f"cat > {stage}/paths.yaml <<'H3YAML'\n{paths_yaml}\nH3YAML",
        '[ "$?" = 0 ] || die "could not register H3 paths"',
        # The image reads this file and appends it to ComfyUI's own arguments, which
        # is why we work through it rather than launching ComfyUI ourselves: /start.sh
        # also sets up FileBrowser, Jupyter and the venv, and replacing it broke all
        # of that silently.
        'ARGS=/workspace/runpod-slim/comfyui_args.txt',
        'mkdir -p "$(dirname $ARGS)" || die "could not create ComfyUI settings folder"',
        f'echo "--extra-model-paths-config {stage}/paths.yaml '
        f'{COMFY_MEMORY_FLAGS}" > $ARGS',
        '[ "$?" = 0 ] || die "could not register H3 nodes with ComfyUI"',
        "",
        # Release :8188 before /start.sh launches ComfyUI, or ComfyUI cannot bind and
        # the pod looks healthy while serving nothing but progress messages.
        'note "weights ready, handing over to the image start script"',
        'kill $STATUS_PID 2>/dev/null || true',
        'sleep 2',
        'exec /start.sh',
    ]
    return ["bash", "-lc", "\n".join(lines)]


class RunpodError(RuntimeError):
    """A RunPod API failure, carrying enough detail to decide whether to retry."""
    status: int = 0
    body: str = ""

    @property
    def is_capacity(self) -> bool:
        """This card cannot be had right now - a different GPU or a later attempt may work.

        REST v2 answers 400 for a card nobody has free, the same status as a request
        that breaks a rule (only the wording of `detail` differs), and 403 for a pool
        this account cannot rent. RunPod's own advice for both is the next card.
        """
        return self.status in (400, 403) or self.status >= 500

    @property
    def is_client_error(self) -> bool:
        """A bad key, no balance, a body v2 will not parse, a rate limit: every
        other GPU would be refused the same way, so retrying them cannot help."""
        return 400 <= self.status < 500 and not self.is_capacity


@dataclass
class _Preparation:
    """One clip keeps its original queue id through both Comfy prompts."""
    files: list[str]
    gb: float
    graph: dict[str, Any]
    render_id: str | None = None


class RunpodBackend:
    name = "runpod"

    def __init__(self, cfg: Config, claimed: set[str] | None = None,
                 pace: CreatePace | None = None) -> None:
        self.cfg = cfg
        self._http = make_http(cfg.runpod.api_key)
        self._pace = pace or CreatePace()
        # Pod ids held by this backend and its siblings when several pods run at
        # once. Shared, so adopting "a running h3studio pod" never takes one
        # that another backend in this process is already rendering on.
        self._claimed: set[str] = claimed if claimed is not None else set()
        self.__pod_id: str | None = None
        self._started_at: float | None = None
        self._boot_sample: tuple[float, str, str] | None = None
        # What pods this backend has let go of since its last shutdown cost.
        self._spent: float = 0.0
        self._rate_per_hour: float = 0.0
        self._gpu_used: str = ""
        self._comfy: ComfyClient | None = None
        self._features: set[str] | None = None   # recheck missing required nodes
        self._features_pod: str | None = None
        self._installed: set[str] = set()
        self._preparations: dict[str, _Preparation] = {}
        self._sequence_checked: ComfyClient | None = None
        self._detail = ""
        self._missing_404s = 0
        self._api_blips = 0
        self._api_trusted_until = 0.0    # see API_RECHECK_SECONDS
        # When something inside this pod last answered, 0 if nothing has yet. A
        # weight download answers within a minute or two and keeps answering; a
        # container that cannot start never answers at all, and the two are
        # otherwise identical from out here. See `ensure_ready`.
        self._heard_at = 0.0

    @property
    def _pod_id(self) -> str | None:
        return self.__pod_id

    @_pod_id.setter
    def _pod_id(self, value: str | None) -> None:
        if self.__pod_id != value:
            self._boot_sample = None
            self._features = None
            self._installed.clear()
            self._preparations.clear()
        if self.__pod_id:
            self._claimed.discard(self.__pod_id)
        self.__pod_id = value
        self._api_trusted_until = 0.0    # a different pod: ask the API first
        self._heard_at = 0.0             # and it has said nothing yet
        if value:
            self._claimed.add(value)

    @property
    def _bootstrap_seen(self) -> bool:
        return self._heard_at > 0

    @_bootstrap_seen.setter
    def _bootstrap_seen(self, value: bool) -> None:
        self._heard_at = time.time() if value else 0.0

    # ---------- plumbing ----------

    async def aclose(self) -> None:
        if self._comfy:
            await self._comfy.aclose()
        await self._http.aclose()

    def _endpoint(self) -> str | None:
        if not self._pod_id:
            return None
        return f"https://{self._pod_id}-{COMFY_PORT}.proxy.runpod.net"

    async def _api(self, method: str, path: str, **kw: Any) -> Any:
        r = await self._http.request(method, f"{API}{path}", **kw)
        if r.status_code >= 400:
            err = RunpodError(f"RunPod {method} {path} -> {r.status_code}: {r.text[:800]}")
            err.status = r.status_code
            err.body = r.text
            raise err
        return r.json() if r.content else {}

    def cost_so_far(self) -> float:
        """Every pod this backend has held since its last shutdown, the current one included."""
        if not self._started_at:
            return self._spent
        hourly = self._rate_per_hour + self.cfg.runpod.container_disk_gb * DISK_USD_PER_GB_HOUR
        return self._spent + (time.time() - self._started_at) / 3600.0 * hourly

    @property
    def rate_per_hour(self) -> float:
        return self._rate_per_hour

    @property
    def gpu_used(self) -> str:
        return self._gpu_used

    # ---------- lifecycle ----------

    async def status(self) -> PodStatus:
        if not self._pod_id:
            return PodStatus(state="off", detail=self._detail)
        uptime = time.time() - self._started_at if self._started_at else 0.0
        if time.time() >= self._api_trusted_until:
            try:
                pod = await self._api("GET", f"/pods/{self._pod_id}")
            except RunpodError as e:
                if e.status == 404:
                    return await self._pod_missing(uptime)
                if e.status == 429:
                    # Too many calls on this key, which says nothing about the pod.
                    # Ask again after the usual wait; the pod's own answer stands.
                    pod = {"status": "RUNNING"}
                elif e.status < 500:
                    return PodStatus(state="error", pod_id=self._pod_id, detail=str(e)[:300],
                                     uptime_s=uptime)
                else:
                    return await self._api_blip(str(e), uptime)
            except Exception as e:
                return await self._api_blip(str(e) or type(e).__name__, uptime)
            self._missing_404s = 0
            self._api_blips = 0
            state = str(pod.get("status") or "").upper()
            if state in STOPPED:
                return PodStatus(state="off", pod_id=self._pod_id, uptime_s=uptime)
            if state == "ERROR":
                return PodStatus(state="error", pod_id=self._pod_id, uptime_s=uptime,
                                 detail="RunPod reports the pod in ERROR: its container cannot run")
            # PROVISIONING and STARTING are on their way up, which v1 reported as
            # RUNNING too. Pulling the image takes minutes, and asking again on
            # every poll until then is how a key runs into the rate limit.
            self._api_trusted_until = time.time() + API_RECHECK_SECONDS
        # RUNNING is not the same as ready - the weights are still downloading.
        if self._comfy and await self._comfy.is_alive():
            self._bootstrap_seen = True
            detail = self._detail or "ready"
            for prep in self._preparations.values():
                if not prep.render_id:
                    size = f"~{prep.gb:.1f} GB" if prep.gb >= 0.1 else "<0.1 GB"
                    detail = f"Preparing extra models for this clip ({len(prep.files)} files, {size})"
                    break
            return PodStatus(state="ready", endpoint=self._endpoint(), pod_id=self._pod_id,
                             uptime_s=uptime, detail=detail)
        detail = await self._bootstrap_progress()
        # A bootstrap that failed parks itself and keeps saying so. Surfacing that as
        # an error rather than "still booting" is the difference between a visible
        # problem and a pod quietly billing for twenty minutes.
        state = "error" if detail.startswith("FAILED") else "booting"
        return PodStatus(state=state, pod_id=self._pod_id, uptime_s=uptime, detail=detail)

    async def _api_blip(self, reason: str, uptime: float) -> PodStatus:
        """The RunPod API did not answer a status poll. The pod is not the API.

        A lost connection or a 5xx says nothing about the pod, so the answer is
        the last thing that can be verified: ComfyUI answering means the pod is
        serving, otherwise it is still booting as far as anyone can tell. Only a
        run of failures is reported as an error, because a pod nobody can see
        for a minute may really be gone.
        """
        self._api_blips += 1
        note = f"RunPod API unreachable for a moment ({reason[:120]})"
        if self._api_blips >= API_BLIPS_TOLERATED:
            return PodStatus(state="error", pod_id=self._pod_id, uptime_s=uptime,
                             detail=f"{note}, {self._api_blips} polls in a row")
        if self._comfy and await self._comfy.is_alive():
            return PodStatus(state="ready", endpoint=self._endpoint(), pod_id=self._pod_id,
                             uptime_s=uptime, detail=f"{self._detail or 'ready'}; {note}")
        return PodStatus(state="booting", pod_id=self._pod_id, uptime_s=uptime,
                         detail=f"{note}; retrying")

    async def _pod_missing(self, uptime: float) -> PodStatus:
        """GET /pods/<id> answered 404: this pod is not on the account any more.

        A deleted pod leaves the API entirely instead of reporting TERMINATED, so 404
        is the shape a pod pulled out from under us takes - another copy of this app
        sharing the RunPod key shutting it down, or RunPod reclaiming the machine.
        Reporting that as a generic error is how one vanished pod stalled a 28 clip
        queue for twelve minutes: the id could never come back, and every tick asked
        again anyway. Dropping the id instead lets the next pass start a real pod.
        """
        self._missing_404s += 1
        if self._missing_404s < GONE_AFTER_404S:
            return PodStatus(state="booting", pod_id=self._pod_id, uptime_s=uptime,
                             detail="pod not visible in the API yet")
        gone = self._pod_id
        await self._forget_pod()
        log.warning("pod %s is gone from the account; dropping it", gone)
        self._detail = f"pod {gone} was deleted outside this app"
        return PodStatus(state="off", detail=self._detail)

    async def _forget_pod(self) -> None:
        """Let go of the current pod without asking RunPod to delete it."""
        # Its hours were billed all the same. Dropping them with the clock is
        # how pods deleted from the RunPod console went down in the cost history,
        # and past the budget ceiling, at $0.00.
        self._spent = self.cost_so_far()
        self._pod_id = None
        self._started_at = None
        self._missing_404s = 0
        if self._comfy:
            await self._comfy.aclose()
            self._comfy = None
            self._features = None

    async def _bootstrap_progress(self) -> str:
        """Ask the pod's bootstrap what it is doing.

        Until ComfyUI takes the port, a tiny server there answers 503 with the current
        step. Without it the port simply refuses connections and there is no way to
        tell a stalled download from a script that died in its first seconds.
        """
        endpoint = self._endpoint()
        if not endpoint:
            return "starting"
        try:
            # A separate client on purpose: self._http carries the RunPod API key in
            # its default headers, and the pod proxy has no business receiving it.
            async with httpx.AsyncClient(timeout=10.0, transport=ipv4_transport()) as probe:
                r = await probe.get(f"{endpoint}/system_stats")
            if r.status_code == 503:
                msg = r.json().get("h3studio_bootstrap")
                if msg:
                    self._bootstrap_seen = True
                    return str(msg)[:200]
        except (httpx.HTTPError, ValueError):
            pass
        return "starting up (no status yet)"

    POD_NAME_PREFIX = "h3studio-"

    async def adopt_existing(self) -> str | None:
        """Take over a pod this app already started, instead of making another.

        Without this, restarting the app - or having run the smoketest first - starts
        a *second* pod while the first keeps billing, and re-downloads weights it does
        not need. The pod name prefix is the marker; anything else on the account is
        left alone.
        """
        try:
            # One page: v2 lists up to 1000 pods per page, far more than this
            # account holds. Each comes with its card and rate.
            data = await self._api("GET", "/pods")
        except Exception:
            return None
        for pod in data.get("pods", []):
            name = str(pod.get("name") or "")
            # v2 says what a pod is doing, not what it was asked to do: one a
            # deploy handed over mid-boot is PROVISIONING or STARTING, and
            # leaving it behind rents a second GPU while it bills.
            state = str(pod.get("status") or "").upper()
            if not name.startswith(self.POD_NAME_PREFIX) or state in STOPPED:
                continue
            if str(pod.get("id")) in self._claimed:
                continue
            self._pod_id = str(pod.get("id"))
            self._gpu_used = self._gpu_from(pod)
            self._rate_per_hour = float(pod.get("cost")
                                        or FALLBACK_RATES.get(self._gpu_used, 1.0))
            # Bill from adoption, not from the pod's real start: this backend cannot
            # know what the earlier session already spent, and quietly inheriting an
            # unknown amount would make the budget ceiling meaningless.
            self._started_at = time.time()
            self._detail = f"adopted running pod {self._pod_id}"
            self._comfy = ComfyClient(self._endpoint() or "")
            return self._pod_id
        return None

    @staticmethod
    def _gpu_from(pod: dict[str, Any]) -> str:
        # Without the card name an adopted pod showed as "?" on the admin page
        # for its whole life. v1 left it out unless asked (includeMachine).
        return str((pod.get("gpu") or {}).get("id") or "?")

    async def ensure_ready(self, on_status: StatusCallback | None = None) -> PodStatus:
        publish = on_status or (lambda st: None)
        if self._pod_id is None:
            if await self.adopt_existing():
                log.info("reusing existing pod %s", self._pod_id)
            else:
                await self._create()
        publish(PodStatus(state="booting", pod_id=self._pod_id,
                          detail="pod created, waiting for it to come up"))
        self._comfy = self._comfy or ComfyClient(self._endpoint() or "")
        deadline = time.time() + self.cfg.pod.boot_timeout_minutes * 60
        silent_until = time.time() + self.cfg.pod.bootstrap_silence_minutes * 60
        replaced = False
        while time.time() < deadline:
            st = await self.status()
            # Every step of the boot is published as it is seen: until now the
            # caller kept showing the state from before the boot - "off" - for
            # the whole download, and a person reading it thought nothing had
            # started.
            publish(st)
            if st.state == "ready":
                # Only count new creates. Reusing an existing worker must not
                # show up as a zero-second cold start.
                if self._boot_sample:
                    start, mode, region = self._boot_sample
                    self._boot_sample = None
                    log.info("H3 boot ready cache=%s gpu=%s datacenter=%s seconds=%.2f",
                             mode, self._gpu_used, region, time.monotonic() - start)
                return st
            if self._pod_id is None:
                # It vanished while we were waiting for it to boot. Make one
                # replacement and no more: if that disappears too, something else is
                # deleting pods on this account and creating a third would just feed it.
                if replaced:
                    raise RuntimeError(
                        "pods keep disappearing mid-boot - something else is deleting "
                        "them on this RunPod account, usually another copy of H3 Studio "
                        "sharing the same API key"
                    )
                replaced = True
                log.warning("pod vanished during boot - creating a replacement")
                await self._create()
                self._comfy = ComfyClient(self._endpoint() or "")
                continue
            if st.state in {"off", "error"}:
                raise RuntimeError(f"pod failed to start: {st.detail}")
            # Nothing inside has spoken since the pod came up. A download would
            # have: the bootstrap answers early and keeps answering. Total
            # silence this long means the container never ran - a bad image, or
            # a host missing the GPU device node - and the two-hour ceiling
            # above would bill the whole way there for a pod that renders
            # nothing. Give up now and let the caller ask for another host.
            if not self._bootstrap_seen and time.time() > silent_until:
                raise RuntimeError(
                    f"pod {self._pod_id} never started: nothing inside it answered in "
                    f"{self.cfg.pod.bootstrap_silence_minutes} min, so the container is "
                    "not running. Check the pod's logs on RunPod - a host missing the "
                    "GPU device node crashloops like this, and another host usually works"
                )
            if self._bootstrap_seen and time.time() - self._heard_at > QUIET_AFTER_DOWNLOAD_SECONDS:
                raise RuntimeError(
                    f"pod {self._pod_id} went quiet after its download: ComfyUI never "
                    f"answered in {QUIET_AFTER_DOWNLOAD_SECONDS // 60} min. Another host "
                    "usually works"
                )
            await asyncio.sleep(5)
        raise TimeoutError(
            f"pod not ready after {self.cfg.pod.boot_timeout_minutes} min - "
            "usually a slow weight download or a bad image"
        )

    def build_create_body(self, gpu: str, cloud: str | None = None) -> dict[str, Any]:
        """The exact POST /pods payload. Split out so `app.doctor` can validate it
        against RunPod's schema without creating anything."""
        rp = self.cfg.runpod
        card: dict[str, Any] = {
            "id": gpu,
            "count": 1,
            "minRamPerGpu": rp.min_ram_gb or min_ram_for(self.cfg),
        }
        cuda = rp.allowed_cuda_versions or allowed_cuda_for(rp.image)
        # A Blackwell card needs driver 570+, so every host with one already has
        # CUDA 12.8 or newer. For an image that needs no more, the list would only
        # shut out hosts newer than it can name: on 2026-11-07 every free 5090 and
        # RTX PRO 6000 ran CUDA 13.2, past the 13.0 that RunPod's v1 schema stops at,
        # and no pod could start.
        if "12.8" in cuda and not rp.allowed_cuda_versions and _blackwell(gpu):
            cuda = []
        if cuda:
            card["allowedCudaVersions"] = cuda
        body: dict[str, Any] = {
            # Unique per attempt, not just per second: `_claim_stray` finds a pod a
            # failed create left behind by matching this name exactly, and two
            # attempts inside one second would otherwise be indistinguishable.
            "name": f"h3studio-{int(time.time())}-{uuid.uuid4().hex[:6]}",
            "image": rp.image,
            "gpu": card,
            "cloud": cloud or rp.cloud_type,
            # Even with a Global Volume we stage the models on the container disk.
            "disk": rp.container_disk_gb,
            "ports": [f"{COMFY_PORT}/http", "22/tcp"],
            "entrypoint": _bootstrap_cmd(self.cfg, allow_seed=not self._pace.cache_writer_started),
        }
        if rp.network_volume_id:
            body["mounts"] = {"network": [{"volumeId": rp.network_volume_id,
                                           "path": "/workspace"}]}
        if rp.global_volume_id:
            body.setdefault("mounts", {})["global"] = [
                {"volumeId": rp.global_volume_id, "path": global_cache.MOUNT}
            ]
        if rp.data_center_ids:
            body["dataCenterIds"] = rp.data_center_ids
        return body

    async def _create(self) -> None:
        """One sibling at a time; none while another has just found nothing free."""
        async with self._pace.lock:
            if time.time() < self._pace.no_capacity_until:
                raise RuntimeError(
                    "No capacity just now: another GPU here asked for every card a "
                    "moment ago and none was free. This is availability, not "
                    "configuration - it usually clears within the hour.")
            await self._create_now()
            if self.cfg.runpod.global_volume_id and self.cfg.runpod.global_volume_seed:
                self._pace.cache_writer_started = True

    async def _create_now(self) -> None:
        """Take the first card on any cloud, then the first other card with
        capacity, cheapest cloud first.

        A card nobody has free right now is a 400 from REST v2 (a 500 saying
        "no instances currently available" from v1). It says nothing about the
        request, so the only useful response is to ask for a different
        card - and, once the whole preference list is exhausted, a different
        cloud. Secure capacity costs more per hour than community, which is why
        it is the fallback rather than the default - except for the first card,
        the one the owner most wants, which is worth its secure price before
        any other card is tried.
        """
        rp = self.cfg.runpod
        last_err: Exception | None = None
        tried: list[str] = []
        clouds = [rp.cloud_type]
        if rp.cloud_fallback and rp.cloud_fallback != rp.cloud_type:
            clouds.append(rp.cloud_fallback)
        first, rest = rp.gpu_preference[:1], rp.gpu_preference[1:]
        attempts = ([(gpu, cloud) for gpu in first for cloud in clouds]
                    + [(gpu, cloud) for cloud in clouds for gpu in rest])
        for gpu, cloud in attempts:
            body = self.build_create_body(gpu, cloud)
            name = str(body["name"])
            start = time.monotonic()
            try:
                pod = await self._api("POST", "/pods", json=body)
            except RunpodError as e:
                if e.is_client_error:
                    # Rejected the request itself - every other GPU would be
                    # rejected identically, so fail now with the reason instead
                    # of once per card with the last one.
                    raise
                # A 400 or 403 turned the card down before anything was rented,
                # so there is no stray to look for: that GET doubled every failed
                # round. Only a 5xx may have left a pod behind.
                if e.status >= 500 and await self._claim_stray(name, gpu):
                    return
                last_err = e
                tried.append(f"{gpu} on {cloud}")
                self._detail = f"{gpu} has no capacity on {cloud}, trying next"
                continue
            except Exception as e:
                if await self._claim_stray(name, gpu):
                    return
                last_err = e
                tried.append(f"{gpu} on {cloud}")
                continue
            self._pod_id = pod.get("id")
            mode = "off"
            if rp.global_volume_id:
                mode = "seed" if rp.global_volume_seed and not self._pace.cache_writer_started else "read"
            self._boot_sample = (start, mode, str(pod.get("dataCenterId") or "unknown"))
            self._started_at = time.time()
            self._gpu_used = gpu
            self._rate_per_hour = float(pod.get("cost") or FALLBACK_RATES.get(gpu, 1.0))
            self._detail = f"{gpu} on {cloud} @ ${self._rate_per_hour:.2f}/hr"
            return
        capacity = isinstance(last_err, RunpodError) and last_err.is_capacity
        if capacity:
            self._pace.no_capacity_until = time.time() + NO_CAPACITY_PAUSE_SECONDS
            # RunPod's words first: a request that breaks a rule gets the same 400
            # on every card, and only its detail says so. The admin page shows 300
            # characters of this.
            raise RuntimeError(
                f"No capacity for any of {tried} just now. Last response: {last_err}. "
                f"This is usually availability, not configuration - it clears within "
                f"the hour. Add cards to runpod.gpu_preference for more chances."
            )
        raise RuntimeError(f"could not create a pod ({tried}): {last_err}")

    async def _claim_stray(self, name: str, gpu: str) -> bool:
        """Take over a pod the failed create may have started anyway.

        POST /pods is not atomic from here. A read timeout, a dropped connection
        or a 502 after RunPod has already begun renting leaves a GPU billing that
        this process holds no id for, so no teardown, ceiling or idle timer can
        ever reach it - only a human reading the RunPod console. It has happened:
        the app reported that none of three cards had capacity while a pod it had
        just asked for ran for four minutes at $0.69/hr.

        The name is unique per attempt, so a pod wearing it is ours and nobody
        else's. Adopt rather than terminate: a pod was wanted, one exists, and
        billing has started either way.
        """
        try:
            data = await self._api("GET", "/pods")
        except Exception:
            return False
        for pod in data.get("pods", []):
            if str(pod.get("name") or "") != name:
                continue
            self._pod_id = str(pod.get("id"))
            self._started_at = time.time()
            found = self._gpu_from(pod)
            self._gpu_used = gpu if found == "?" else found
            self._rate_per_hour = float(pod.get("cost")
                                        or FALLBACK_RATES.get(self._gpu_used, 1.0))
            self._detail = f"recovered {self._gpu_used} from a failed create"
            log.warning("create reported failure but left pod %s running; adopted it",
                        self._pod_id)
            return True
        return False

    async def shutdown(self) -> None:
        if self._pod_id:
            try:
                await self._api("DELETE", f"/pods/{self._pod_id}")
            except RunpodError as e:
                # Anything but "already gone" leaves it billing. Keep its id, so
                # the caller can ask again: forgetting it first is how a 429 left
                # five pods running that nothing here knew about (2026-11-05).
                if e.status != 404:
                    raise
        # Callers record cost_so_far() before this; the next pod starts from zero.
        self._spent = 0.0
        self._pod_id = None
        self._started_at = None
        if self._comfy:
            await self._comfy.aclose()
            self._comfy = None

    # ---------- inference ----------

    async def memory_snapshot(self) -> dict[str, int]:
        return await self._comfy.memory_snapshot() if self._comfy else {}

    async def upload_image(self, data: bytes, name: str) -> str:
        if not self._comfy:
            raise RuntimeError("pod not ready")
        return await self._comfy.upload_image(data, name)

    async def _pod_features(self, addon: str = "") -> set[str]:
        """Cache optional capabilities. Verify required misses against the full registry."""
        # Keyed by pod: a replacement pod may have booted without the optional
        # install, and a stale "yes" would send it a node it cannot load.
        if self._features is None or self._features_pod != self._pod_id:
            found: set[str] = set()
            for feature, node in {"sage": SAGE_NODE, **ADDON_NODES}.items():
                try:
                    info = await self._comfy.object_info(node)   # type: ignore[union-attr]
                    if isinstance(info, dict) and node in info:
                        found.add(feature)
                except Exception as e:
                    log.info("no %s node on this pod (%s)", feature, str(e)[:120])
            self._features = found
            self._features_pod = self._pod_id
        required = {addon} if addon else set()
        if addon == "sol":
            required.add("sol_memory")
        if required - self._features:
            # A proxy blip on one /object_info/<node> request must not poison
            # every subsequent retry, especially for the Sharp+ memory guard.
            try:
                info = await self._comfy.object_info()  # type: ignore[union-attr]
                if not isinstance(info, dict) or not info:
                    raise ValueError("empty ComfyUI registry")
            except Exception as e:
                raise RuntimeError(
                    "Could not verify the required ComfyUI nodes. Retry once the GPU responds."
                ) from e
            self._features.update(k for k, name in ADDON_NODES.items() if name in info)
            if required - self._features:
                log.warning("ComfyUI registry is missing %s",
                            sorted(ADDON_NODES[k] for k in required - self._features))
        return self._features

    async def _check_sequence(self, style: str = "reference") -> None:
        """Check the actual installed nodes before spending the opening render."""
        client = self._comfy
        if not client:
            raise RuntimeError("pod not ready")
        if self._sequence_checked is client and getattr(self, "_sequence_style", None) == style:
            return
        nodes = {
            "MiniMaxH3AddGuide": {"positive", "latent", "vae", "audio_vae", "image", "audio", "frame_idx"},
            "LoadVideo": {"file"}, "GetVideoComponents": {"video"},
        }
        if style in ("repair", "repair_audio"):
            nodes = {"MiniMaxH3ImageToVideo": {"prompt", "vae", "clip", "first_frame", "last_frame"},
                     "LoadImage": {"image"}}
            if style == "repair_audio":
                nodes.update({"LoadAudio": {"audio"},
                              "MiniMaxH3AddGuide": {"positive", "latent", "audio_vae", "audio", "frame_idx"}})
        elif style == "frame":
            nodes = {"MiniMaxH3ImageToVideo": {"prompt", "vae", "clip", "first_frame"},
                     "LoadImage": {"image"}}
        elif style == "reference":
            nodes["MiniMaxH3ReferenceToVideo"] = {"prompt", "vae", "clip", "audio_vae", "ref_images"}
        else:
            nodes["MiniMaxH3ImageToVideo"] = {"prompt", "vae", "clip"}
            nodes["LoadImage"] = {"image"}
        for node, needed in nodes.items():
            info = await client.object_info(node)
            inputs = (info.get(node) or {}).get("input") or {}
            available = {name.split(".")[0] for group in ("required", "optional")
                         for name in (inputs.get(group) or {})}
            missing = needed - available
            if missing:
                raise RuntimeError(f"Continuous video requires {node} inputs {sorted(missing)}")
        self._sequence_checked = client
        self._sequence_style = style

    async def submit(self, job: dict[str, Any]) -> str:
        if not self._comfy:
            raise RuntimeError("pod not ready")
        if job.get("sequence_done") is not None:
            await self._check_sequence(job.get("sequence_style") or "reference")
        features = await self._pod_features(self.cfg.generation.preset(job.get("preset")).addon)
        if job.get("sage") is False:
            # The pod has the node; the Admin switch says not to use it.
            features = features - {"sage"}
        graph = build_workflow(job, self.cfg, features=features)
        extra = [f for f in optional_files(graph, self.cfg.weights) if f.src not in self._installed]
        if extra:
            # Do not wait on a multi-GB transfer in the shared dispatch loop.
            # The worker validates loader choices at submission, so submit the
            # unchanged graph only after the separate download prompt succeeds.
            files = [f.src for f in extra]
            op = {"class_type": h3_weights.NODE, "inputs": {"files": json.dumps(files)}}
            try:
                request_id = await self._comfy.queue_prompt({"weights": op})
            except ComfyError as e:
                # An already warm, pre-upgrade worker has no preparation node.
                # Only proceed if the worker explicitly lists every requested
                # model. Never turn an ambiguous POST or a transfer error into
                # a second submission, or skip unseen metadata/embeddings.
                if "/prompt 400:" not in str(e) or h3_weights.NODE not in str(e):
                    raise
                self._comfy.invalidate_models()
                options = await self._comfy.model_options()
                available = {n.replace("\\", "/").rsplit("/", 1)[-1]
                             for names in options.values() for n in names}
                if not all(f.dst not in ("vdn", "embeddings") and
                           f.src.rsplit("/", 1)[-1] in available for f in extra):
                    raise RuntimeError("This pod lacks the H3 model loader and required files "
                                       "could not be confirmed. This clip needs an updated pod.") from e
                self._installed.update(files)
                return await self._queue_render(graph)
            self._preparations[request_id] = _Preparation(files, sum(f.gb or 0 for f in extra), graph)
            return request_id
        return await self._queue_render(graph)

    async def _queue_render(self, graph: dict[str, Any]) -> str:
        if not self._comfy:
            raise RuntimeError("pod not ready")
        # Reconcile the template's model filenames with what this pod actually has,
        # rather than trusting names captured whenever the template was exported.
        try:
            swapped = normalize_models(graph, await self._comfy.model_options())
            for old, new in swapped:
                log.info("workflow: %s -> %s", old, new)
        except Exception as e:
            log.warning("could not check model names against ComfyUI: %s", e)
        return await self._comfy.queue_prompt(graph)

    async def poll(self, remote_id: str) -> JobResult:
        prep = self._preparations.get(remote_id)
        result = await self._poll_prompt(prep.render_id if prep and prep.render_id else remote_id, prep)
        if result.state in ("done", "failed"):
            self._preparations.pop(remote_id, None)
        return result

    async def _poll_prompt(self, remote_id: str, prep: _Preparation | None) -> JobResult:
        if not self._comfy:
            return JobResult(state="failed", error="pod not ready")
        try:
            # The queue first: a prompt leaves it and enters the history under one
            # lock on ComfyUI's side, so a prompt in neither was never here.
            running, pending = await self._comfy.queued_ids()
            if remote_id in running:
                return JobResult(state="running")
            if remote_id in pending:
                return JobResult(state="pending")
            hist = await self._comfy.history(remote_id)
        except Exception as e:
            # A blip talking to the proxy is not a failed job.
            return JobResult(state="running", meta={"transient_error": str(e)[:200]})
        if hist is None:
            # Not waiting, not executing, not finished: this ComfyUI has never
            # heard of it. That is what a replaced pod looks like.
            return JobResult(state="lost")
        state, err = ComfyClient.status_of(hist)
        if state == "failed":
            return JobResult(state="failed", error=err)
        if state != "done":
            if prep and not prep.render_id and (hist.get("status") or {}).get("status_str") == "error":
                return JobResult(state="failed", error="H3 model preparation was interrupted")
            return JobResult(state="running")
        if prep and not prep.render_id:
            if self._preparations.get(remote_id) is not prep:
                return JobResult(state="lost")
            ready = (hist.get("outputs") or {}).get("weights") or {}
            if ready.get("h3_ready") != prep.files:
                return JobResult(state="failed", error="ComfyUI did not confirm the requested models")
            self._installed.update(prep.files)
            self._comfy.invalidate_models()
            try:
                prep.render_id = await self._queue_render(prep.graph)
            except Exception as e:
                return JobResult(state="failed", error=f"submitting after model download failed: {e}")
            return JobResult(state="pending")
        outs = ComfyClient.find_video_outputs(hist)
        if not outs:
            return JobResult(state="failed", error="workflow finished but produced no video")
        o = outs[-1]
        try:
            data = await self._comfy.download(o["filename"], o["subfolder"], o["type"])
        except (httpx.HTTPError, ComfyError) as e:
            return JobResult(state="failed", error=f"download failed: {e}")
        return JobResult(state="done", progress=1.0, video=data, filename=o["filename"],
                         meta={"gpu": self._gpu_used})

    async def cancel(self, remote_id: str) -> None:
        if not self._comfy:
            return
        prep = self._preparations.get(remote_id)
        prompt_id = prep.render_id if prep and prep.render_id else remote_id
        running, pending = await self._comfy.queued_ids()
        if prompt_id in pending:
            await self._comfy.delete_queued(prompt_id)
        # Only when it is ours: /interrupt stops whatever is executing.
        if prompt_id in running:
            await self._comfy.interrupt()
        self._preparations.pop(remote_id, None)
