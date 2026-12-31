"""The Lab: developer-only add-ons (VDN, Pika H3 Flex, NVIDIA's 1080p redraw).

Who may reach it, that nobody else can queue its presets by name, and that each
add-on's graph is the one its node pack expects. None of this proves a render
looks right - that needs a GPU - but it pins every input the pod will be sent.
"""
from __future__ import annotations

import pytest

from app.config import PIKA_FL2VA, PIKA_REF2VA, PIKA_SIGMAS, VDN_NAME, Config
from app.store import jobs, users
from app.workflows import (REGEN_PRESET, VDN_NODE_ID, SAGE_NODE_ID, WorkflowError,
                           build_workflow, validate_graph)
from tests.conftest import sign_in
from tests.test_upscale import _finished, needs_ffmpeg

LAB_PRESETS = ("lab_vdn", "lab_pika", "lab_regen1080")


def _by_class(graph, cls):
    return [n for n in graph.values() if n.get("class_type") == cls]


def _job(preset, mode="i2v", **over):
    return {"prompt": "a fox in snow", "mode": mode, "preset": preset, "seconds": 5,
            "ref_images": ["uploads/u/a.png"], **over}


# ---------------- who ----------------

async def test_an_ordinary_account_is_not_a_developer_and_cannot_use_the_lab(client, db):
    await sign_in(client)
    me = (await client.get("/api/me")).json()
    assert me["is_developer"] is False
    config = (await client.get("/api/status")).json()["config"]
    assert not config["presets"]["sharp_plus"]["hidden"]
    assert "sharp_plus" in config["estimate"]["minutes_per_10s"]
    assert (await client.get("/api/lab/jobs")).status_code == 403
    r = await client.post("/api/lab/compare", json={"prompt": "p"})
    assert r.status_code == 403


async def test_nobody_else_can_queue_a_lab_preset_by_name(client, db):
    await sign_in(client)
    for preset in LAB_PRESETS:
        r = await client.post("/api/jobs", json={"prompts": "p", "preset": preset})
        assert r.status_code == 400, preset
    jid = (await client.post("/api/jobs", json={"prompts": "p"})).json()["created"][0]
    r = await client.patch(f"/api/jobs/{jid}", json={"preset": "lab_vdn"})
    assert r.status_code == 400


async def test_an_admin_is_always_a_developer(client, db):
    await sign_in(client, role="admin")
    assert (await client.get("/api/me")).json()["is_developer"] is True
    assert (await client.get("/api/lab/jobs")).status_code == 200


async def test_an_admin_switches_developer_on_for_someone_else(client, db):
    dana = await users.create("dana@h3.local", "passphrase-1")
    await sign_in(client, email="boss@h3.local", role="admin")
    r = await client.patch(f"/api/admin/users/{dana['id']}", json={"is_developer": True})
    assert r.status_code == 200 and r.json()["is_developer"] is True
    assert (await users.by_id(dana["id"]))["is_developer"] is True


async def test_a_developer_queues_lab_presets_and_compares_versions(client, db):
    u = await sign_in(client)
    await users.set_developer(u["id"], True)
    r = await client.post("/api/jobs", json={"prompts": "p", "preset": "lab_vdn", "mode": "t2v"})
    assert r.status_code == 200, r.text

    r = await client.post("/api/lab/compare", json={
        "prompt": "a fox in snow", "versions": ["lab_pika", "balanced", "nonsense"]})
    assert r.status_code == 200, r.text
    run = r.json()["run"]
    made = [await jobs.get_any(i) for i in r.json()["created"]]
    # In the page's order, one per version, same words and seed.
    assert [j["preset"] for j in made] == ["balanced", "lab_pika"]
    assert {j["seed"] for j in made} == {r.json()["seed"]}
    assert [j["label"] for j in made] == [f"Lab {run} · Balanced (today)", f"Lab {run} · Pika Flex"]
    assert all(j["mode"] == "t2v" for j in made)

    listed = (await client.get("/api/lab/jobs")).json()["jobs"]
    assert {j["id"] for j in listed} == set(r.json()["created"])


async def test_a_comparison_needs_words_and_a_version(client, db):
    await sign_in(client, role="admin")
    assert (await client.post("/api/lab/compare", json={"prompt": " "})).status_code == 400
    r = await client.post("/api/lab/compare", json={"prompt": "p", "versions": ["final"]})
    assert r.status_code == 400


async def test_a_comparison_refuses_a_picture_that_is_not_mine(client, db):
    await sign_in(client, role="admin")
    r = await client.post("/api/lab/compare",
                          json={"prompt": "p", "image": "uploads/someone-else/x.png"})
    assert r.status_code == 400


async def test_the_lab_page_is_served_to_developers_only(client, db):
    await sign_in(client)
    r = await client.get("/lab", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"


async def test_the_lab_page_opens_for_an_admin(client, db):
    await sign_in(client, role="admin")
    assert (await client.get("/lab", follow_redirects=False)).status_code == 200


@needs_ffmpeg
async def test_a_redraw_queues_beside_todays_enlargement(client, db, s3, tmp_path):
    u = await sign_in(client, role="admin")
    jid, key = await _finished(client, u, tmp_path)
    r = await client.post(f"/api/lab/redraw/{jid}", json={})
    assert r.status_code == 200, r.text
    redraw, enlarge = [await jobs.get_any(i) for i in r.json()["created"]]
    assert redraw["preset"] == REGEN_PRESET and redraw["mode"] == "upscale"
    assert redraw["ref_images"] == [key] and redraw["source_job_id"] == jid
    assert enlarge["preset"] == "hd1080up" and enlarge["source_frames"] == 120
    assert redraw["label"].endswith("1080p redraw")


async def test_a_redraw_of_an_unfinished_clip_is_refused(client, db):
    u = await sign_in(client, role="admin")
    jid = await jobs.add(u["id"], "still queued")
    assert (await client.post(f"/api/lab/redraw/{jid}", json={})).status_code == 404


# ---------------- what the pod is sent ----------------

def test_lab_presets_stay_out_of_every_picker():
    presets = Config().generation.presets
    for name in LAB_PRESETS:
        assert presets[name].lab and presets[name].hidden, name


async def test_sharp_pair_shares_one_seed_and_job_settings(client, db):
    await sign_in(client, role="admin")
    opts = {"prompt": "a clockwork bird", "seconds": 13, "keep_audio": True,
            "versions": ["sharp_plus", "sharp", "sharp_plus"]}
    r = await client.post("/api/lab/compare", json=opts)
    assert r.status_code == 200
    pair = [await jobs.get_any(i) for i in r.json()["created"]]
    assert [j["preset"] for j in pair] == ["sharp", "sharp_plus"]
    for j in pair:
        assert j["seed"] == r.json()["seed"]
        assert j["prompt"] == opts["prompt"] and j["seconds"] == 13 and j["keep_audio"]


def test_sharp_plus_is_a_public_option_but_does_not_change_lab_defaults():
    from app.routes.lab import Compare
    assert Compare(prompt="sky").versions == ["balanced", "sharp", "lab_vdn", "lab_pika"]
    assert Config().generation.allows("sharp_plus", developer=False)
    assert not Config().generation.preset("sharp_plus").lab
    with pytest.raises(WorkflowError, match="BlockSparseAttention"):
        build_workflow(_job("sharp_plus"), Config(), features={"sage"})
    with pytest.raises(WorkflowError, match="memory patch"):
        build_workflow(_job("sharp_plus"), Config(), features={"sol"})


@pytest.mark.parametrize("mode", ["i2v", "t2v"])
@pytest.mark.parametrize("keep_audio", [True, False])
def test_sharp_plus_only_changes_attention_and_sampling_memory(mode, keep_audio):
    cfg = Config()
    job = _job("sharp", mode, seconds=13, keep_audio=keep_audio, seed=303,
               ref_images=["example.png"] if mode == "i2v" else [])
    base = build_workflow(job, cfg, features={"sol"})
    assert base == build_workflow(job, cfg, features={"sol", "sol_memory"})
    assert build_workflow(job, cfg, features={"sol", "sage"}) == build_workflow(
        job, cfg, features={"sol", "sol_memory", "sage"})
    plus = build_workflow({**job, "preset": "sharp_plus"}, cfg, features={"sol", "sol_memory", "sage"})
    assert not validate_graph(plus)
    assert SAGE_NODE_ID not in plus
    assert _by_class(base, "BasicScheduler")[0]["inputs"]["steps"] == 6
    if keep_audio:
        assert _by_class(plus, "VAEDecodeAudio")
    memory = plus.pop("h3_sol_memory")
    assert memory["class_type"] == "H3SharpPlusMemory"
    assert memory["inputs"] == {"model": ["h3_sol", 0]}
    sol = plus.pop("h3_sol")["inputs"]
    assert sol["selection"] == "sol-attn" and sol["selection.tau"] == 1.0
    assert sol["sink_conditioning"] == "exact_kv_and_rows"
    assert _by_class(plus, "BasicGuider")[0]["inputs"]["model"] == ["h3_sol_memory", 0]
    for n in plus.values():
        if n["inputs"].get("model") == ["h3_sol_memory", 0]:
            n["inputs"]["model"] = sol["model"]
    assert plus == base


def test_vdn_patches_the_model_and_sage_reads_from_it():
    g = build_workflow(_job("lab_vdn"), Config(), features={"vdn", "sage"})
    vdn = g[VDN_NODE_ID]
    assert vdn["class_type"] == "ApplyVDNH3"
    assert vdn["inputs"]["vdn_checkpoint"] == VDN_NAME
    assert vdn["inputs"]["apply_turbo_adapter"] is True and vdn["inputs"]["lora_mode"] == "merge"
    assert g[SAGE_NODE_ID]["inputs"]["model"] == [VDN_NODE_ID, 0]
    # its own turbo adapter replaces the shortcut LoRAs; never both
    assert not _by_class(g, "LoraLoaderModelOnly")
    assert _by_class(g, "KSamplerSelect")[0]["inputs"]["sampler_name"] == "er_sde"
    assert _by_class(g, "BasicScheduler")[0]["inputs"]["scheduler"] == "beta"
    assert _by_class(g, "BasicScheduler")[0]["inputs"]["steps"] == 8
    validate_graph(g)


def test_vdn_on_a_pod_without_its_node_fails_by_name_instead_of_rendering_plain():
    with pytest.raises(WorkflowError, match="ApplyVDNH3"):
        build_workflow(_job("lab_vdn"), Config(), features={"sage"})


def test_vdn_refuses_the_references_model():
    with pytest.raises(WorkflowError, match="References"):
        build_workflow(_job("lab_vdn", mode="r2v"), Config(), features={"vdn"})


@pytest.mark.parametrize("mode,lora", [("i2v", PIKA_FL2VA), ("r2v", PIKA_REF2VA)])
def test_pika_flex_uses_its_own_levels_and_adapter(mode, lora):
    g = build_workflow(_job("lab_pika", mode=mode), Config())
    assert [n["inputs"]["lora_name"] for n in _by_class(g, "LoraLoaderModelOnly")] == [lora]
    assert _by_class(g, "LoraLoaderModelOnly")[0]["inputs"]["strength_model"] == 1.0
    assert [n["inputs"]["sigmas"] for n in _by_class(g, "ManualSigmas")] == [PIKA_SIGMAS]
    assert not _by_class(g, "BasicScheduler")
    assert not _by_class(g, "MiniMaxH3SigmaShift")      # a shift would move the levels
    assert _by_class(g, "KSamplerSelect")[0]["inputs"]["sampler_name"] == "lcm"
    sampler = _by_class(g, "SamplerCustomAdvanced")[0]
    assert g[sampler["inputs"]["sigmas"][0]]["class_type"] == "ManualSigmas"
    validate_graph(g)


def test_the_redraw_keeps_the_sound_and_lands_on_1920x1080():
    job = {"prompt": "1080p redraw · a fox in snow", "mode": "upscale",
           "preset": REGEN_PRESET, "ref_images": ["videos/u/clip.mp4"], "seed": 7}
    g = build_workflow(job, Config(), features={"regen"})
    assert g["r_txt"]["inputs"]["text"] == "a fox in snow"
    assert g["r_up"]["inputs"]["resolution"] == "1080p (1920x1080)"
    assert g["r_fin"]["inputs"]["audio"] == ["r_parts", 1]
    assert g["r_video"]["inputs"]["audio"] == ["r_fin", 1]
    assert g["r_sig"]["inputs"] == {"steps": 3, "start_sigma": 0.8}
    assert g["r_lora"]["inputs"]["lora_name"] == "open_h3_regenerate_2k_lora.safetensors"
    assert g["r_unet"]["inputs"]["unet_name"].startswith("minimax_h3_fl2va")
    validate_graph(g)
    with pytest.raises(WorkflowError, match="OpenH3RegenLora"):
        build_workflow(job, Config(), features=set())


def test_every_file_a_lab_graph_names_is_in_the_manifest():
    names = {f.src.rsplit("/", 1)[-1] for f in Config().weights.files}
    cfg = Config()
    graphs = [build_workflow(_job("lab_pika"), cfg),
              build_workflow(_job("lab_pika", mode="r2v"), cfg),
              build_workflow({"mode": "upscale", "preset": REGEN_PRESET, "prompt": "p",
                              "ref_images": ["videos/u/c.mp4"]}, cfg, features={"regen"})]
    for g in graphs:
        for node in g.values():
            for field, value in node["inputs"].items():
                if field.endswith("_name") and isinstance(value, str) and "." in value \
                        and field not in ("sampler_name", "filename_prefix"):
                    assert value.rsplit("/", 1)[-1] in names, (field, value)
