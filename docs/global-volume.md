# Shared core weights for H3

H3 can reuse the seven core models across newly created RunPod GPU pods.
They total 58,792,812,200 bytes, including the audio VAE. The optional 28
files keep their existing per-pod download path. The cache changes startup
only. It leaves the render graphs, presets and sound settings alone.

## How to enable it

1. Choose a dedicated [RunPod Global Volume](https://docs.runpod.io/storage/overview)
   in the same account as the H3 RunPod key. Check the provider's storage
   allowance and request pricing. H3 never provisions or deletes a volume.
2. Set `RUNPOD_GLOBAL_VOLUME_ID` in the server environment. Leave it blank to
   disable the integration. The volume ID stays out of the browser configuration.
3. For an empty volume, use one initial worker with
   `RUNPOD_GLOBAL_VOLUME_SEED=true`. Let this pod finish before starting
   other pods. The app designates only its first successfully provisioned
   worker as a writer per leader process. Use a single instance for filling
   the cache. A restart with the option enabled can designate a new writer.
4. Check the container log for `cache seed files=7/7` on an empty cache.
   On a partial cache, only misses need to be seeded. Let writes finish,
   then set `RUNPOD_GLOBAL_VOLUME_SEED=false` for normal service. This is
   the default. Only new pods receive the new startup script and mounts.
5. Confirm a separate, fresh pod reports `cache restore files=7/7`,
   `bytes=58792812200` and `core hf_files=0`. Stop and remove test pods
   after measuring them.

The read-only setting controls what H3 writes. RunPod's API does not
enforce a read-only mount here. Keep the volume dedicated to these weights.
The app never copies user uploads, generated media, prompts, credentials,
Hugging Face metadata or custom nodes to it.

## Storage and recovery

The [RunPod v2 API](https://docs.runpod.io/api-reference-v2/overview) mounts
this volume at `/h3-global`. A separate network volume can still be mounted
at `/workspace`. The normal H3 setup keeps that workspace on the worker's
disk. The global cache uses one object per pinned SHA-256 digest under
`h3-core-v1/`. A new model version requires updated revision, size and digest
in `app/backends/weight_plan.py`. The app never removes older objects.
Review total storage before adding another version.

The helper checks exact sizes and hashes while streaming into temporary
files on the worker. Only verified copies are installed by local atomic
rename. This avoids relying on file locking or atomic rename on a Global
Volume. The GPU reads the usual files from `/workspace/h3models`.

Missing or damaged objects fall back to the pinned Hugging Face sources.
The restore phase has a six-minute timeout. Completed local copies remain
available if a read stalls. A normal pod leaves the shared cache untouched.
To repair missing or damaged objects, repeat the single-worker fill. If
RunPod rejects a volume ID before creating the worker, fix the ID or clear
both environment settings. No replacement volume is created.

## Measuring actual time saved

Use the same GPU type, cloud, container image, Hugging Face settings and,
where possible, data center for all three runs. Start each with a fresh
workspace. Keep automatic stop limits in place and run one test pod at a
time. A running or adopted pod cannot supply a cold-start measurement.

| Run | Global Volume | Seed | Required evidence |
| --- | --- | --- | --- |
| Direct | Disabled | false | Seven Hugging Face downloads |
| First fill | Empty | true | Seven verified uploads |
| Reuse | Same volume | false | Seven verified restores and zero core downloads |

Record `core hf_files=… seconds=…` from each container. The core timer covers
restore and fallback downloads. The separate `cache seed` timer measures the
one-time upload. The server logs `H3 boot ready` once per new worker from the
accepted create attempt until H3 observes ComfyUI ready. Times include polling
delay. A read-mode boot by itself does not prove a cache hit.

For time saved per reuse, subtract the reuse ready time from the direct ready
time. Report a negative result as a slowdown. Report the first fill separately.
Repeat the comparison before drawing conclusions across regions. Reading
weights from a network mount still transfers bytes, and startup times can
vary with provider, placement and image availability.

## Offline checks

Run `python -m pytest tests/test_global_volume.py tests/test_doctor_body.py`.
The bootstrap test uses bash, synthetic model data and a local directory
standing in for the mount. On Windows set `H3_TEST_GIT_BASH` to Git Bash.
The checks never provision a GPU or a volume. They establish file reuse and
integrity. Production timing requires real workers.
