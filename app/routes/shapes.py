"""What jobs and users look like to the browser.

The row carries storage keys, the backend's remote id and the owner's id. None
of that is the browser's business - a key in a payload is a key somebody will
try to fetch directly - so every route that returns a job goes through here and
the browser gets URLs instead.
"""
from __future__ import annotations

from typing import Any

from ..store.projects import MAKERS


def _urls(row: dict[str, Any]) -> dict[str, Any]:
    jid = row["id"]
    has_clip = row["status"] == "done" and bool(row.get("output_key"))
    return {
        "video_url": f"/api/video/{jid}" if has_clip else None,
        "poster_url": f"/api/poster/{jid}" if row.get("poster_key") else None,
    }


def avatar_url(row: dict[str, Any]) -> str | None:
    key = row.get("avatar_key")
    if not key:
        return None
    # The key's random part versions the URL: a new picture is a new URL, so the
    # old one may stay cached forever without ever being shown again.
    version = key.rsplit("/", 1)[-1].split(".", 1)[0]
    return f"/api/avatar/{row['id']}?v={version}"


def public_user(row: dict[str, Any]) -> dict[str, Any]:
    """A user row as the admin page sees it: a URL, never a storage key."""
    out = {k: v for k, v in row.items() if k not in ("avatar_key", "password_hash")}
    out["avatar_url"] = avatar_url(row)
    return out


def me_payload(row: dict[str, Any]) -> dict[str, Any]:
    """Who the signed-in person is, as their own browser sees it."""
    return {"id": row["id"], "email": row["email"], "role": row["role"],
            "is_developer": row["role"] == "admin" or bool(row.get("is_developer")),
            "avatar_url": avatar_url(row)}


def rights(user_id: str, maker_id: str, role: str) -> dict[str, bool]:
    """What this caller may do with one clip, from their role in its project.

    The one rule for "manage" (delete, cancel, retry, edit, hide): the owner, or
    the clip's maker while they may still make clips here. A maker demoted to
    viewer keeps watching their old clips but no longer changes them. The routes
    enforce it through this same function, so the buttons and the checks agree.
    """
    return {"can_make": role in MAKERS,
            "can_manage": role == "owner" or (maker_id == user_id and role in MAKERS)}


def _who(row: dict[str, Any], rights: dict[str, bool] | None) -> dict[str, Any]:
    # None is the caller's own feed, where both are true by definition.
    r = rights or {"can_make": True, "can_manage": True}
    return {"project_id": row.get("project_id"), "made_by": row.get("made_by"), **r}


def public_job(row: dict[str, Any], queue_position: int | None = None, *,
               rendering_slot: int | None = None,
               rights: dict[str, bool] | None = None) -> dict[str, Any]:
    return {
        "id": row["id"],
        "status": row["status"],
        **({"rendering_slot": rendering_slot} if rendering_slot and row["status"] == "running" else {}),
        "prompt": row["prompt"],
        "label": row.get("label"),
        # An upscale references the finished clip it enlarges - a video under
        # videos/, not an upload - so the card is pointed at the source instead.
        "ref_images": [] if row.get("mode") == "upscale" else (row.get("ref_images") or []),
        "source_job_id": row.get("source_job_id"),
        "upscale_factor": row.get("upscale_factor"),
        "seconds": row["seconds"],
        **(_review_status(row) if row.get("sequence_done") is not None else {}),
        **({k: row.get(k) for k in ("sequence_done", "sequence_plan", "sequence_style",
                                    "sequence_scenes", "sequence_board")} if row.get("sequence_done") is not None else {}),
        "seed": row.get("seed"),
        "mode": row["mode"],
        "keep_audio": row.get("keep_audio"),
        "sound": row.get("sound"),
        "music": row.get("music"),
        "steps": row.get("steps"),
        "shift_video": row.get("shift_video"),
        "shift_audio": row.get("shift_audio"),
        "width": row.get("width"),
        "height": row.get("height"),
        "keyframes": row.get("keyframes") or [],
        "audio": row.get("audio_key"),
        "effects": row.get("effects") or [],
        "ref_videos": row.get("ref_videos") or [],
        "ref_audios": row.get("ref_audios") or [],
        "preset": row["preset"],
        "created_at": row.get("created_at"),
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
        "attempts": row.get("attempts", 0),
        "error": row.get("error"),
        "bytes": row.get("output_bytes"),
        "queue_position": queue_position if row["status"] == "queued" else None,
        **_urls(row),
        **_who(row, rights),
    }


def _review_status(row: dict[str, Any]) -> dict[str, Any]:
    from .. import sequence
    repair = row.get("sequence_repair")
    return {
        "sequence_frames": sequence.job_counts(row),
        "sequence_fixed": sorted(int(i) for i in (row.get("sequence_fixes") or {})),
        "sequence_repair": ({"state": repair["state"], "index": repair["index"]} if repair else None),
    }


def public_clip(row: dict[str, Any], *, rights: dict[str, bool] | None = None) -> dict[str, Any]:
    return {
        "id": row["id"],
        "prompt": row["prompt"],
        "label": row.get("label"),
        # An upscale references the finished clip it enlarges - a video under
        # videos/, not an upload - so the card is pointed at the source instead.
        "ref_images": [] if row.get("mode") == "upscale" else (row.get("ref_images") or []),
        "source_job_id": row.get("source_job_id"),
        "upscale_factor": row.get("upscale_factor"),
        "seconds": row["seconds"],
        **({k: row.get(k) for k in ("sequence_done", "sequence_plan", "sequence_style",
                                    "sequence_scenes", "sequence_board")} if row.get("sequence_done") is not None else {}),
        "seed": row.get("seed"),
        "preset": row["preset"],
        "mode": row["mode"],
        "keep_audio": row.get("keep_audio"),
        "sound": row.get("sound"),
        "music": row.get("music"),
        "steps": row.get("steps"),
        "shift_video": row.get("shift_video"),
        "shift_audio": row.get("shift_audio"),
        "width": row.get("width"),
        "height": row.get("height"),
        "keyframes": row.get("keyframes") or [],
        "audio": row.get("audio_key"),
        "ref_videos": row.get("ref_videos") or [],
        "ref_audios": row.get("ref_audios") or [],
        "created_at": row.get("created_at"),
        "finished_at": row.get("finished_at"),
        "bytes": row.get("output_bytes"),
        **_urls(row),
        **_who(row, rights),
    }
