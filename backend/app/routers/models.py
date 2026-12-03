"""Models & sub-agent profile endpoints (/models/*)."""

from __future__ import annotations

import json
import os
from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

router = APIRouter()


class ModelsTestRequest(BaseModel):
    group: str
    model: str


class ModelsConfigRequest(BaseModel):
    subagent_models: dict | None = None
    project_path: str | None = None


def _m():
    from app import main as _main
    return _main


def _orion_config_path(project_path: str | None = None) -> str | None:
    m = _m()
    proj_ctx = m._resolve_project_context(project_path)
    resolved = proj_ctx.project_path if proj_ctx else m.context_manager.project_path
    if not resolved:
        return None
    return os.path.join(resolved, ".orion", "orion_config.json")


def validate_subagent_models(payload) -> str | None:
    """Return an error string when the payload is not a valid profile map."""
    m = _m()
    if not isinstance(payload, dict):
        return "subagent_models must be an object mapping role -> profile."
    for role, entry in payload.items():
        if role not in m.SUBAGENT_ROLE_KEYS:
            return (
                f"unknown role '{role}'; allowed roles: "
                f"{', '.join(m.SUBAGENT_ROLE_KEYS)}."
            )
        if entry is None:
            continue
        if not isinstance(entry, dict):
            return f"role '{role}' must be null or an object {{group, model}}."
        group = entry.get("group")
        model = entry.get("model")
        if not isinstance(group, str) or not m.PROFILE_GROUP_PATTERN.match(group.strip()):
            return (
                f"role '{role}': group must be 'gemini', 'provider_<N>' or "
                f"'fallback' (got {group!r})."
            )
        if not isinstance(model, str) or not model.strip():
            return f"role '{role}': model must be a non-empty string."
        extra = set(entry) - {"group", "model"}
        if extra:
            return f"role '{role}': unexpected field(s) {sorted(extra)}."
    return None


def _sanitize_profile_error(text: str, queue: list) -> str:
    """Strip credential values out of a provider error before it leaves."""
    for target in queue:
        key = str(target.get("api_key") or "")
        if key and key in text:
            text = text.replace(key, "***")
    return text[:300]


@router.get("/models/options")
async def models_options_route(project_path: str | None = None):
    """Groups + models offered by this environment, and the saved profiles."""
    m = _m()
    saved = {}
    cfg_path = _orion_config_path(project_path)
    if cfg_path and os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8-sig") as f:
                loaded = json.load(f)
            candidate = (
                loaded.get("subagent_models") if isinstance(loaded, dict) else None
            )
            if isinstance(candidate, dict):
                saved = candidate
        except (OSError, json.JSONDecodeError) as e:
            print(f"[ORION MODELS WARNING] could not read orion_config.json: {e}")
    return {
        "roles": list(m.SUBAGENT_ROLE_KEYS),
        "groups": m.model_options(),
        "subagent_models": saved,
    }


@router.post("/models/test")
async def models_test_route(request: ModelsTestRequest):
    """Probe one group+model with a tiny prompt. Never raises a 500."""
    m = _m()
    profile = {"group": request.group, "model": request.model}
    queue = m.build_profile_queue(profile)
    if not queue:
        return {
            "success": False,
            "profile": profile,
            "error": (
                f"no credentials found for group '{request.group}' in this "
                "backend's environment (or the group/model name is empty)."
            ),
        }
    try:
        response = await m.get_ai_response(
            [{"role": "user", "content": "Reply with the single word: pong"}],
            tools=None,
            profile=profile,
        )
        content = ""
        choices = getattr(response, "choices", None)
        if choices:
            content = str(getattr(choices[0].message, "content", "") or "")
        return {
            "success": True,
            "profile": profile,
            "resolved_model": queue[0]["model"],
            "reply_preview": content[:120],
        }
    except Exception as exc:
        return {
            "success": False,
            "profile": profile,
            "resolved_model": queue[0]["model"],
            "error": _sanitize_profile_error(f"{type(exc).__name__}: {exc}", queue),
        }


@router.post("/models/config")
async def models_config_route(request: ModelsConfigRequest):
    """Validate -> atomic write -> live sync of subagent_models."""
    m = _m()
    proj_ctx = m._resolve_project_context(request.project_path)
    cfg_path = _orion_config_path(request.project_path)
    if cfg_path is None:
        return JSONResponse(
            {"success": False, "error": "No project is set; open a folder first."},
            status_code=400,
        )

    payload = request.subagent_models if request.subagent_models is not None else {}
    error = validate_subagent_models(payload)
    if error:
        return JSONResponse({"success": False, "error": error}, status_code=400)

    async def _apply_models_cfg():
        data = {}
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8-sig") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError) as e:
                return JSONResponse(
                    {
                        "success": False,
                        "error": f"orion_config.json is unreadable/corrupt: {e}",
                    },
                    status_code=400,
                )

        data["subagent_models"] = payload
        try:
            m._atomic_write_json(cfg_path, data)
        except OSError as e:
            return JSONResponse(
                {"success": False, "error": f"could not write orion_config.json: {e}"},
                status_code=500,
            )

        if proj_ctx is not None:
            proj_ctx.orion_config["subagent_models"] = payload
            if m._is_legacy_active_path(proj_ctx.project_path):
                m.orion_config["subagent_models"] = payload
        else:
            m.orion_config["subagent_models"] = payload
        print(f"[ORION MODELS] subagent_models saved: {payload}")
        return {"success": True, "subagent_models": payload}

    if proj_ctx is not None:
        async with proj_ctx.project_lock:
            return await _apply_models_cfg()
    return await _apply_models_cfg()
