"""What H3 Studio renders, as opposed to where it runs.

Presets, the weight manifest and the boot timeouts live here in code because they
describe the model. Deployment - database, bucket, secrets, ports - comes from
the environment through `app.settings`, and the handful of values an admin can
change at runtime live in the `kv` table. Nothing in this module is written back
to disk: a container filesystem does not survive a redeploy.
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from . import modes


SHARP_REPO = ("Rkss/Minimax_h3_fl2v_lightx2v_turbo_4to8step_v0.1-v1.0_768p_v4_step600_"
              "dareties_fro095_native")
SHARP_LORA = ("minimax_h3_fl2v_lightx2v_turbo_4to8step_v0.1-v1.0_768p_v4_step600_"
              "dareties_fro095_native.safetensors")


class WeightFile(BaseModel):
    dst: str
    src: str
    # Another Hugging Face repo than the model's own. The path inside it must
    # still start with the ComfyUI folder the file belongs in - unless `path`
    # says where the file really sits in that repo.
    repo: str | None = None
    # Where the file lives inside its repo when that is not `src`: community
    # LoRA repos keep their one file at the root, and ComfyUI wants it under
    # loras/. The bootstrap downloads `path` and moves it to `src`.
    path: str | None = None
    # Real size, filled in by `app.doctor` from the HuggingFace manifest, so every
    # "this will download NN GB" message stays truthful when the file list
    # changes - the figure used to be a hardcoded 40 and drifted to a lie the
    # moment the weight selection was corrected to 56GB.
    gb: float | None = None


class WeightsCfg(BaseModel):
    repo: str = "Comfy-Org/MiniMax-H3"
    # Exactly what the i2v workflow loads, plus the turbo LoRA. The names must
    # match the template's own model names - ComfyUI finds them by basename - so
    # `tests/test_weights.py` fails if a template ever asks for a file that is
    # not listed here. An empty list is not a harmless default: the pod boots
    # with no model at all, and the failure only shows up on a rented GPU.
    files: list[WeightFile] = Field(
        default_factory=lambda: [
            WeightFile(src="diffusion_models/minimax_h3_fl2va_pruned_int8_convrot.safetensors",
                       dst="diffusion_models", gb=20.97),
            WeightFile(src="text_encoders/qwen3vl_32b_minimax_h3_int8_convrot.safetensors",
                       dst="text_encoders", gb=27.14),
            WeightFile(src="vae/minimax_h3_video_vae_fp16.safetensors", dst="vae", gb=5.21),
            WeightFile(src="vae/minimax_h3_audio_vae_fp32.safetensors", dst="vae", gb=0.61),
            WeightFile(src="loras/minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors",
                       dst="loras", gb=1.96),
            WeightFile(src="loras/minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
                       dst="loras", gb=1.96),
            # Effect presets: community prompt embeddings, a megabyte each.
            *[WeightFile(src=f"embeddings/minimaxh3_{name}.safetensors", dst="embeddings", gb=0.001)
              for name in ("art_is_explosion", "blooming_flowers", "bullet_time", "dark_magic",
                           "fire_breath", "four_seasons", "kiss_camera", "spiral_ascent",
                           "storm_magic", "truman_show")],
            # References mode: the ref2va checkpoint and its own turbo LoRA. A
            # second 21 GB model; the pod swaps them as jobs alternate.
            WeightFile(src="diffusion_models/minimax_h3_ref2va_pruned_int8_convrot.safetensors",
                       dst="diffusion_models", gb=20.97),
            WeightFile(src="loras/minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors",
                       dst="loras", gb=1.96),
            # The 8-step References shortcut (lightx2v, 2026-09-03): what Balanced
            # and Sharp use in References mode. Comfy-Org has not repackaged it.
            WeightFile(repo="lightx2v/Minimax-h3-Turbo",
                       path="minimax_h3_ref2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors",
                       src="loras/minimax_h3_ref2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors",
                       dst="loras", gb=1.96),
            # Sharp: the community blend that tops the blind H3 acceleration
            # arena (multimodalart, ~3,600 votes per entry). The original carries
            # time-conditioning keys for the unpruned model; this repack is the
            # one made for the pruned checkpoint ComfyUI loads here.
            WeightFile(repo=SHARP_REPO, path=SHARP_LORA, src=f"loras/{SHARP_LORA}",
                       dst="loras", gb=0.96),
            # The upscaler behind "Upscale 2x": Real-ESRGAN, the same family
            # Upscayl ships, loaded by ComfyUI's own upscale nodes.
            WeightFile(repo="fofr/comfyui", src="upscale_models/RealESRGAN_x2.pth",
                       dst="upscale_models", gb=0.067),
        ]
    )

    def total_gb_hint(self) -> float:
        known = [f.gb for f in self.files if f.gb]
        if known and len(known) == len(self.files):
            return round(sum(known), 1)
        # No cached sizes yet: assume each unmeasured file is a large one rather
        # than under-promising, since the number drives disk sizing and boot
        # timeouts.
        return round(sum(f.gb or 12.0 for f in self.files), 1)


class RunpodCfg(BaseModel):
    api_key: str = ""
    # Fastest first, then whatever else can hold the weights. A short list is
    # how a batch ends up waiting on "no instances currently available": every
    # card here is only a preference, and the first one with capacity wins.
    # Every card is tried on both clouds, cheaper cloud first. On 2026-11-05 the
    # owner asked for fast cards only, up to about $3 an hour: the 5090 (0.69/1.19
    # community/secure), the 96GB RTX PRO 6000 (1.64-1.69 / 2.49-2.59) and the H100
    # PCIe (1.99/2.89). Out: the 48GB L40, L40S and RTX 6000 Ada, measured about
    # 2.5x slower than a 5090 (`app/estimate.py`); the A100s; the H100 SXM and NVL
    # ($3.99 and $3.19 secure). Before that the list was the four cards at
    # $0.60-1.30 on either cloud - put it back when price matters more than speed.
    # On 2026-11-07 the owner asked for the PRO 6000 first. On 2026-11-14 he
    # asked for the 5090 first, and the PRO 6000 only when no 5090 is free on
    # either cloud. A turbo clip costs about $0.12 on a community 5090 and $0.23
    # on a secure one, and about twice that on a PRO 6000 if it renders at the
    # same speed. That day the 5090 had Low stock on both clouds ($0.69 / $1.39)
    # and the PRO 6000 Server Edition High stock on secure ($2.69). The H100
    # PCIe, last on the list before this, is out.
    # On 2026-11-22 the owner asked for secure 5090s and nothing else: with no
    # 5090 free, a batch had just got five secure PRO 6000s at $2.69 each, and
    # community hosts had been the slow downloads (file 2 of 21 after 30-60 min)
    # while secure ones boot in minutes. On 2026-11-27 no secure 5090 was free and
    # the owner asked for a pod anyway, so the PRO 6000s are back after the 5090,
    # still secure only: a 5090 whenever one is free, otherwise a PRO 6000 at
    # about $2.69 an hour, twice the 5090's $1.39. Drop them again to wait for a
    # 5090 instead. COMMUNITY below would add chances more cheaply, at the price
    # of the slow downloads.
    gpu_preference: list[str] = Field(
        default_factory=lambda: [
            "NVIDIA GeForce RTX 5090",
            "NVIDIA RTX PRO 6000 Blackwell Server Edition",
            "NVIDIA RTX PRO 6000 Blackwell Workstation Edition",
            "NVIDIA RTX PRO 6000 Blackwell Max-Q Workstation Edition",
        ]
    )
    cloud_type: str = "SECURE"
    # Tried when the primary cloud has nothing free. Secure capacity is dearer
    # but usually there, and a pod that never starts costs a batch its evening.
    # Empty disables the fallback.
    cloud_fallback: str = ""
    # Must carry a ComfyUI with MiniMaxH3AddGuide, added 2026-08-13 in
    # Comfy-Org/ComfyUI e01fb4c5. The 1.4.x line pins an older ComfyUI despite
    # the higher number - 1.4.7 has the H3 nodes but not the guide, which is why
    # every extend render failed with missing_node_type. Only the tags that name
    # their ComfyUI version are safe to reason about.
    # RunPod deletes release-candidate tags: by 2026-12-09 1.3.0-rc.164 was gone
    # and every pod start failed with 422 "Container image ... was not found".
    # 1.4.0 is the oldest release naming the same ComfyUI v0.35.0, and its
    # /start.sh still appends /workspace/runpod-slim/comfyui_args.txt to
    # `--listen 0.0.0.0 --port 8188 --enable-cors-header`. Images built after
    # 2026-11-17 put a password on ComfyUI, which this app does not send.
    image: str = "runpod/comfyui:1.4.0-comfyuiv0.35.0-cuda12.8"
    # Empty = derived from the image tag. Only override if you know a specific
    # host driver works; leaving it unset entirely lets RunPod place the pod on a
    # machine whose driver is older than the image's torch build, which fails at
    # import.
    allowed_cuda_versions: list[str] = Field(default_factory=list)
    # 0 = derive from the weight sizes. RunPod defaults this to 8GB, which is far
    # below what staging a 27GB checkpoint through RAM needs.
    min_ram_gb: int = 0
    # The weights alone are ~56GB and the ComfyUI image is tens of GB more, so
    # 80 left no room: a download that fills the disk fails as "download failed".
    container_disk_gb: int = 140
    network_volume_id: str = ""
    data_center_ids: list[str] = Field(default_factory=list)
    # A HuggingFace read token for the weight download. Without one the pod
    # downloads 84GB anonymously and HF says so in the log: "You are sending
    # unauthenticated requests to the HF Hub... set a HF_TOKEN to enable higher
    # rate limits and faster downloads." Boot is most of a second pod's cost, so
    # this is the cheapest thing that can move it. The weights repo is public, so
    # the token buys rate limit and nothing else - make a read-only one for this,
    # and note it reaches the pod inside its entrypoint, which RunPod displays.
    hf_token: str = ""


class PodCfg(BaseModel):
    policy: str = "off"  # auto | keep-warm | off
    idle_shutdown_minutes: int = 10
    max_session_hours: int = 6
    # Long enough for the whole manifest at a bad download rate. 35 was set when
    # estimate.py's 8 GB/min was believed: 84GB would have been ~13 minutes and
    # 35 looked generous. Observed on a 5090 on 2026-09-17: 26 minutes in, still
    # on file 2 of 21 - the 27GB text encoder - so roughly 1-2 GB/min. At that
    # rate the download cannot finish inside 35 minutes, the boot is killed as
    # "pod not ready", and under the auto policy a replacement starts the same
    # 84GB from zero, forever. Nothing ever rendered; raising the ceiling is what
    # breaks the loop. The real fix is not re-downloading 84GB per pod at all.
    boot_timeout_minutes: int = 120
    # How long a pod may stay completely silent before it is given up on. The
    # ceiling above is sized for an 84GB download, and a download *talks*: the
    # bootstrap answers within a minute or two and keeps answering. A container
    # that cannot start says nothing, ever - on 2026-09-28 four pods crashlooped
    # on `mount /dev/dri/card2: no such file or directory` and would each have
    # billed the full two hours. Silence is the one thing the two do not share.
    bootstrap_silence_minutes: int = 10
    # How many pods may render at once; the Admin page's setting (kv `max_pods`)
    # wins. One unless an admin asks, because every extra pod is its own bill.
    max_pods: int = 1


class Preset(BaseModel):
    width: int = 768
    height: int = 432
    steps: int = 20
    # A step-distilled LoRA lets the same model reach a usable image in a handful
    # of steps instead of thirty. That ratio *is* the cost of the batch: sampling
    # here runs at ~63s/step because 20GB of weights are streamed through a 32GB
    # card every step, so 30 steps is ~33 minutes of rented GPU per clip and 4
    # steps is under five. Empty = plain sampling.
    lora: str = ""
    lora_strength: float = 1.0
    # The flow shifts a shortcut was trained at, when they differ from the
    # model's own defaults (12 video / 3 audio). A clip's own Fine-tuning
    # choice still wins; None = the model's default.
    shift_video: float | None = None
    shift_audio: float | None = None
    # The size a clip is delivered at, when that differs from what the model
    # renders. H3 renders only multiples of 32, so an exact 1280x720 is reached by
    # rendering at the native 16:9 size above and conforming the finished file.
    # 0 = deliver what the model rendered.
    output_width: int = 0
    output_height: int = 0
    # Reachable only through an action on a finished clip, never from the
    # Quality picker.
    hidden: bool = False


class GenerationCfg(BaseModel):
    fps: int = 24
    # Patch the diffusion model's attention with SageAttention when the pod has
    # it: the same output, about a quarter less time per step. The bootstrap
    # installs it best-effort; a pod without it renders the stock way.
    # Off by default: the pip-installable kernel ignores attention masks, and
    # nobody has compared its output with the stock render yet. The Admin page
    # switches it on for every clip from then on (kv "sage_attention").
    sage_attention: bool = False
    default_seconds: int = 10
    presets: dict[str, Preset] = Field(
        default_factory=lambda: {
            # The picker offers only the model's native canvas, 1344x768 (a
            # 768-pixel short edge, what the weights were trained on). Sizes
            # above or below it still exist here so old rows and batch files keep
            # resolving, but they are hidden: the owner asked for native only.
            "draft": Preset(width=768, height=432, steps=20, hidden=True),
            "final": Preset(width=1344, height=768, steps=30),
            # The 768p 4-step shortcut was trained at video shift 6 (its makers'
            # recommended setting for it); the model's default 12 is what the
            # 544p shortcuts want.
            "turbo": Preset(
                width=1344, height=768, steps=4,
                lora="minimax_h3_fl2v_turbo_4step_v1.0_768p_comfyui_bf16.safetensors",
                shift_video=6.0, shift_audio=3.0,
            ),
            # The 8-step distillation, the default: about twice Turbo's time for a
            # picture and a soundtrack closer to Final's. In the blind arena it
            # places third of ~25 recipes and beats the plain 28-step render by
            # ~115 Elo; Turbo trails it by ~40 and Final by ~115.
            "balanced": Preset(
                width=1344, height=768, steps=8,
                lora="minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors",
            ),
            # The arena's number one: a community blend of three shortcuts, run
            # at 6 steps. Its author's settings: strength 0.8-1.15, shift 8/3,
            # euler/simple. Not yet checked on a GPU here.
            "sharp": Preset(
                width=1344, height=768, steps=6, lora=SHARP_LORA, lora_strength=0.9,
                shift_video=8.0, shift_audio=3.0,
            ),
            # 2.7x the trained canvas. The nodes accept it, but it is not native,
            # so it left the picker; the reliable 1080p is an enlargement pass.
            "hd1080": Preset(width=1920, height=1088, steps=30, hidden=True),
            # What "Upscale" delivers: twice the native render, or that conformed
            # to an exact 1080p. Width/height here describe the output, for the
            # estimate; no diffusion step runs.
            "up2x": Preset(width=2688, height=1536, steps=0, hidden=True),
            "hd1080up": Preset(width=2688, height=1536, steps=0,
                               output_width=1920, output_height=1080, hidden=True),
            # A delivery-size variant of Final; it left the picker (the owner asked
            # for native sizes only) but old rows still resolve.
            "hd720": Preset(width=1344, height=768, steps=30,
                            output_width=1280, output_height=720, hidden=True),
        }
    )
    default_preset: str = "balanced"
    # i2v: nearly every job here starts from a reference frame, and a reference
    # silently ignored by a t2v workflow is an expensive mistake.
    default_mode: str = modes.DEFAULT_MODE

    def preset(self, name: str | None) -> Preset:
        return self.presets.get(name or self.default_preset) or Preset()


class BudgetCfg(BaseModel):
    session_limit_usd: float = 8.0
    warn_at_usd: float = 5.0


class Config(BaseModel):
    runpod: RunpodCfg = Field(default_factory=RunpodCfg)
    weights: WeightsCfg = Field(default_factory=WeightsCfg)
    pod: PodCfg = Field(default_factory=PodCfg)
    generation: GenerationCfg = Field(default_factory=GenerationCfg)
    budget: BudgetCfg = Field(default_factory=BudgetCfg)

    # Written by `python -m app.calibrate` from a real timed run, and loaded from
    # `kv` at startup. Once set, every cost figure in the UI is a measurement
    # rather than an extrapolation.
    measured_minutes_per_clip: float | None = None
    # The prompt helper's language-model key, set from the Admin page and kept in
    # kv. Never returned to a browser; never logged.
    anthropic_api_key: str = ""
    measured_on_gpu: str | None = None
    measured_at: str | None = None

    # Swaps RunPod+ComfyUI for a fake backend so the queue, UI and download path
    # can be exercised end to end without renting anything.
    mock: bool = False

    # Whether a clip keeps the sound H3 generates, when the clip itself does not
    # say. The audio is real at thirty steps and unusable noise under the turbo
    # LoRA, so this is where the composer's switch starts and each clip may
    # decide otherwise.
    keep_audio: bool = True

    @classmethod
    def from_settings(cls, s: Any) -> "Config":
        cfg = cls()
        cfg.runpod.api_key = s.runpod_api_key
        cfg.pod.policy = s.pod_policy
        cfg.budget.session_limit_usd = s.budget_session_limit_usd
        cfg.mock = s.mock
        cfg.keep_audio = s.keep_audio
        return cfg

    def public(self) -> dict[str, Any]:
        """The subset safe to hand the browser.

        No API key, no server paths, no budget: a user cannot act on any of them,
        and the folder layout of the host is not the browser's business.
        """
        return {
            "presets": {k: v.model_dump() for k, v in self.generation.presets.items()},
            "default_preset": self.generation.default_preset,
            "default_mode": self.generation.default_mode,
            "default_seconds": self.generation.default_seconds,
            "fps": self.generation.fps,
            "mock": self.mock,
            "keep_audio": self.keep_audio,
            "estimate": self.estimate_table(),
            "prompt_helper": bool(self.anthropic_api_key),
        }

    def estimate_table(self) -> dict[str, Any]:
        """Minutes per clip for every preset at the 10-second reference length,
        on the GPU the pod will ask for first. The picker scales these by the
        chosen length, so a person sees the waiting time of each quality before
        choosing one - the same figures the /api/estimate line uses.
        """
        from . import estimate  # noqa: PLC0415 - avoids a cycle at import time

        gpu = self.runpod.gpu_preference[0] if self.runpod.gpu_preference else ""
        return {
            "gpu": gpu,
            "confidence": "measured" if self.measured_minutes_per_clip else "estimated",
            "minutes_per_10s": {
                key: round(estimate.minutes_per_clip(gpu, preset, estimate.REF_SECONDS, self), 2)
                for key, preset in self.generation.presets.items()
            },
        }
